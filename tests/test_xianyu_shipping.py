"""发货副作用的门禁、未知结果和重复执行测试。"""

import asyncio
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from test_repository import PostgresTestCase

from bookfinder_shop.agent.repository import AgentRepository
from bookfinder_shop.channels.xianyu.protocol import ChannelError
from bookfinder_shop.channels.xianyu.repository import ChannelRepository
from bookfinder_shop.channels.xianyu.shipping import ShippingCoordinator, shipping_fact


def detail(status=2, title="等待卖家发货", quantity="1"):
    return {
        "seller": True,
        "orderId": "900000000000001",
        "peerUserId": "200",
        "itemId": "300",
        "status": status,
        "utArgs": {
            "orderId": "900000000000001",
            "orderStatus": str(status),
            "orderStatusName": title,
        },
        "components": [
            {
                "render": "orderInfoVO",
                "data": {
                    "itemInfo": {"buyAmount": quantity},
                    "priceInfo": {"amount": {"value": "1.00"}},
                },
            }
        ],
    }


class ShippingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.repo = SimpleNamespace(query=Mock(return_value={"order_id": "900000000000001"}))
        self.session = SimpleNamespace(account="100", signed=AsyncMock())
        runtime = SimpleNamespace(
            repo=self.repo, session=self.session, telemetry=SimpleNamespace(emit=Mock())
        )
        self.shipping = ShippingCoordinator(
            SimpleNamespace(runtime=runtime, repo=self.repo, allowed_listings={"300"})
        )
        self.row = dict(
            account_id="100",
            order_id="900000000000001",
            buyer_id="200",
            listing_id="300",
            quantity=1,
            amount_cents=100,
            shipping_state="pending",
        )

    async def test_confirm_and_read_back_then_no_duplicate_post(self):
        self.session.signed.side_effect = [
            {"data": detail()},
            {"data": {}},
            {"data": detail(3, "等待买家收货")},
        ]
        await self.shipping.confirm(self.row)
        self.assertEqual(self.session.signed.await_count, 3)
        self.assertEqual(
            self.session.signed.await_args_list[1].args[0],
            "mtop.taobao.idle.logistic.consign.dummy",
        )
        self.assertEqual(self.repo.query.call_args.args[1][0], "shipped")
        self.session.signed.reset_mock(side_effect=True)
        self.session.signed.return_value = {"data": detail(3, "等待买家收货")}
        await self.shipping.confirm(self.row)
        self.assertEqual(self.session.signed.await_count, 1)

    async def test_unknown_result_only_reads_even_if_still_paid(self):
        self.row["shipping_state"] = "sending"
        self.session.signed.return_value = {"data": detail()}
        await self.shipping.confirm(self.row)
        self.assertEqual(self.session.signed.await_count, 1)
        self.assertEqual(self.repo.query.call_args.args[1][0], "unknown")

    async def test_timeout_after_submit_does_not_retry(self):
        self.session.signed.side_effect = [{"data": detail()}, ChannelError("HTTP_REQUEST_FAILED")]
        await self.shipping.confirm(self.row)
        self.assertEqual(self.session.signed.await_count, 2)
        self.assertEqual(self.repo.query.call_args.args[1][0], "unknown")

    async def test_unpaid_refund_wrong_buyer_and_lost_claim_never_ship(self):
        cases = [detail(1), detail(2, "退款中"), {**detail(), "peerUserId": "201"}]
        for value in cases:
            self.session.signed.reset_mock(side_effect=True)
            self.session.signed.return_value = {"data": value}
            await self.shipping.confirm(self.row)
            self.assertEqual(self.session.signed.await_count, 1)
        self.repo.query.return_value = None
        self.session.signed.reset_mock()
        self.session.signed.return_value = {"data": detail()}
        await self.shipping.confirm(self.row)
        self.assertEqual(self.session.signed.await_count, 1)

    def test_status_number_alone_and_refund_cannot_prove_shipping(self):
        for value in (detail(3, ""), detail(3, "退款待收货")):
            self.assertFalse(shipping_fact(value, self.row["order_id"])[1])
        self.assertTrue(shipping_fact(detail(3, "等待买家收货"), self.row["order_id"])[1])

    async def test_selection_requires_every_unit_delivered_and_same_buyer(self):
        self.repo.query.return_value = []
        await self.shipping.process()
        sql = self.repo.query.call_args.args[0]
        for gate in (
            "k.delivered_at IS NOT NULL",
            "jsonb_array_length(o.price_quote->'checkout_ids')",
            "c.external_peer_id=o.buyer_id",
            "k.payment_kind='xianyu'",
        ):
            self.assertIn(gate, sql)
        self.session.signed.assert_not_awaited()


class ShippingDatabaseTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.repo = AgentRepository(self.pool)
        self.repo.initialize()
        self.repo.query(
            "TRUNCATE "
            "agent.xianyu_payment_allocations,agent.xianyu_orders,agent.checkouts,agent.outbox,agent.inbox,agent.media,agent.items,agent.conversations"
        )
        self.cid = ChannelRepository(self.repo).route("100", "400", "200")
        self.session = SimpleNamespace(
            account="100", signed=AsyncMock(return_value={"data": detail()})
        )
        runtime = SimpleNamespace(
            repo=self.repo, session=self.session, telemetry=SimpleNamespace(emit=Mock())
        )
        self.shipping = ShippingCoordinator(
            SimpleNamespace(runtime=runtime, repo=self.repo, allowed_listings={"300"})
        )
        self.repo.query(
            "INSERT INTO "
            "agent.xianyu_orders(account_id,order_id,buyer_id,listing_id,quantity,amount_cents,state)"
            " VALUES ('100','900000000000001','200','300',2,100,'paid')"
        )

    def checkout(self, delivered):
        iid, kid = uuid4(), uuid4()
        self.repo.query(
            "INSERT INTO agent.items(id,conversation_id,expected,operation_id)"
            " VALUES (%s,%s,'{}',%s)",
            (iid, self.cid, str(iid)),
        )
        self.repo.query(
            "INSERT INTO "
            "agent.checkouts(id,conversation_id,item_id,revision,selection_key,file_ids,payment_kind,delivered_at)"
            " VALUES (%s,%s,%s,1,%s,'[]','xianyu',CASE WHEN %s THEN now() ELSE"
            " NULL END)",
            (kid, self.cid, iid, "a" * 64, delivered),
        )
        self.repo.query(
            "INSERT INTO agent.xianyu_payment_allocations VALUES (%s,'100','900000000000001')",
            (kid,),
        )
        return kid

    def test_wait_for_every_unit_then_submit_once_and_reconcile(self):
        self.checkout(True)
        kid = self.checkout(False)
        asyncio.run(self.shipping.process())
        self.session.signed.assert_not_awaited()
        self.repo.query("UPDATE agent.checkouts SET delivered_at=now() WHERE id=%s", (kid,))
        self.session.signed.side_effect = [
            {"data": detail(quantity="2")},
            {"data": {}},
            {"data": detail(3, "已发货，待买家确认收货", quantity="2")},
        ]
        asyncio.run(self.shipping.process())
        row = self.repo.query(
            "SELECT shipping_state,shipping_attempts FROM agent.xianyu_orders", one=True
        )
        self.assertEqual(row, {"shipping_state": "shipped", "shipping_attempts": 1})
        self.session.signed.reset_mock()
        asyncio.run(self.shipping.process())
        self.session.signed.assert_not_awaited()

    def test_concurrent_claim_only_one_write_intent(self):
        def claim(_):
            return self.repo.query(
                "UPDATE agent.xianyu_orders SET "
                "shipping_state='sending',shipping_attempts=shipping_attempts+1 "
                "WHERE account_id='100' AND order_id='900000000000001' AND "
                "shipping_state='pending' RETURNING order_id",
                one=True,
            )

        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(claim, range(4)))
        self.assertEqual(sum(bool(r) for r in results), 1)
