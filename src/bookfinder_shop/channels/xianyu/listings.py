"""恢复已售商品原 ID；不创建重复商品，不改变标题、图片、类目和价格。"""

import asyncio
import hashlib
import json
from uuid import NAMESPACE_URL, uuid5

from .protocol import ChannelError

TEMPLATE_KEYS = (
    "attribute_biz_line",
    "canBargain",
    "defaultPrice",
    "freebies",
    "itemTypeStr",
    "simpleItem",
    "supportBargainPrice",
    "topics",
    "baseParams",
    "itemAddrDTO",
    "itemCatDTO",
    "itemGroupDTO",
    "itemPostFeeDTO",
    "itemPriceDTO",
    "itemTextDTO",
    "itemTopicParams",
    "imageInfoDOList",
    "itemLabelExtList",
    "itemProperties",
    "itemSkuList",
    "userRightsProtocols",
)


def restore_payload(data, listing_id, operation_key):
    """沿用真实编辑详情，仅恢复库存和在售状态，不补造缺失的商品内容。"""
    if not isinstance(data, dict) or str(data.get("itemId")) != listing_id:
        raise ChannelError("LISTING_ID_MISMATCH")
    payload = {k: data[k] for k in TEMPLATE_KEYS if k in data}
    if not all(
        payload.get(k) for k in ("itemTextDTO", "itemPriceDTO", "imageInfoDOList", "itemCatDTO")
    ):
        raise ChannelError("LISTING_TEMPLATE_INCOMPLETE")
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    payload.update(
        itemId=listing_id,
        sourceId=listing_id,
        uniqueCode=str(uuid5(NAMESPACE_URL, operation_key)),
        bizcode="pcMainPublish",
        publishScene="pcMainPublish",
        quantity="1",
        itemStatus="0",
    )
    return payload, digest


