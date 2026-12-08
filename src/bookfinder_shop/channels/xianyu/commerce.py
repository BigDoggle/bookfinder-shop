"""将闲鱼订单转换为客服业务上下文；平台订单号不交给模型。"""

import hashlib
import os

from .payments import payment_valid
from .pricing import pricing_context


class XianyuCommerce:
    def __init__(self, repository):
        self.repo = repository

    def context(self, cid):
        enabled = os.getenv("BOOKFINDER_XIANYU_PAYMENTS", "0") == "1"
        orders = self.repo.query(
            "SELECT o.account_id,o.order_id,o.state,o.trade_phase,o.amount_cents,o.quantity,"
            "o.checked_at,o.last_error,"
            "o.checked_at>now()-interval '30 seconds' AS fresh "
            "FROM agent.xianyu_orders o JOIN agent.conversations c "
            "ON c.account_id=o.account_id AND c.external_peer_id=o.buyer_id "
            "WHERE c.id=%s ORDER BY o.checked_at DESC NULLS LAST LIMIT 20",
            (cid,),
        )
        for row in orders:
            row["order_ref"] = order_reference(row.pop("account_id"), row.pop("order_id"))
        return {
            "connected": enabled,
            "capabilities": ["payment_check", "purchase_selection", "resend", "support_record"]
            if enabled
            else [],
            "orders": orders,
            "pricing_enabled": os.getenv("BOOKFINDER_XIANYU_PRICING", "0") == "1",
            "unit_cents": int(os.getenv("BOOKFINDER_XIANYU_UNIT_CENTS", "100")),
            "quotes": pricing_context(self.repo, cid),
        }

    def verified(self, checkout_id):
        return payment_valid(self.repo, checkout_id)

    def request_sync(self, cid):
        self.repo.query(
            "UPDATE agent.xianyu_orders o SET checked_at=NULL,failures=0 "
            "FROM agent.conversations c WHERE c.id=%s AND c.account_id=o.account_id "
            "AND c.external_peer_id=o.buyer_id AND o.state<>'excluded'",
            (cid,),
        )

    def assert_purchase_change(self, cur, conversation):
        if cur.execute(
            "SELECT 1 FROM agent.xianyu_orders WHERE account_id=%s AND buyer_id=%s "
            "AND price_quote->>'state' IN ('applying','unknown') LIMIT 1",
            (conversation["account_id"], conversation["external_peer_id"]),
        ).fetchone():
            raise ValueError("PRICE_RESULT_PENDING")

    def validate_order_choice(self, cur, conversation, order_ref):
        if not order_ref:
            return
        orders = cur.execute(
            "SELECT account_id,order_id FROM agent.xianyu_orders WHERE account_id=%s "
            "AND buyer_id=%s AND state IN ('paid','unpaid')",
            (conversation["account_id"], conversation["external_peer_id"]),
        ).fetchall()
        if not any(order_reference(o["account_id"], o["order_id"]) == order_ref for o in orders):
            raise ValueError("ORDER_NOT_OWNED_OR_UNAVAILABLE")


def order_reference(account, order_id):
    """会话内供模型选择的引用，不包含真实订单号。"""
    return hashlib.sha256((account + ":" + order_id).encode()).hexdigest()[:24]
