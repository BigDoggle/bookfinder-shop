"""链接实际交付后确认免物流发货；结果不明时只回查，不重复提交。"""

import asyncio
import hashlib

from .payments import parse_order
from .pricing import ORDER_UNITS, QUOTE_CHECKOUT, QUOTE_PAYABLE
from .protocol import ChannelError


def shipping_fact(data, order_id):
    """状态数字不跨接口猜测；同时校验详情身份和明确的物流阶段文案。"""
    order = parse_order(data, order_id)
    args = data.get("utArgs", {})
    titles = [str(args.get("orderStatusName", ""))] + [
        str(c.get("data", {}).get("orderStatusInfo", {}).get("title", ""))
        for c in data["components"]
        if c.get("render") == "orderStatusVO"
    ]
    consistent = type(data.get("status")) is int and str(data["status"]) == str(
        args.get("orderStatus")
    )
    blocked = any(any(word in t for word in ("退款", "售后", "关闭", "取消")) for t in titles)
    shipped = (
        consistent
        and data["status"] == 3
        and not blocked
        and any(
            any(word in t for word in ("等待买家收货", "待买家收货", "待收货", "待买家确认收货"))
            for t in titles
        )
    )
    return order, shipped


class ShippingCoordinator:
    def __init__(self, payments):
        self.payments = payments
        self.runtime, self.repo = payments.runtime, payments.repo

    async def process(self):
        # 一笔多份订单必须全部分配且实际交付，不能第一本发完就结束整笔订单。
        rows = await asyncio.to_thread(
            self.repo.query,
            "SELECT o.* FROM agent.xianyu_orders o WHERE o.account_id=%s "
            "AND o.shipping_state IN ('pending','sending','unknown') "
            "AND o.listing_id=ANY(%s) "
            "AND (o.shipping_checked_at IS NULL OR "
            "o.shipping_checked_at<now()-interval '30 seconds') "
            "AND o.quantity>0 AND (SELECT count(*) FROM agent.xianyu_payment_allocations a "
            "JOIN agent.checkouts k ON k.id=a.checkout_id "
            "JOIN agent.conversations c ON c.id=k.conversation_id "
            "WHERE a.account_id=o.account_id AND a.order_id=o.order_id "
            "AND k.delivered_at IS NOT NULL "
            "AND k.payment_kind='xianyu' AND c.channel='xianyu' AND c.account_id=o.account_id "
            f"AND {QUOTE_CHECKOUT} AND c.external_peer_id=o.buyer_id)={ORDER_UNITS} "
            f"AND {QUOTE_PAYABLE} ORDER BY o.order_id LIMIT 20",
            (self.runtime.session.account, list(self.payments.allowed_listings)),
        )
        for row in rows:
            await self.confirm(row)

    async def update(self, row, state, code=None):
        await asyncio.to_thread(
            self.repo.query,
            "UPDATE agent.xianyu_orders SET shipping_state=%s,shipping_checked_at=now(),"
            "shipping_error=%s WHERE account_id=%s AND order_id=%s",
            (state, code, row["account_id"], row["order_id"]),
        )
        self.runtime.telemetry.emit(
            "xianyu.shipping_checked",
            state=state,
            code=code,
            level="ERROR" if state in {"unknown", "blocked"} else "WARNING" if code else "INFO",
            order_ref=hashlib.sha256(row["order_id"].encode()).hexdigest()[:12],
        )

    async def read(self, row):
        if self.runtime.session.account != row["account_id"]:
            raise ChannelError("SHIPPING_ACCOUNT_CHANGED")
        result = await self.runtime.session.signed(
            "mtop.idle.web.trade.order.detail", {"tid": row["order_id"]}
        )
        if self.runtime.session.account != row["account_id"]:
            raise ChannelError("SHIPPING_ACCOUNT_CHANGED")
        order, shipped = shipping_fact(result.get("data", {}), row["order_id"])
        if any(
            order[key] != row[key] for key in ("buyer_id", "listing_id", "quantity", "amount_cents")
        ):
            raise ChannelError("SHIPPING_ORDER_CHANGED")
        return order, shipped

    async def confirm(self, row):
        try:
            order, shipped = await self.read(row)
            if shipped:
                await self.update(row, "shipped")
                return
            if row["shipping_state"] != "pending":
                # 上次请求可能到达平台，即使暂时仍待发货也不自动再次写入。
                await self.update(row, "unknown", "SHIPPING_RESULT_UNKNOWN")
                return
            if order["state"] != "paid":
                await self.update(row, "blocked", "SHIPPING_ORDER_NOT_PAID")
                return
            claimed = await asyncio.to_thread(
                self.repo.query,
                "UPDATE agent.xianyu_orders SET shipping_state='sending',shipping_checked_at=now(),"
                "shipping_attempts=shipping_attempts+1 WHERE account_id=%s AND order_id=%s "
                "AND shipping_state='pending' RETURNING order_id",
                (row["account_id"], row["order_id"]),
                one=True,
            )
            if not claimed:
                return
            self.runtime.telemetry.emit(
                "xianyu.shipping_submitting",
                order_ref=hashlib.sha256(row["order_id"].encode()).hexdigest()[:12],
            )
            # 写前提交执行意图。网络异常、进程退出、成功后回读失败都只进入核对流程。
            await self.runtime.session.signed(
                "mtop.taobao.idle.logistic.consign.dummy",
                {"orderId": row["order_id"], "tradeText": "", "picList": [], "newUnconsign": True},
            )
            _, shipped = await self.read(row)
            await self.update(
                row,
                "shipped" if shipped else "unknown",
                None if shipped else "SHIPPING_RESULT_UNKNOWN",
            )
        except ChannelError as exc:
            await self.update(row, "unknown", exc.code)
