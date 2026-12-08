"""客服交易工具的业务层：模型决定意图，程序校验归属、版本与付款保护。"""

from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from ..channels.commerce import commerce_for


def selected(item, intent):
    return bool(
        intent and {"item_id": str(item["id"]), "revision": item["revision"]} in intent["items"]
    )


class TradeService:
    def __init__(self, repository):
        self.repo = repository

    def context(self, cid):
        from .shopping import checkout_views

        c = self.repo.conversation(cid)
        return {
            "purchase": c.get("purchase_intent"),
            "platform": commerce_for(self.repo, c["channel"]).context(cid),
            "checkouts": checkout_views(self.repo, cid),
            "policy": {
                "refund": "下单后不支持退款；服务问题先核实处理，平台事实优先",
                "version": "2026-10-29",
            },
        }

    @staticmethod
    def user_message(cur, cid, seq):
        if not cur.execute(
            "SELECT 1 FROM agent.inbox WHERE conversation_id=%s AND seq=%s AND kind='user'",
            (cid, seq),
        ).fetchone():
            raise ValueError("USER_MESSAGE_REQUIRED")
        latest = cur.execute(
            "SELECT max(seq) AS n FROM agent.inbox WHERE conversation_id=%s AND kind='user'",
            (cid,),
        ).fetchone()["n"]
        if latest != seq:
            raise ValueError("NEW_INPUT_PENDING")

    def choose(self, cid, refs, seq, order_ref=None):
        """空集合表示停止本次未付款购买，不等同于取消平台订单或退款。"""
        if len(refs) > 20 or len({x["item_id"] for x in refs}) != len(refs):
            raise ValueError("PURCHASE_ITEMS_INVALID")
        refs = sorted(
            [{"item_id": str(UUID(x["item_id"])), "revision": int(x["revision"])} for x in refs],
            key=lambda x: x["item_id"],
        )
        with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            c = cur.execute(
                "SELECT * FROM agent.conversations WHERE id=%s AND deleted_at IS NULL "
                "AND NOT paused FOR UPDATE",
                (cid,),
            ).fetchone()
            if not c:
                raise ValueError("CONVERSATION_UNAVAILABLE")
            self.user_message(cur, cid, seq)
            port = commerce_for(self.repo, c["channel"])
            intent = {"items": refs, "message_seq": seq, "order_ref": order_ref}
            if c.get("purchase_intent") == intent:
                return {"purchase": intent, "platform_order_cancelled": False}
            port.assert_purchase_change(cur, c)
            port.validate_order_choice(cur, c, order_ref)
            for ref in refs:
                item = cur.execute(
                    "SELECT * FROM agent.items WHERE id=%s AND conversation_id=%s "
                    "AND revision=%s AND NOT cancelled FOR UPDATE",
                    (ref["item_id"], cid, ref["revision"]),
                ).fetchone()
                if not item:
                    raise ValueError("PURCHASE_ITEM_STALE")
                if cur.execute(
                    "SELECT 1 FROM agent.checkouts WHERE item_id=%s AND paid_at IS NOT NULL",
                    (item["id"],),
                ).fetchone():
                    raise ValueError("ALREADY_PURCHASED_USE_SUPPORT")
            cur.execute(
                "UPDATE agent.conversations SET purchase_intent=%s WHERE id=%s",
                (Jsonb(intent), cid),
            )
        return {"purchase": intent, "platform_order_cancelled": False}

    def support(self, cid, kid, seq, kind):
        if kind not in {"refund_request", "wrong_book", "unreadable", "link_unavailable", "other"}:
            raise ValueError("SUPPORT_KIND_INVALID")
        with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT id FROM agent.conversations WHERE id=%s FOR UPDATE", (cid,))
            self.user_message(cur, cid, seq)
            row = cur.execute(
                "UPDATE agent.checkouts SET support_case=%s WHERE id=%s AND conversation_id=%s "
                "RETURNING id",
                (Jsonb({"kind": kind, "message_seq": seq, "state": "open"}), kid, cid),
            ).fetchone()
            if not row:
                raise ValueError("CHECKOUT_NOT_OWNED")
        return {"recorded": True, "refund_executed": False}

    def stop(self, cid, refs, seq):
        """由 Agent 判断取消范围；事务内停止未付款事项，不取消平台订单或共享下载。"""
        if not refs or len(refs) > 20 or len({str(x["item_id"]) for x in refs}) != len(refs):
            raise ValueError("STOP_ITEMS_INVALID")
        with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            c = cur.execute(
                "SELECT * FROM agent.conversations WHERE id=%s AND NOT paused "
                "AND deleted_at IS NULL FOR UPDATE",
                (cid,),
            ).fetchone()
            if not c:
                raise ValueError("CONVERSATION_UNAVAILABLE")
            self.user_message(cur, cid, seq)
            commerce_for(self.repo, c["channel"]).assert_purchase_change(cur, c)
            for ref in sorted(refs, key=lambda x: str(x["item_id"])):
                item = cur.execute(
                    "SELECT * FROM agent.items WHERE id=%s AND conversation_id=%s FOR UPDATE",
                    (ref["item_id"], cid),
                ).fetchone()
                if not item or item["revision"] != ref["revision"]:
                    if item and item["cancelled"] and item["revision"] == ref["revision"] + 1:
                        continue
                    raise ValueError("ITEM_STALE")
                if cur.execute(
                    "SELECT 1 FROM agent.checkouts WHERE item_id=%s AND paid_at IS NOT NULL",
                    (item["id"],),
                ).fetchone():
                    raise ValueError("PAID_PURCHASE_USE_SUPPORT")
                cur.execute(
                    "UPDATE agent.items SET cancelled=true,waiting=false,revision=revision+1,"
                    "confirmed=NULL,updated_at=now() WHERE id=%s",
                    (item["id"],),
                )
            stopped = {str(x["item_id"]) for x in refs}
            old = c.get("purchase_intent") or {}
            intent = {
                "items": [x for x in old.get("items", []) if x["item_id"] not in stopped],
                "message_seq": seq,
                "order_ref": old.get("order_ref"),
            }
            cur.execute(
                "UPDATE agent.conversations SET purchase_intent=%s WHERE id=%s",
                (Jsonb(intent), cid),
            )
            cur.execute(
                "UPDATE agent.outbox SET state='superseded' WHERE conversation_id=%s "
                "AND state='pending' AND input_seq<%s",
                (cid, seq),
            )
        return {"stopped": sorted(stopped), "platform_order_cancelled": False}

    def resend(self, cid, kid, seq):
        c = self.repo.conversation(cid)
        port = commerce_for(self.repo, c["channel"])
        if c["channel"] != "console" and not port.context(cid)["connected"]:
            raise ValueError("COMMERCE_NOT_CONNECTED")
        with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT id FROM agent.conversations WHERE id=%s FOR UPDATE", (cid,))
            self.user_message(cur, cid, seq)
            row = cur.execute(
                "UPDATE agent.checkouts SET resend_seq=%s WHERE id=%s AND conversation_id=%s "
                "AND delivered_at IS NOT NULL AND paid_at IS NOT NULL RETURNING id",
                (seq, kid, cid),
            ).fetchone()
            if not row:
                raise ValueError("DELIVERED_PURCHASE_REQUIRED")
        # 只申请重核验，不能将历史付款直接解释为当前仍可交付。
        if c["channel"] != "console":
            port.request_sync(cid)
        return {"requested": True, "payment_recheck_required": True}

    def deliver(self, cid, kids, seq):
        """客服明确选择本次交付，付款门禁仍由业务层和真实发送层各检查一次。"""
        c = self.repo.conversation(cid)
        if not 1 <= len(kids) <= 20:
            raise ValueError("DELIVERY_SELECTION_INVALID")
        port = commerce_for(self.repo, c["channel"])
        for kid in kids:
            row = self.repo.query(
                "SELECT * FROM agent.checkouts WHERE id=%s AND conversation_id=%s",
                (kid, cid),
                one=True,
            )
            if not row or row["delivered_at"] or not row["ready_at"] or not port.verified(kid):
                raise ValueError("PAYMENT_OR_PURCHASE_NOT_VERIFIED")
        # 只保存授权，不返回链接；排队和实际发送还会复核资源、消息时序与订单。
        self.repo.query(
            "UPDATE agent.checkouts SET delivery_requested_seq=%s "
            "WHERE conversation_id=%s AND id=ANY(%s)",
            (seq, cid, kids),
        )
        return {"authorized": True, "checkout_ids": [str(k) for k in kids]}
