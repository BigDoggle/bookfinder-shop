"""按已确认书目生成固定报价，只修改未付款订单；未知写结果只回查。"""

import asyncio
import hashlib
import json
import time
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .protocol import ChannelError

# 同一表达式用于分配、发送和发货，避免改价后各环节对“几本书”理解不同。
ORDER_UNITS = (
    "CASE WHEN o.price_quote IS NULL THEN o.quantity "
    "ELSE jsonb_array_length(o.price_quote->'checkout_ids') END"
)
QUOTE_PAYABLE = (
    "(o.price_quote IS NULL OR (o.price_quote->>'state'='ready' "
    "AND (o.price_quote->>'amount_cents')::bigint=o.amount_cents))"
)
QUOTE_CHECKOUT = "(o.price_quote IS NULL OR (o.price_quote->'checkout_ids') ? k.id::text)"


def price_payload(data, order_id, current_cents, target_cents):
    """只接受已核对的两个表单字段；不把网页返回的任意 key 直接变成写参数。"""
    rows = data.get("modifyPriceRenderList") if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) != 2:
        raise ChannelError("PRICE_FORM_UNKNOWN")
    if any(not isinstance(row, dict) for row in rows):
        raise ChannelError("PRICE_FORM_UNKNOWN")
    fields = {row.get("key"): row.get("price") for row in rows}
    if set(fields) != {"modifyFee", "newTransportFee"}:
        raise ChannelError("PRICE_FORM_UNKNOWN")
    try:
        values = {key: Decimal(str(value)) * 100 for key, value in fields.items()}
        if any(not v.is_finite() or v < 0 or v != v.to_integral_value() for v in values.values()):
            raise ValueError
        if values["newTransportFee"] != 0:
            raise ChannelError("PRICE_NONZERO_POSTAGE")
        if sum(values.values()) != current_cents:
            raise ChannelError("PRICE_FORM_STALE")
    except (InvalidOperation, ValueError) as exc:
        raise ChannelError("PRICE_FORM_UNKNOWN") from exc
    return {"orderId": order_id, "modifyFee": str(target_cents), "newTransportFee": "0"}


def pricing_context(repo, cid):
    """只给模型必要报价状态，不提供订单身份、原始响应或改价凭据。"""
    rows = repo.query(
        "SELECT o.price_quote,o.state,o.amount_cents,c.purchase_intent,"
        "o.checked_at>now()-interval '30 seconds' AS fresh FROM agent.xianyu_orders o "
        "JOIN agent.conversations c "
        "ON c.account_id=o.account_id AND c.external_peer_id=o.buyer_id "
        "WHERE c.id=%s AND o.price_quote IS NOT NULL ORDER BY o.order_id",
        (cid,),
    )
    return [
        {
            "state": "unknown"
            if q["state"] == "ready"
            and (
                q["amount_cents"] != row["amount_cents"]
                or not row["fresh"]
                or (
                    "purchase_seq" in q
                    and q["purchase_seq"] != (row["purchase_intent"] or {}).get("message_seq")
                )
            )
            else q["state"],
            "payment_state": row["state"],
            "book_count": len(q["checkout_ids"]),
            "amount_cents": q["amount_cents"],
            "checkout_ids": q["checkout_ids"],
        }
        for row in rows
        if (q := row["price_quote"])
    ]


