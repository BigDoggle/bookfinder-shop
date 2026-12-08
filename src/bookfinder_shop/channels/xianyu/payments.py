"""闲鱼付款核验：通知只是线索，订单详情才是事实。"""

import asyncio
import hashlib
import json
import re
import time
from decimal import Decimal, DecimalException
from urllib.parse import parse_qs, urlsplit

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .pricing import ORDER_UNITS, QUOTE_CHECKOUT, QUOTE_PAYABLE, PricingCoordinator
from .protocol import ChannelError, frame


def order_hints(value):
    """提取有界订单线索。即使输入包含伪造链接，也必须再通过卖家订单详情核验。"""
    found = set()

    def walk(node, depth=0):
        if depth > 10 or len(found) >= 20:
            return
        if isinstance(node, dict):
            for key, entry in list(node.items())[:60]:
                if key in {"orderId", "bizOrderId", "order_id"} and re.fullmatch(
                    r"\d{10,32}", str(entry)
                ):
                    found.add(str(entry))
                walk(entry, depth + 1)
        elif isinstance(node, list):
            for entry in node[:60]:
                walk(entry, depth + 1)
        elif isinstance(node, str) and len(node) <= 100_000:
            if node[:1] in {"{", "["}:
                try:
                    walk(json.loads(node), depth + 1)
                except ValueError:
                    pass
            try:
                url = urlsplit(node)
                trusted = url.scheme == "fleamarket" or (
                    url.scheme == "https"
                    and url.hostname in {"www.goofish.com", "h5.m.goofish.com", "h5.m.taobao.com"}
                )
                if trusted:
                    for key, entries in parse_qs(url.query).items():
                        if key in {"orderId", "bizOrderId"} or (
                            key == "id" and "order" in (url.path + url.netloc).lower()
                        ):
                            found.update(x for x in entries if re.fullmatch(r"\d{10,32}", x))
            except ValueError:
                pass

    walk(value)
    return sorted(found)[:20]


def parse_order(data, order_id):
    """按已观察的官方网页响应解析；身份、金额或结构不清楚时拒绝放行。"""
    if not isinstance(data, dict):
        raise ChannelError("ORDER_RESPONSE_INVALID")
    if data.get("seller") is not True:
        raise ChannelError("ORDER_NOT_SELLER")
    args = data.get("utArgs", {})
    components = data.get("components")
    if (
        not isinstance(args, dict)
        or not isinstance(components, list)
        or any(
            not isinstance(c, dict) or not isinstance(c.get("data", {}), dict) for c in components
        )
    ):
        raise ChannelError("ORDER_RESPONSE_INVALID")
    if str(data.get("orderId")) != order_id or str(args.get("orderId")) != order_id:
        raise ChannelError("ORDER_ID_MISMATCH")
    buyer, listing = str(data.get("peerUserId", "")), str(data.get("itemId", ""))
    if not buyer.isdigit() or not listing.isdigit():
        raise ChannelError("ORDER_IDENTITY_UNKNOWN")
    parts = [
        c.get("data", {}) for c in data.get("components", []) if c.get("render") == "orderInfoVO"
    ]
    if len(parts) != 1:
        raise ChannelError("ORDER_CONTENT_UNKNOWN")
    try:
        raw_quantity = str(parts[0]["itemInfo"]["buyAmount"])
        if not raw_quantity.isdigit():
            raise ValueError
        quantity = int(raw_quantity)
        amount = Decimal(str(parts[0]["priceInfo"]["amount"]["value"])) * 100
        if not 1 <= quantity <= 1000 or not amount.is_finite() or amount <= 0:
            raise ValueError
        if amount != amount.to_integral_value() or amount > 10**12:
            raise ValueError
    except (KeyError, TypeError, ValueError, DecimalException, OverflowError) as exc:
        raise ChannelError("ORDER_AMOUNT_OR_QUANTITY_UNKNOWN") from exc
    status = data.get("status")
    # 不把关闭、退款、完成或未知状态解释成“历史上付过款就仍可交付”。
    status_texts = [str(args.get("orderStatusName", ""))]
    status_texts.extend(
        str(c.get("data", {}).get("orderStatusInfo", {}).get("title", ""))
        for c in data.get("components", [])
        if c.get("render") == "orderStatusVO"
    )
    consistent = type(status) is int and str(status) == str(args.get("orderStatus"))
    refund = any("退款" in t or "售后" in t for t in status_texts)
    state = (
        "paid"
        if consistent and status == 2 and not refund
        else "unpaid"
        if consistent and status == 1 and not refund
        else "unavailable"
    )
    phase = (
        "refund_review"
        if refund
        else "awaiting_payment"
        if state == "unpaid"
        else "awaiting_delivery"
        if state == "paid"
        else "shipped"
        if consistent and status == 3 and any("待买家确认收货" in t for t in status_texts)
        else "completed"
        if consistent
        and status == 4
        and any("交易成功" in t or "交易完成" in t for t in status_texts)
        else "unknown"
    )
    return {
        "trade_phase": phase,
        "order_id": order_id,
        "buyer_id": buyer,
        "listing_id": listing,
        "quantity": quantity,
        "amount_cents": int(amount),
        "state": state,
    }


