"""商品原 ID 恢复上架、未知结果和保护内容的回归验证。"""

import asyncio
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from test_repository import PostgresTestCase

from bookfinder_shop.agent.repository import AgentRepository
from bookfinder_shop.channels.xianyu.listings import ListingCoordinator, restore_payload
from bookfinder_shop.channels.xianyu.protocol import ChannelError


def detail(status=1):
    return {
        "data": {
            "sellerDO": {"sellerId": "100"},
            "itemDO": {
                "itemId": "300",
                "itemStatus": status,
                "itemStatusStr": "卖掉了" if status == 1 else "在线",
            },
        }
    }


def template():
    return {
        "itemId": "300",
        "itemTextDTO": {"title": "Original title", "desc": "Original description"},
        "itemPriceDTO": {"priceInCent": "100"},
        "itemCatDTO": {"catId": "400"},
        "imageInfoDOList": [{"url": "https://example.invalid/cover.jpg"}],
        "quantity": "0",
        "itemStatus": "1",
    }


class ListingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.repo = SimpleNamespace(query=Mock(return_value={"listing_id": "300"}))
        self.session = SimpleNamespace(account="100", signed=AsyncMock())
        self.runtime = SimpleNamespace(
            repo=self.repo, session=self.session, telemetry=SimpleNamespace(emit=Mock())
        )
        self.listings = ListingCoordinator(
            SimpleNamespace(runtime=self.runtime, repo=self.repo, allowed_listings={"300"})
        )
        self.row = dict(
            account_id="100", listing_id="300", order_id="900000000000001", state="pending"
        )

    async def test_restore_same_id_then_read_available(self):
        self.session.signed.side_effect = [
            detail(),
            {"data": {"limited": False}},
            {"data": template()},
            {"data": {}},
            detail(0),
        ]
        await self.listings.restore(self.row)
        call = self.session.signed.await_args_list[3]
        self.assertEqual(call.args[0], "mtop.idle.pc.idleitem.edit")
        self.assertEqual(call.args[1]["itemId"], "300")
        self.assertEqual(call.args[1]["quantity"], "1")
        self.assertEqual(self.repo.query.call_args.args[1][0], "available")

    async def test_already_available_and_unknown_result_do_not_write(self):
        for state, status in [("pending", 0), ("applying", 1), ("unknown", 1)]:
            self.session.signed.reset_mock(side_effect=True)
            self.session.signed.return_value = detail(status)
            await self.listings.restore({**self.row, "state": state})
            self.assertEqual(self.session.signed.await_count, 1)

    async def test_limit_and_wrong_owner_do_not_edit(self):
        self.session.signed.side_effect = [detail(), {"data": {"limited": True}}]
        await self.listings.restore(self.row)
        self.assertEqual(self.session.signed.await_count, 2)
        self.assertEqual(self.repo.query.call_args.args[1][0], "blocked")
        self.session.signed.reset_mock(side_effect=True)
        d = detail()
        d["data"]["sellerDO"]["sellerId"] = "101"
        self.session.signed.return_value = d
        await self.listings.restore(self.row)
        self.assertEqual(self.session.signed.await_count, 1)

    async def test_timeout_after_edit_is_unknown_not_retry(self):
        self.session.signed.side_effect = [
            detail(),
            {"data": {"limited": False}},
            {"data": template()},
            ChannelError("HTTP_REQUEST_FAILED"),
        ]
        await self.listings.restore(self.row)
        self.assertEqual(self.session.signed.await_count, 4)
        self.assertEqual(self.repo.query.call_args.args[1][0], "unknown")

    async def test_deleted_listing_is_not_force_restored(self):
        data = detail(-9)
        data["data"]["itemDO"]["itemStatusStr"] = "已删除"
        self.session.signed.return_value = data
        await self.listings.restore(self.row)
        self.assertEqual(self.session.signed.await_count, 1)
        self.assertEqual(self.repo.query.call_args.args[1][0], "reviewing")
        self.assertEqual(self.repo.query.call_args.args[1][1], "LISTING_PUBLIC_UNAVAILABLE")

    def test_original_content_preserved_and_idempotency_key_stable(self):
        data = template()
        p, h = restore_payload(data, "300", "operation-one")
        again, h2 = restore_payload(data, "300", "operation-one")
        for key in ("itemTextDTO", "itemCatDTO", "itemPriceDTO", "imageInfoDOList"):
            self.assertEqual(p[key], data[key])
        self.assertEqual(p["uniqueCode"], again["uniqueCode"])
        self.assertEqual(h, h2)
        self.assertEqual(data["quantity"], "0")
        with self.assertRaises(ChannelError):
            restore_payload({}, "300", "operation")


class ListingDatabaseTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.repo = AgentRepository(self.pool)
        self.repo.initialize()
        self.repo.query(
            "TRUNCATE "
            "agent.xianyu_listings,agent.xianyu_payment_allocations,agent.xianyu_orders,agent.checkouts,agent.outbox,agent.inbox,agent.media,agent.items,agent.conversations"
        )
        self.session = SimpleNamespace(account="100", signed=AsyncMock(return_value=detail(0)))
        runtime = SimpleNamespace(
            repo=self.repo, session=self.session, telemetry=SimpleNamespace(emit=Mock())
        )
        self.listings = ListingCoordinator(
            SimpleNamespace(runtime=runtime, repo=self.repo, allowed_listings={"300"})
        )
        self.repo.query(
            "INSERT INTO "
            "agent.xianyu_orders(account_id,order_id,buyer_id,listing_id,quantity,amount_cents,state,shipping_state)"
            " VALUES "
            "('100','900000000000001','200','300',1,100,'unavailable','shipped')"
        )

    def test_same_generation_never_repeats_and_new_unfulfilled_sale_blocks_restore(self):
        asyncio.run(self.listings.process())
        self.session.signed.assert_awaited_once()
        self.session.signed.reset_mock()
        asyncio.run(self.listings.process())
        self.session.signed.assert_not_awaited()
        self.repo.query(
            "INSERT INTO "
            "agent.xianyu_orders(account_id,order_id,buyer_id,listing_id,quantity,amount_cents,state)"
            " VALUES ('100','900000000000002','201','300',1,100,'paid')"
        )
        asyncio.run(self.listings.process())
        self.session.signed.assert_not_awaited()
        self.repo.query(
            "UPDATE agent.xianyu_orders SET shipping_state='shipped' WHERE "
            "order_id='900000000000002'"
        )
        asyncio.run(self.listings.process())
        self.session.signed.assert_awaited_once()
        row = self.repo.query("SELECT state,order_id FROM agent.xianyu_listings", one=True)
        self.assertEqual(row, {"state": "available", "order_id": "900000000000002"})

    def test_concurrent_restore_claim_has_one_winner(self):
        self.repo.query(
            "INSERT INTO "
            "agent.xianyu_listings(account_id,listing_id,order_id,state) "
            "VALUES ('100','300','900000000000001','pending')"
        )

        def claim(_):
            return self.repo.query(
                "UPDATE agent.xianyu_listings SET state='applying' WHERE "
                "account_id='100' AND listing_id='300' AND state='pending' "
                "RETURNING listing_id",
                one=True,
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(claim, range(4)))
        self.assertEqual(sum(bool(r) for r in rows), 1)