class PricingCoordinator:
    def __init__(self, payments, unit_cents):
        self.payments, self.runtime, self.repo = payments, payments.runtime, payments.repo
        self.unit_cents = unit_cents
        self.checked = {}

    async def notify_cart(self, cid):
        """无订单时只提醒拍下且暂不付款；有报价时由报价结果通知，避免重复催付。"""
        from ...agent.trade import selected

        c = await asyncio.to_thread(self.repo.conversation, cid)
        intent = c.get("purchase_intent")
        items = await asyncio.to_thread(self.repo.items, cid)
        ids = []
        for item in items:
            if item["cancelled"] or not selected(item, intent):
                continue
            k = await asyncio.to_thread(
                self.repo.query,
                "SELECT * FROM agent.checkouts WHERE item_id=%s AND revision=%s "
                "ORDER BY created_at DESC LIMIT 1",
                (item["id"], item["revision"]),
                one=True,
            )
            if k and k["paid_at"]:
                continue
            if not k or not k["ready_at"] or not item["confirmed"]:
                return
            try:
                await asyncio.to_thread(self.runtime.service.shopping.current, cid, k)
            except (ValueError, LookupError):
                return
            ids.append(str(k["id"]))
        if not ids:
            return
        quotes = await asyncio.to_thread(pricing_context, self.repo, cid)
        if any(set(q["checkout_ids"]) & set(ids) for q in quotes):
            return
        key = hashlib.sha256("|".join(sorted(ids)).encode()).hexdigest()[:24]
        event = await asyncio.to_thread(
            self.repo.receive,
            cid,
            "price-waiting:" + key,
            json.dumps(
                {
                    "type": "order_price_waiting",
                    "book_count": len(ids),
                    "amount_cents": len(ids) * self.unit_cents,
                    "note": "书目已就绪，提醒先拍下不要付款；改好总价后再通知付款。",
                },
                ensure_ascii=False,
            ),
            "result",
        )
        if event:
            self.runtime.service.wake(cid)

    def save_quote(self, order):
        """锁住订单与当前会话；只绑定已确认、已验收并准备好的不同书目。"""
        from ...agent.shopping import selection_key
        from ...books.matching import normalized

        with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            stored = cur.execute(
                "SELECT * FROM agent.xianyu_orders WHERE account_id=%s AND order_id=%s FOR UPDATE",
                (self.runtime.session.account, order["order_id"]),
            ).fetchone()
            if not stored or stored["state"] != "unpaid":
                return None
            if cur.execute(
                "SELECT 1 FROM agent.xianyu_payment_allocations "
                "WHERE account_id=%s AND order_id=%s",
                (stored["account_id"], stored["order_id"]),
            ).fetchone():
                return None
            c = cur.execute(
                "SELECT * FROM agent.conversations WHERE channel='xianyu' AND account_id=%s "
                "AND external_peer_id=%s AND NOT paused AND deleted_at IS NULL FOR UPDATE",
                (stored["account_id"], stored["buyer_id"]),
            ).fetchall()
            if len(c) != 1:
                return None
            cid = c[0]["id"]
            intent = c[0].get("purchase_intent")
            if not intent or not intent["items"]:
                return None
            from .commerce import order_reference

            if intent.get("order_ref"):
                if intent["order_ref"] != order_reference(stored["account_id"], stored["order_id"]):
                    return None
            elif (
                cur.execute(
                    "SELECT count(*) AS n FROM agent.xianyu_orders WHERE account_id=%s "
                    "AND buyer_id=%s AND state='unpaid'",
                    (stored["account_id"], stored["buyer_id"]),
                ).fetchone()["n"]
                != 1
            ):
                return None
            items = cur.execute(
                "SELECT i.* FROM agent.items i WHERE conversation_id=%s AND NOT cancelled "
                "AND NOT EXISTS(SELECT 1 FROM agent.checkouts k WHERE k.item_id=i.id "
                "AND k.paid_at IS NOT NULL) ORDER BY i.id FOR UPDATE",
                (cid,),
            ).fetchall()
            from ...agent.trade import selected

            items = [i for i in items if selected(i, intent)]
            if len(items) != len(intent["items"]):
                return None
            checkouts, identities = [], set()
            for item in items:
                k = cur.execute(
                    "SELECT * FROM agent.checkouts WHERE item_id=%s AND revision=%s "
                    "AND selection_key=%s AND ready_at IS NOT NULL AND paid_at IS NULL "
                    "AND delivered_at IS NULL FOR UPDATE",
                    (item["id"], item["revision"], selection_key(item)),
                ).fetchone()
                if not k or not item["confirmed"]:
                    return None
                expected = item["expected"]
                identity = tuple(
                    normalized(str(expected.get(key) or ""))
                    for key in ("title", "authors", "edition")
                )
                if not identity[0] or identity in identities:
                    # 重复建出的同一本书不能多收费；需先修正需求。
                    return None
                identities.add(identity)
                checkouts.append(str(k["id"]))
            if not 1 <= len(checkouts) <= 20:
                return None
            current = stored["price_quote"]
            recoverable = (
                current
                and current["state"] == "blocked"
                and current.get("error") == "PRICE_CART_CHANGED"
            )
            if (
                current
                and not recoverable
                and (current["checkout_ids"] == checkouts or current["state"] != "ready")
            ):
                return current
            quote = {
                "id": str(uuid4()),
                "conversation_id": str(cid),
                "checkout_ids": checkouts,
                "amount_cents": self.unit_cents * len(checkouts),
                "purchase_seq": intent["message_seq"],
                "state": "pending",
                "error": None,
            }
            cur.execute(
                "UPDATE agent.xianyu_orders SET price_quote=%s WHERE account_id=%s AND order_id=%s",
                (Jsonb(quote), stored["account_id"], stored["order_id"]),
            )
            return quote

    async def mark(self, row, quote, state, code=None, *, paid=False):
        changed = {**quote, "state": state, "error": code}
        assignments = "price_quote=%s"
        params = [Jsonb(changed)]
        if state == "ready":
            # 与报价成功一起保存刚回读的金额及支付阶段，先落库再唤醒客服。
            assignments += ",amount_cents=%s,state=%s,checked_at=now(),failures=0,last_error=NULL"
            params.extend((quote["amount_cents"], "paid" if paid else "unpaid"))
        params.extend((row["account_id"], row["order_id"], quote["id"]))
        updated = await asyncio.to_thread(
            self.repo.query,
            f"UPDATE agent.xianyu_orders SET {assignments} WHERE account_id=%s AND order_id=%s "
            "AND price_quote->>'id'=%s RETURNING order_id",
            params,
            one=True,
        )
        if not updated:
            return
        self.runtime.telemetry.emit(
            "xianyu.price_checked",
            state=state,
            code=code,
            order_ref=hashlib.sha256(row["order_id"].encode()).hexdigest()[:12],
            level="ERROR" if state in {"unknown", "blocked"} else "WARNING" if code else "INFO",
        )
        if state == "ready":
            event = await asyncio.to_thread(
                self.repo.receive,
                quote["conversation_id"],
                "price-ready:" + quote["id"],
                json.dumps(
                    {
                        "type": "order_price_ready",
                        "book_count": len(quote["checkout_ids"]),
                        "amount_cents": quote["amount_cents"],
                        "payment_state": "paid" if paid else "unpaid",
                        "note": "金额已核对，客户已经付款，不要再催付。"
                        if paid
                        else "订单金额已核对，可以通知客户按此总价付款；不是付款成功。",
                    },
                    ensure_ascii=False,
                ),
                "result",
            )
            if event:
                self.runtime.service.wake(quote["conversation_id"])

    async def read(self, row):
        from .payments import parse_order

        account = self.runtime.session.account
        if account != row["account_id"]:
            raise ChannelError("PRICE_ACCOUNT_CHANGED")
        result = await self.runtime.session.signed(
            "mtop.idle.web.trade.order.detail", {"tid": row["order_id"]}
        )
        if account != self.runtime.session.account:
            raise ChannelError("PRICE_ACCOUNT_CHANGED")
        order = parse_order(result.get("data", {}), row["order_id"])
        if any(order[k] != row[k] for k in ("buyer_id", "listing_id", "quantity")):
            raise ChannelError("PRICE_ORDER_CHANGED")
        return order

    async def apply(self, row, quote):
        try:
            await self.validate_cart(quote)
            order = await self.read(row)
            if order["amount_cents"] == quote["amount_cents"] and order["state"] in {
                "unpaid",
                "paid",
            }:
                await self.mark(row, quote, "ready", paid=order["state"] == "paid")
                return
            if order["state"] != "unpaid":
                await self.mark(row, quote, "blocked", "PRICE_ORDER_NOT_UNPAID")
                return
            if quote["state"] != "pending":
                await self.mark(row, quote, "unknown", "PRICE_RESULT_UNKNOWN")
                return
            form = await self.runtime.session.signed(
                "mtop.taobao.idle.trade.order.modify.price.render", {"bizOrderId": row["order_id"]}
            )
            payload = price_payload(
                form.get("data", {}), row["order_id"], order["amount_cents"], quote["amount_cents"]
            )
            # 表单读取期间客户可能付款，提交前再次核验，已付订单绝不改价。
            latest = await self.read(row)
            if latest["state"] != "unpaid" or latest["amount_cents"] != order["amount_cents"]:
                raise ChannelError("PRICE_ORDER_CHANGED")
            await self.validate_cart(quote)
            claimed = await asyncio.to_thread(self.claim, row, quote)
            if not claimed:
                return
            await self.runtime.session.signed("mtop.taobao.idle.trade.user.adjust.price", payload)
            latest = await self.read(row)
            if latest["amount_cents"] == quote["amount_cents"] and latest["state"] in {
                "unpaid",
                "paid",
            }:
                await self.mark(row, quote, "ready", paid=latest["state"] == "paid")
            else:
                await self.mark(row, quote, "unknown", "PRICE_RESULT_UNKNOWN")
        except ChannelError as exc:
            await self.mark(
                row,
                quote,
                "blocked"
                if exc.code == "PRICE_CART_CHANGED" and quote["state"] == "pending"
                else "unknown",
                exc.code,
            )

    def claim(self, row, quote):
        with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT order_id FROM agent.xianyu_orders WHERE account_id=%s AND "
                "order_id=%s FOR UPDATE",
                (row["account_id"], row["order_id"]),
            )
            c = cur.execute(
                "SELECT purchase_intent FROM agent.conversations WHERE id=%s FOR UPDATE",
                (quote["conversation_id"],),
            ).fetchone()
            if "purchase_seq" in quote and (
                not c
                or not c["purchase_intent"]
                or c["purchase_intent"]["message_seq"] != quote["purchase_seq"]
            ):
                return None
            return cur.execute(
                "UPDATE agent.xianyu_orders SET price_quote=jsonb_set(price_quote,'{state}',"
                "'\"applying\"') WHERE account_id=%s AND order_id=%s "
                "AND price_quote->>'id'=%s AND price_quote->>'state'='pending' RETURNING order_id",
                (row["account_id"], row["order_id"], quote["id"]),
            ).fetchone()

    async def validate_cart(self, quote):
        if "purchase_seq" in quote:
            c = await asyncio.to_thread(self.repo.conversation, quote["conversation_id"])
            intent = c.get("purchase_intent") or {}
            if intent.get("message_seq") != quote["purchase_seq"] or not intent.get("items"):
                raise ChannelError("PRICE_CART_CHANGED")
        for kid in quote["checkout_ids"]:
            k = await asyncio.to_thread(
                self.repo.query,
                "SELECT * FROM agent.checkouts WHERE id=%s AND conversation_id=%s",
                (kid, quote["conversation_id"]),
                one=True,
            )
            if not k:
                raise ChannelError("PRICE_CART_CHANGED")
            try:
                await asyncio.to_thread(
                    self.runtime.service.shopping.current, quote["conversation_id"], k
                )
            except (ValueError, LookupError) as exc:
                raise ChannelError("PRICE_CART_CHANGED") from exc

    async def process(self):
        rows = await asyncio.to_thread(
            self.repo.query,
            "SELECT o.* FROM agent.xianyu_orders o WHERE account_id=%s AND listing_id=ANY(%s) "
            "AND (state='unpaid' OR (price_quote IS NOT NULL "
            "AND price_quote->>'state' IN ('pending','applying','unknown'))) "
            "ORDER BY order_id LIMIT 20",
            (self.runtime.session.account, list(self.payments.allowed_listings)),
        )
        for row in rows:
            if time.monotonic() - self.checked.get(row["order_id"], 0) < 30:
                continue
            self.checked[row["order_id"]] = time.monotonic()
            quote = (
                await asyncio.to_thread(self.save_quote, row)
                if row["state"] == "unpaid"
                else row["price_quote"]
            )
            if quote and quote["state"] != "blocked":
                await self.apply(row, quote)