def payment_valid(repository, checkout_id):
    return bool(
        repository.query(
            "SELECT 1 FROM agent.xianyu_payment_allocations a "
            "JOIN agent.xianyu_orders o USING(account_id,order_id) "
            "JOIN agent.checkouts k ON k.id=a.checkout_id "
            "JOIN agent.conversations c ON c.id=k.conversation_id "
            "WHERE a.checkout_id=%s AND c.channel='xianyu' AND c.account_id=o.account_id "
            "AND c.external_peer_id=o.buyer_id AND (o.state='paid' OR "
            "(o.state='unavailable' AND o.trade_phase IN ('shipped','completed') "
            "AND k.delivered_at IS NOT NULL AND k.resend_seq>k.last_resend_seq)) "
            "AND o.checked_at>now()-interval '30 seconds' AND k.payment_kind='xianyu' "
            f"AND {QUOTE_PAYABLE} AND {QUOTE_CHECKOUT} "
            "AND (SELECT count(*) FROM agent.xianyu_payment_allocations a2 "
            f"WHERE a2.account_id=o.account_id AND a2.order_id=o.order_id)<={ORDER_UNITS}",
            (checkout_id,),
            one=True,
        )
    )


class PaymentCoordinator:
    def __init__(self, runtime, allowed_listings):
        self.runtime, self.repo = runtime, runtime.repo
        self.allowed_listings = frozenset(allowed_listings)
        self.guard = asyncio.Lock()
        self.discovery_pending = set()
        self.discovered_at = {}
        self.history_complete = set()
        self.bootstrap = True
        self.discovery_cursor = ""
        from .shipping import ShippingCoordinator

        self.shipping = ShippingCoordinator(self)
        from .listings import ListingCoordinator

        self.listings = ListingCoordinator(self)
        self.pricing = None
        if getattr(runtime, "pricing_enabled", False):
            self.pricing = PricingCoordinator(self, runtime.unit_cents)

    def history_chats(self):
        # 按游标轮转，未付款的旧会话不能长期占满批次，饿死后续买家。
        rows = self.repo.query(
            "SELECT DISTINCT c.external_chat_id FROM agent.conversations c "
            "LEFT JOIN agent.checkouts k ON k.conversation_id=c.id "
            "WHERE c.channel='xianyu' AND c.account_id=%s AND NOT c.paused "
            "AND c.deleted_at IS NULL AND c.external_chat_id>%s AND (%s OR "
            "(k.ready_at IS NOT NULL AND k.delivered_at IS NULL) OR EXISTS("
            "SELECT 1 FROM agent.outbox recent WHERE recent.conversation_id=c.id "
            "AND recent.created_at>now()-interval '30 minutes')) "
            "ORDER BY c.external_chat_id LIMIT 20",
            (self.runtime.session.account, self.discovery_cursor, self.bootstrap),
        )
        if rows:
            self.discovery_cursor = rows[-1]["external_chat_id"]
        else:
            self.discovery_cursor = ""
            self.bootstrap = False
        return rows

    async def discover(self, connection, chat):
        admission = getattr(self.runtime, "admission", None)
        if admission is not None:
            scope = await self.runtime.checked_scope(chat)
            if not scope or not await asyncio.to_thread(self.runtime.store.scope_matches, scope):
                return
        # 与实时收消息共用唯一 reader；只读最近聊天，订单卡片仍不直接作为付款事实。
        cursor, ids, models = 9007199254740991, set(), []
        self.history_complete.discard(chat)
        for _ in range(3):
            result = await connection.request(
                frame(
                    "/r/MessageManager/listUserMessages",
                    [f"{chat}@goofish", False, cursor, 20, False],
                )
            )
            body = result.get("body", {})
            if not isinstance(body, dict) or not isinstance(body.get("userMessageModels"), list):
                raise ChannelError("ORDER_HISTORY_UNAVAILABLE")
            ids.update(order_hints(body["userMessageModels"]))
            models.extend(body["userMessageModels"])
            if body.get("hasMore") not in (True, 1, "1"):
                self.history_complete.add(chat)
                break
            next_cursor = body.get("nextCursor")
            if not str(next_cursor).isdigit() or str(next_cursor) == str(cursor):
                break
            cursor = next_cursor
        await asyncio.to_thread(self.observe, ids)
        receiver = getattr(self.runtime, "receive_history", None)
        if receiver:
            await receiver(models, chat, process=True)
        self.discovered_at[chat] = time.monotonic()
        self.runtime.telemetry.emit(
            "xianyu.order_history_checked",
            order_count=len(ids),
            complete=chat in self.history_complete,
            level="INFO" if chat in self.history_complete else "WARNING",
        )

    def observe(self, ids):
        for order_id in ids:
            self.repo.query(
                "INSERT INTO agent.xianyu_orders(account_id,order_id) VALUES (%s,%s) "
                "ON CONFLICT(account_id,order_id) DO UPDATE SET checked_at=NULL,failures=0 "
                "WHERE xianyu_orders.state<>'excluded'",
                (self.runtime.session.account, order_id),
            )

    async def refresh(self, order_id):
        account = self.runtime.session.account
        try:
            result = await self.runtime.session.signed(
                "mtop.idle.web.trade.order.detail", {"tid": order_id}
            )
            if account != self.runtime.session.account:
                raise ChannelError("PAYMENT_ACCOUNT_CHANGED")
            order = parse_order(result.get("data", {}), order_id)
            if order["listing_id"] not in self.allowed_listings:
                raise ChannelError("ORDER_LISTING_NOT_ALLOWED")
            if self.pricing and order["state"] == "paid":
                saved = await asyncio.to_thread(
                    self.repo.query,
                    "SELECT price_quote FROM agent.xianyu_orders "
                    "WHERE account_id=%s AND order_id=%s",
                    (account, order_id),
                    one=True,
                )
                if (
                    saved
                    and not saved["price_quote"]
                    and order["amount_cents"] != order["quantity"] * self.pricing.unit_cents
                ):
                    # 已经付了一个合计金额，却没有书目报价快照，不能猜成任意本数。
                    raise ChannelError("ORDER_PRICE_NOT_VERIFIED")
            previous = await asyncio.to_thread(
                self.repo.query,
                "SELECT trade_phase,checked_at FROM agent.xianyu_orders WHERE "
                "account_id=%s AND order_id=%s",
                (account, order_id),
                one=True,
            )
            await asyncio.to_thread(
                self.repo.query,
                "UPDATE agent.xianyu_orders SET buyer_id=%s,listing_id=%s,quantity=%s,"
                "amount_cents=%s,state=%s,trade_phase=%s,checked_at=now(),"
                "paid_seen_at=CASE WHEN %s THEN COALESCE(paid_seen_at,now()) ELSE paid_seen_at END,"
                "failures=0,last_error=NULL "
                "WHERE account_id=%s AND order_id=%s",
                (
                    order["buyer_id"],
                    order["listing_id"],
                    order["quantity"],
                    order["amount_cents"],
                    order["state"],
                    order["trade_phase"],
                    order["state"] == "paid" or order["trade_phase"] in {"shipped", "completed"},
                    account,
                    order_id,
                ),
            )
            if (
                isinstance(previous, dict)
                and previous.get("trade_phase") != order["trade_phase"]
                and "refund_review" in {previous.get("trade_phase"), order["trade_phase"]}
            ):
                conversations = await asyncio.to_thread(
                    self.repo.query,
                    "SELECT id FROM agent.conversations WHERE channel='xianyu' AND account_id=%s "
                    "AND external_peer_id=%s AND deleted_at IS NULL",
                    (account, order["buyer_id"]),
                )
                for c in conversations:
                    event = await asyncio.to_thread(
                        self.repo.receive,
                        c["id"],
                        "trade-phase:"
                        + hashlib.sha256(
                            (
                                order_id
                                + ":"
                                + str(previous.get("trade_phase"))
                                + ":"
                                + order["trade_phase"]
                                + str(time.time_ns())
                            ).encode()
                        ).hexdigest(),
                        json.dumps(
                            {
                                "event": "trade_state_changed",
                                "phase": order["trade_phase"],
                                "note": "以平台事实为准；退款或售后阶段暂停交付，不擅自退款。",
                            },
                            ensure_ascii=False,
                        ),
                        "result",
                    )
                    if event:
                        self.runtime.service.wake(c["id"])
                if order["trade_phase"] == "refund_review":
                    self.runtime.telemetry.emit(
                        "trade.refund_review",
                        level="ERROR",
                        order_ref=hashlib.sha256(order_id.encode()).hexdigest()[:12],
                    )
            self.runtime.telemetry.emit(
                "xianyu.payment_checked",
                state=order["state"],
                order_ref=hashlib.sha256(order_id.encode()).hexdigest()[:12],
            )
            return order["state"] == "paid"
        except ChannelError as exc:
            excluded = exc.code in {"ORDER_NOT_SELLER", "ORDER_LISTING_NOT_ALLOWED"}
            failed = await asyncio.to_thread(
                self.repo.query,
                "UPDATE agent.xianyu_orders SET state=%s,checked_at=now(),"
                "failures=failures+1,last_error=%s "
                "WHERE account_id=%s AND order_id=%s RETURNING failures",
                ("excluded" if excluded else "unknown", exc.code, account, order_id),
                one=True,
            )
            self.runtime.telemetry.emit(
                "xianyu.payment_check_failed",
                level="ERROR" if failed and failed["failures"] >= 3 and not excluded else "WARNING",
                order_ref=hashlib.sha256(order_id.encode()).hexdigest()[:12],
                code=exc.code,
            )
            return False

    def allocate(self):
        # 锁住订单后计数并分配，两个并发任务不能消费同一份购买数量。
        with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            orders = cur.execute(
                f"SELECT o.*,{ORDER_UNITS} AS service_units FROM agent.xianyu_orders o "
                "WHERE account_id=%s AND state='paid' AND listing_id=ANY(%s) "
                f"AND {QUOTE_PAYABLE} "
                "AND (o.price_quote IS NOT NULL OR %s::integer IS NULL "
                "OR o.amount_cents=o.quantity*%s::integer) "
                "AND checked_at>now()-interval '30 seconds' ORDER BY order_id FOR UPDATE",
                (
                    self.runtime.session.account,
                    list(self.allowed_listings),
                    self.pricing.unit_cents if self.pricing else None,
                    self.pricing.unit_cents if self.pricing else None,
                ),
            ).fetchall()
            for order in orders:
                used = cur.execute(
                    "SELECT count(*) AS n FROM agent.xianyu_payment_allocations "
                    "WHERE account_id=%s AND order_id=%s",
                    (order["account_id"], order["order_id"]),
                ).fetchone()["n"]
                remaining = order["service_units"] - used
                if remaining <= 0:
                    continue
                # 与购买选择串行；先锁订单再锁会话，顺序与报价一致。
                cur.execute(
                    "SELECT id FROM agent.conversations WHERE channel='xianyu' AND account_id=%s "
                    "AND external_peer_id=%s ORDER BY id FOR UPDATE",
                    (order["account_id"], order["buyer_id"]),
                ).fetchall()
                checkouts = cur.execute(
                    "SELECT k.* FROM agent.checkouts k JOIN agent.conversations c "
                    "ON c.id=k.conversation_id JOIN agent.items i ON i.id=k.item_id "
                    "WHERE c.channel='xianyu' AND c.account_id=%s AND c.external_peer_id=%s "
                    "AND NOT c.paused AND c.deleted_at IS NULL AND NOT i.cancelled "
                    "AND i.revision=k.revision AND k.ready_at IS NOT NULL AND k.paid_at IS NULL "
                    "AND EXISTS(SELECT 1 FROM jsonb_array_elements(c.purchase_intent->'items') p "
                    "WHERE p->>'item_id'=i.id::text AND (p->>'revision')::int=i.revision) "
                    "AND (c.purchase_intent->>'order_ref' IS NULL OR "
                    "c.purchase_intent->>'order_ref'=%s) "
                    "AND (c.purchase_intent->>'order_ref' IS NOT NULL OR "
                    "(SELECT count(*) FROM agent.xianyu_orders other "
                    "WHERE other.account_id=c.account_id AND other.buyer_id=c.external_peer_id "
                    "AND (other.state='unpaid' OR (other.state='paid' AND "
                    "(SELECT count(*) FROM agent.xianyu_payment_allocations used "
                    "WHERE used.account_id=other.account_id AND used.order_id=other.order_id) "
                    "< CASE WHEN other.price_quote IS NULL THEN other.quantity "
                    "ELSE jsonb_array_length(other.price_quote->'checkout_ids') END)))=1) "
                    "AND (%s::bigint IS NULL OR "
                    "(c.purchase_intent->>'message_seq')::bigint=%s::bigint) "
                    "AND (%s::jsonb IS NULL OR %s::jsonb ? k.id::text) "
                    "AND NOT EXISTS(SELECT 1 FROM agent.xianyu_payment_allocations a "
                    "WHERE a.checkout_id=k.id) ORDER BY k.created_at LIMIT %s "
                    "FOR UPDATE OF k SKIP LOCKED",
                    (
                        order["account_id"],
                        order["buyer_id"],
                        hashlib.sha256(
                            (order["account_id"] + ":" + order["order_id"]).encode()
                        ).hexdigest()[:24],
                        (order["price_quote"] or {}).get("purchase_seq"),
                        (order["price_quote"] or {}).get("purchase_seq"),
                        Jsonb(order["price_quote"]["checkout_ids"])
                        if order["price_quote"]
                        else None,
                        Jsonb(order["price_quote"]["checkout_ids"])
                        if order["price_quote"]
                        else None,
                        remaining,
                    ),
                ).fetchall()
                from ...agent.shopping import selection_key

                for checkout in checkouts:
                    item = cur.execute(
                        "SELECT * FROM agent.items WHERE id=%s FOR UPDATE", (checkout["item_id"],)
                    ).fetchone()
                    if (
                        item["cancelled"]
                        or item["revision"] != checkout["revision"]
                        or selection_key(item) != checkout["selection_key"]
                    ):
                        continue
                    cur.execute(
                        "INSERT INTO agent.xianyu_payment_allocations VALUES (%s,%s,%s)",
                        (checkout["id"], order["account_id"], order["order_id"]),
                    )
                    cur.execute(
                        "UPDATE agent.checkouts SET paid_at=now(),payment_kind='xianyu' "
                        "WHERE id=%s",
                        (checkout["id"],),
                    )

    async def notify_ready(self):
        rows = await asyncio.to_thread(
            self.repo.query,
            "SELECT k.* FROM agent.checkouts k JOIN agent.conversations c "
            "ON c.id=k.conversation_id "
            "WHERE c.channel='xianyu' AND c.account_id=%s AND NOT c.paused "
            "AND c.deleted_at IS NULL AND k.ready_at IS NOT NULL AND "
            "(k.delivered_at IS NULL OR k.resend_seq>k.last_resend_seq)",
            (self.runtime.session.account,),
        )
        for row in rows:
            try:
                await asyncio.to_thread(
                    self.runtime.service.shopping.current, row["conversation_id"], row
                )
            except (ValueError, LookupError):
                continue
            if not row["paid_at"]:
                from ...agent.trade import selected

                c = await asyncio.to_thread(self.repo.conversation, row["conversation_id"])
                item = await asyncio.to_thread(
                    self.repo.item, row["conversation_id"], row["item_id"]
                )
                if not selected(item, c.get("purchase_intent")):
                    continue
            paid = await asyncio.to_thread(payment_valid, self.repo, row["id"])
            if not paid:
                if self.pricing:
                    # 报价协调器统一通知金额，不能每本书各催一次付款。
                    await self.pricing.notify_cart(row["conversation_id"])
                    continue
                conversation = await asyncio.to_thread(
                    self.repo.conversation, row["conversation_id"]
                )
                seen = self.discovered_at.get(conversation["external_chat_id"], 0)
                if (
                    time.monotonic() - seen > 30
                    or conversation["external_chat_id"] not in self.history_complete
                ):
                    # 没查到订单与订单查询失败不同；没完成回查时不要抢先催付款。
                    continue
                unknown = await asyncio.to_thread(
                    self.repo.query,
                    "SELECT 1 FROM agent.xianyu_orders WHERE account_id=%s AND state='unknown' "
                    "AND (buyer_id IS NULL OR buyer_id=%s) LIMIT 1",
                    (self.runtime.session.account, conversation["external_peer_id"]),
                    one=True,
                )
                if unknown:
                    continue
            # 已分配的订单若核验失败/退款，暂停交付，不再把它当未付款催付。
            if row["paid_at"] and not paid:
                continue
            event = await asyncio.to_thread(
                self.runtime.service.shopping.notify, row, formal_verified=paid
            )
            if event:
                self.runtime.service.wake(row["conversation_id"])

    async def loop(self):
        while True:
            try:
                if self.runtime.state == "ONLINE":
                    async with self.guard:
                        chats = await asyncio.to_thread(self.history_chats)
                        self.discovery_pending.update(x["external_chat_id"] for x in chats)
                        if self.runtime.connection:
                            for chat in sorted(
                                self.discovery_pending, key=lambda c: self.discovered_at.get(c, 0)
                            )[:20]:
                                if time.monotonic() - self.discovered_at.get(chat, 0) >= 15:
                                    try:
                                        await self.discover(self.runtime.connection, chat)
                                        self.discovery_pending.discard(chat)
                                    except ChannelError as exc:
                                        # 单个聊天回查失败不能阻塞已收到订单线索的独立详情核验。
                                        self.discovered_at[chat] = time.monotonic()
                                        self.runtime.telemetry.emit(
                                            "xianyu.order_history_failed",
                                            code=exc.code,
                                            level="WARNING",
                                        )
                        rows = await asyncio.to_thread(
                            self.repo.query,
                            "SELECT order_id FROM agent.xianyu_orders WHERE account_id=%s "
                            "AND state<>'excluded' AND failures<3 AND "
                            "(checked_at IS NULL OR (checked_at<now()-interval '15 seconds' AND "
                            "(state='unknown' OR EXISTS(SELECT 1 FROM agent.checkouts k "
                            "JOIN agent.conversations c ON c.id=k.conversation_id "
                            "WHERE c.account_id=xianyu_orders.account_id "
                            "AND c.external_peer_id=xianyu_orders.buyer_id AND c.channel='xianyu' "
                            "AND k.ready_at IS NOT NULL AND (k.delivered_at IS NULL OR "
                            "k.resend_seq>k.last_resend_seq) "
                            "AND NOT c.paused AND c.deleted_at IS NULL)))) "
                            "OR (account_id=%s AND state<>'excluded' AND failures<3 "
                            "AND checked_at<now()-interval '5 minutes' AND EXISTS("
                            "SELECT 1 FROM agent.xianyu_payment_allocations a "
                            "JOIN agent.checkouts k ON k.id=a.checkout_id "
                            "WHERE a.account_id=xianyu_orders.account_id AND "
                            "a.order_id=xianyu_orders.order_id "
                            "AND k.paid_at>now()-interval '30 days')) "
                            "ORDER BY checked_at NULLS FIRST LIMIT 20",
                            (self.runtime.session.account, self.runtime.session.account),
                        )
                        for row in rows:
                            await self.refresh(row["order_id"])
                        if self.pricing and self.runtime.sending:
                            await self.pricing.process()
                        await asyncio.to_thread(self.allocate)
                        await self.notify_ready()
                        if self.runtime.sending and getattr(
                            self.runtime, "shipping_enabled", False
                        ):
                            await self.shipping.process()
                        if self.runtime.sending and getattr(
                            self.runtime, "relisting_enabled", False
                        ):
                            await self.listings.process()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                from ...agent.telemetry import error_details

                self.runtime.telemetry.emit(
                    "xianyu.payment_sync_failed",
                    level="ERROR",
                    code="PAYMENT_SYNC_FAILED",
                    **error_details(exc),
                )
            await asyncio.sleep(5)

    def status(self):
        rows = self.repo.query(
            "SELECT right(order_id,6) AS order_suffix,state,quantity,amount_cents,checked_at,"
            "last_error,shipping_state,shipping_checked_at,shipping_error,price_quote "
            "FROM agent.xianyu_orders WHERE account_id=%s "
            "ORDER BY checked_at DESC NULLS FIRST LIMIT 20",
            (self.runtime.session.account,),
        )
        return rows

    async def verify_for_send(self, row):
        if not row.get("checkout_ids"):
            return
        async with self.guard:
            for checkout_id in row["checkout_ids"]:
                allocation = await asyncio.to_thread(
                    self.repo.query,
                    "SELECT * FROM agent.xianyu_payment_allocations WHERE checkout_id=%s",
                    (checkout_id,),
                    one=True,
                )
                if not allocation:
                    raise ChannelError("PAYMENT_NOT_VERIFIED")
                await self.refresh(allocation["order_id"])
                if not await asyncio.to_thread(payment_valid, self.repo, checkout_id):
                    raise ChannelError("PAYMENT_NOT_VERIFIED")
                checkout = await asyncio.to_thread(
                    self.repo.query,
                    "SELECT * FROM agent.checkouts WHERE id=%s AND conversation_id=%s",
                    (checkout_id, row["conversation_id"]),
                    one=True,
                )
                if not checkout:
                    raise ChannelError("PAYMENT_NOT_VERIFIED")
                try:
                    await asyncio.to_thread(
                        self.runtime.service.shopping.current, row["conversation_id"], checkout
                    )
                except (ValueError, LookupError) as exc:
                    raise ChannelError("DELIVERY_RESOURCE_CHANGED") from exc
