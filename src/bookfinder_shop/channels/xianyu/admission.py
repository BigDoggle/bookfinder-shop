"""确定性的商品准入；不读取正文、不让模型决定是否接待。"""

import asyncio
import re
from dataclasses import dataclass

from .protocol import ChannelError, frame


def platform_id(value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise ChannelError("ADMISSION_ID_UNKNOWN")
    value = str(value).removesuffix("@goofish")
    if not re.fullmatch(r"[0-9]{1,32}", value):
        raise ChannelError("ADMISSION_ID_UNKNOWN")
    return value


@dataclass(frozen=True)
class Scope:
    account: str
    chat: str
    peer: str
    listing: str


def conversation_scope(row, account, chat, allowed):
    """只使用官方会话扩展和参与者；正文里的商品链接不能作为准入依据。"""
    if not isinstance(row, dict) or type(row.get("type")) is not int or row["type"] != 1:
        raise ChannelError("ADMISSION_NOT_PRIVATE_CHAT")
    single = row.get("singleChatUserConversation")
    conv = single.get("singleChatConversation") if isinstance(single, dict) else None
    if not isinstance(conv, dict) or conv.get("cid") != f"{chat}@goofish":
        raise ChannelError("ADMISSION_CHAT_MISMATCH")
    ext = conv.get("extension")
    if not isinstance(ext, dict):
        raise ChannelError("ADMISSION_PRODUCT_UNKNOWN")
    listing = platform_id(ext.get("itemId"))
    if listing not in allowed:
        raise ChannelError("ADMISSION_PRODUCT_EXCLUDED")
    if platform_id(ext.get("itemSellerId")) != account:
        raise ChannelError("ADMISSION_NOT_SELLER")
    participants = {platform_id(conv.get(k)) for k in ("pairFirst", "pairSecond")}
    if account not in participants or len(participants) != 2:
        raise ChannelError("ADMISSION_PARTICIPANTS_UNKNOWN")
    return Scope(account, chat, (participants - {account}).pop(), listing)


class Admission:
    def __init__(self, runtime, allowed, order_only=()):
        self.runtime = runtime
        self.active = frozenset(allowed)
        self.order_only = frozenset(order_only) - self.active
        self.allowed = self.active | self.order_only

    async def resolve(self, chat, peer=None):
        account = platform_id(self.runtime.session.account)
        chat = platform_id(chat)
        if not self.allowed:
            raise ChannelError("ADMISSION_NO_PRODUCTS")
        connection = self.runtime.connection
        if connection is None:
            raise ChannelError("ADMISSION_OFFLINE")
        # 每次取当前会话，不能永久缓存“此买家曾咨询过找书”。
        result = await connection.request(frame("/r/Conversation/getByCids", [[f"{chat}@goofish"]]))
        rows = result.get("body")
        if not isinstance(rows, list) or len(rows) != 1:
            raise ChannelError("ADMISSION_CONVERSATION_UNKNOWN")
        scope = conversation_scope(rows[0], account, chat, self.allowed)
        if peer is not None and scope.peer != peer:
            raise ChannelError("ADMISSION_PEER_MISMATCH")
        if scope.listing in self.order_only:
            # 保留曾付款客户的沟通资格，与当前付款/退款状态及公开商品是否仍可访问无关。
            existing = await asyncio.to_thread(
                self.runtime.repo.query,
                "SELECT 1 FROM agent.conversations c JOIN agent.xianyu_orders o "
                "ON o.account_id=c.account_id AND o.buyer_id=c.external_peer_id "
                "WHERE c.channel='xianyu' AND c.account_id=%s AND c.external_chat_id=%s "
                "AND c.external_peer_id=%s AND c.channel_scope->>'listing_id'=%s "
                "AND o.listing_id=%s AND (o.paid_seen_at IS NOT NULL OR EXISTS("
                "SELECT 1 FROM agent.xianyu_payment_allocations a JOIN agent.checkouts k "
                "ON k.id=a.checkout_id WHERE a.account_id=o.account_id AND "
                "a.order_id=o.order_id AND k.conversation_id=c.id AND k.paid_at IS NOT NULL)) "
                "LIMIT 1",
                (account, chat, scope.peer, scope.listing, scope.listing),
                one=True,
            )
            if not existing or self.runtime.session.account != account:
                raise ChannelError("ADMISSION_EXISTING_ORDER_REQUIRED")
            return scope
        result = await self.runtime.session.signed(
            "mtop.taobao.idle.pc.detail", {"itemId": scope.listing}
        )
        data = result.get("data")
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("itemDO"), dict)
            or not isinstance(data.get("sellerDO"), dict)
            or str(data["itemDO"].get("itemId")) != scope.listing
            or str(data["sellerDO"].get("sellerId")) != account
            or self.runtime.session.account != account
        ):
            raise ChannelError("ADMISSION_OWNERSHIP_UNKNOWN")
        return scope