class ListingCoordinator:
    def __init__(self, payments):
        self.payments, self.runtime, self.repo = payments, payments.runtime, payments.repo

    async def read(self, listing_id):
        account = self.runtime.session.account
        result = await self.runtime.session.signed(
            "mtop.taobao.idle.pc.detail", {"itemId": listing_id}
        )
        data = result.get("data", {})
        item = data.get("itemDO", {})
        if (
            account != self.runtime.session.account
            or str(data.get("sellerDO", {}).get("sellerId")) != account
            or str(item.get("itemId")) != listing_id
        ):
            raise ChannelError("LISTING_IDENTITY_MISMATCH")
        if type(item.get("itemStatus")) is int and item["itemStatus"] == 0:
            return "available"
        if item.get("itemStatus") == -9 and item.get("itemStatusStr") == "已删除":
            # 同一真实样本在 App 显示审核中时，公开详情也曾返回“已删除”。
            # 因此仅记录不可公开，不据此认定永久删除或重复提交。
            return "not_public"
        if (
            type(item.get("itemStatus")) is int
            and item["itemStatus"] == 1
            and item.get("itemStatusStr") == "卖掉了"
        ):
            return "sold"
        raise ChannelError("LISTING_STATUS_UNSUPPORTED")

    async def mark(self, row, state, code=None):
        await asyncio.to_thread(
            self.repo.query,
            "UPDATE agent.xianyu_listings SET state=%s,checked_at=now(),last_error=%s "
            "WHERE account_id=%s AND listing_id=%s AND order_id=%s",
            (state, code, row["account_id"], row["listing_id"], row["order_id"]),
        )
        self.runtime.telemetry.emit(
            "xianyu.listing_checked",
            state=state,
            code=code,
            listing_ref=hashlib.sha256(row["listing_id"].encode()).hexdigest()[:12],
            level="ERROR" if state in {"unknown", "blocked"} else "WARNING" if code else "INFO",
        )

    async def restore(self, row):
        try:
            status = await self.read(row["listing_id"])
            if status == "available":
                await self.mark(row, "available")
                return
            if status == "not_public":
                await self.mark(row, "reviewing", "LISTING_PUBLIC_UNAVAILABLE")
                return
            if row["state"] != "pending":
                await self.mark(row, "unknown", "LISTING_RESULT_UNKNOWN")
                return
            check = await self.runtime.session.signed(
                "mtop.idle.pc.idleitem.prepublish.check", {"itemId": row["listing_id"]}
            )
            if check.get("data", {}).get("limited") is not False:
                raise ChannelError("LISTING_PUBLISH_LIMITED")
            detail = await self.runtime.session.signed(
                "mtop.idle.pc.idleitem.editDetail", {"itemId": row["listing_id"]}
            )
            payload, digest = restore_payload(
                detail.get("data", {}),
                row["listing_id"],
                ":".join((row["account_id"], row["listing_id"], row["order_id"])),
            )
            claimed = await asyncio.to_thread(
                self.repo.query,
                "UPDATE agent.xianyu_listings "
                "SET state='applying',template_hash=%s,checked_at=now() "
                "WHERE account_id=%s AND listing_id=%s AND order_id=%s AND state='pending' "
                "RETURNING listing_id",
                (digest, row["account_id"], row["listing_id"], row["order_id"]),
                one=True,
            )
            if not claimed:
                return
            await self.runtime.session.signed("mtop.idle.pc.idleitem.edit", payload)
            state = await self.read(row["listing_id"])
            await self.mark(
                row,
                "available" if state == "available" else "unknown",
                None if state == "available" else "LISTING_RESULT_UNKNOWN",
            )
        except ChannelError as exc:
            await self.mark(
                row,
                "blocked"
                if exc.code
                in {
                    "LISTING_APP_REQUIRED",
                    "LISTING_PUBLISH_LIMITED",
                    "LISTING_STATUS_UNSUPPORTED",
                    "LISTING_TEMPLATE_INCOMPLETE",
                    "LISTING_IDENTITY_MISMATCH",
                }
                else "unknown",
                exc.code,
            )

    async def process(self):
        orders = await asyncio.to_thread(
            self.repo.query,
            "SELECT DISTINCT ON (listing_id) account_id,listing_id,order_id "
            "FROM agent.xianyu_orders o WHERE account_id=%s AND listing_id=ANY(%s) "
            "AND shipping_state='shipped' AND NOT EXISTS(SELECT 1 FROM agent.xianyu_orders other "
            "WHERE other.account_id=o.account_id AND other.listing_id=o.listing_id "
            "AND other.state='paid' AND other.shipping_state<>'shipped') "
            "ORDER BY listing_id,order_id DESC",
            (self.runtime.session.account, list(self.payments.allowed_listings)),
        )
        for order in orders:
            # 上次恢复已确认，且这次又完成一笔新订单，才开启下一轮。
            await asyncio.to_thread(
                self.repo.query,
                "INSERT INTO agent.xianyu_listings(account_id,listing_id,order_id,state) "
                "VALUES (%s,%s,%s,'pending') ON CONFLICT(account_id,listing_id) DO UPDATE "
                "SET order_id=EXCLUDED.order_id,state='pending',template_hash=NULL,"
                "checked_at=NULL,last_error=NULL "
                "WHERE xianyu_listings.state IN ('available','reviewing') "
                "AND xianyu_listings.order_id<>EXCLUDED.order_id",
                (order["account_id"], order["listing_id"], order["order_id"]),
            )
        rows = await asyncio.to_thread(
            self.repo.query,
            "SELECT * FROM agent.xianyu_listings WHERE account_id=%s AND listing_id=ANY(%s) "
            "AND state IN ('pending','applying','unknown','reviewing') "
            "AND NOT EXISTS(SELECT 1 FROM agent.xianyu_orders o "
            "WHERE o.account_id=xianyu_listings.account_id "
            "AND o.listing_id=xianyu_listings.listing_id "
            "AND o.state='paid' AND o.shipping_state<>'shipped') "
            "AND (checked_at IS NULL OR checked_at<now()-"
            "CASE WHEN state='reviewing' THEN interval '2 minutes' "
            "ELSE interval '30 seconds' END) LIMIT 20",
            (self.runtime.session.account, list(self.payments.allowed_listings)),
        )
        for row in rows:
            await self.restore(row)

    def status(self):
        return self.repo.query(
            "SELECT right(listing_id,6) AS listing_suffix,state,last_error,checked_at "
            "FROM agent.xianyu_listings WHERE account_id=%s ORDER BY checked_at DESC LIMIT 20",
            (self.runtime.session.account,),
        )
