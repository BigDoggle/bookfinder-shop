"""真实隔离 PG 与合成订单验证付款门禁，不触发真实付款或网盘发布。"""

import asyncio
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import test_agent_flow as flow
from psycopg.types.json import Jsonb
from test_repository import PostgresTestCase

from bookfinder_shop.agent.repository import AgentRepository
from bookfinder_shop.agent.settings import Settings
from bookfinder_shop.agent.shopping import ShoppingCoordinator
from bookfinder_shop.agent.telemetry import Telemetry
from bookfinder_shop.books.delivery import DeliveryService
from bookfinder_shop.books.delivery_repository import DeliveryRepository
from bookfinder_shop.books.storage import FileStore
from bookfinder_shop.books.tools import BookTools
from bookfinder_shop.channels.xianyu.payments import (
    PaymentCoordinator,
    order_hints,
    parse_order,
    payment_valid,
)
from bookfinder_shop.channels.xianyu.protocol import ChannelError
from bookfinder_shop.channels.xianyu.repository import ChannelRepository

ORDER = "900000000000001"


def detail(status=2, quantity="1", buyer="200", listing="300"):
    return {
        "seller": True,
        "orderId": ORDER,
        "peerUserId": buyer,
        "itemId": listing,
        "status": status,
        "utArgs": {"orderId": ORDER, "orderStatus": str(status)},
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


class OrderParserTests(unittest.TestCase):
    def test_actual_status_contract_and_role_identity(self):
        self.assertEqual(parse_order(detail(1), ORDER)["state"], "unpaid")
        self.assertEqual(parse_order(detail(2), ORDER)["state"], "paid")
        for status in (3, 4, 5, 11, 99):
            self.assertEqual(parse_order(detail(status), ORDER)["state"], "unavailable")
        data = detail()
        data["seller"] = False
        with self.assertRaises(ChannelError):
            parse_order(data, ORDER)
        with self.assertRaises(ChannelError):
            parse_order(detail(), "900000000000002")
        data = detail()
        data["utArgs"]["orderStatus"] = "1"
        self.assertEqual(parse_order(data, ORDER)["state"], "unavailable")
        data = detail()
        data["utArgs"]["orderStatusName"] = "退款处理中"
        self.assertEqual(parse_order(data, ORDER)["state"], "unavailable")

    def test_amount_quantity_and_hints_are_not_payment_facts(self):
        for quantity in ("0", "1.1", True, "1001"):
            with self.assertRaises(ChannelError):
                parse_order(detail(quantity=quantity), ORDER)
        for amount in ("NaN", "Infinity", "0", "-1", "1.001", "1e999999999"):
            data = detail()
            data["components"][0]["data"]["priceInfo"]["amount"]["value"] = amount
            with self.assertRaises(ChannelError):
                parse_order(data, ORDER)
        self.assertEqual(
            order_hints({"1": {"10": {"reminderUrl": f"fleamarket://order_detail?id={ORDER}"}}}),
            [ORDER],
        )
        self.assertFalse(order_hints({"text": "我已经付款了"}))
        self.assertFalse(order_hints({"text": f"https://evil.invalid/order?id={ORDER}"}))
        for data in (
            None,
            [],
            {"seller": True, "utArgs": None},
            {**detail(), "components": [{"data": None}]},
        ):
            with self.assertRaises(ChannelError):
                parse_order(data, ORDER)


class PaymentTests(PostgresTestCase):
    fixture = flow.FlowTests.fixture
    confirmed = flow.FlowTests.confirmed

    def setUp(self):
        super().setUp()
        self.repo = AgentRepository(self.pool)
        self.repo.initialize()
        self.repo.query(
            "TRUNCATE agent.xianyu_payment_allocations,agent.xianyu_orders,"
            "agent.checkouts,agent.outbox,agent.inbox,agent.media,agent.items,agent.conversations"
        )
        self.cid = ChannelRepository(self.repo).route("100", "400", "200")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = Settings(
            os.environ["BOOKFINDER_TEST_DSN"], "placeholder", storage_root=Path(self.temp.name)
        )
        self.books = BookTools(None, self.repository, FileStore(self.settings.storage_root))
        self.logs = Telemetry(Path(self.temp.name) / "logs")
        self.addCleanup(self.logs.close)
        self.client = flow.FakeBdpan()
        delivery = DeliveryService(self.books, DeliveryRepository(self.pool), self.client)
        self.shopping = ShoppingCoordinator(
            self.repo, self.books, delivery, self.logs, self.settings
        )
        self.session = SimpleNamespace(
            account="100", signed=AsyncMock(return_value={"data": detail()})
        )
        self.runtime = SimpleNamespace(
            repo=self.repo,
            session=self.session,
            telemetry=self.logs,
            service=SimpleNamespace(shopping=self.shopping, wake=Mock()),
        )
        self.payments = PaymentCoordinator(self.runtime, {"300"})
        self.payments.discovered_at["400"] = time.monotonic()
        self.payments.history_complete.add("400")
        self.payments.observe([ORDER])

    def run_async(self, coro):
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            return runner.run(coro)

    def test_paid_history_remains_after_refund_state_changes(self):
        async def scenario():
            await self.payments.refresh(ORDER)
            first = self.repo.query(
                "SELECT paid_seen_at FROM agent.xianyu_orders WHERE order_id=%s", (ORDER,), one=True
            )["paid_seen_at"]
            self.assertIsNotNone(first)
            refund = detail()
            refund["utArgs"]["orderStatusName"] = "退款处理中"
            self.session.signed.return_value = {"data": refund}
            await self.payments.refresh(ORDER)
            row = self.repo.query(
                "SELECT * FROM agent.xianyu_orders WHERE order_id=%s", (ORDER,), one=True
            )
            self.assertEqual(row["state"], "unavailable")
            self.assertEqual(row["trade_phase"], "refund_review")
            self.assertEqual(row["paid_seen_at"], first)

        self.run_async(scenario())

    def ready(self):
        if hasattr(self, "prepared_item"):
            original = self.prepared_item
            item = self.repo.save_search(
                self.cid, str(uuid4()), original["expected"], original["candidates"]
            )
            seq = self.repo.receive(self.cid, str(uuid4()), "就是这本")["seq"]
            self.repo.select(
                self.cid, item["id"], 1, original["selections"][0], {"message_seq": seq}
            )
        else:
            self.prepared_item, _ = self.confirmed()
        self.shopping.sync()
        self.repo.query("UPDATE agent.checkouts SET delivery_requested_seq=1")
        refs = [
            {"item_id": str(i["id"]), "revision": i["revision"]} for i in self.repo.items(self.cid)
        ]
        self.repo.query(
            "UPDATE agent.conversations SET purchase_intent=%s WHERE id=%s",
            (Jsonb({"items": refs, "message_seq": 1}), self.cid),
        )
        return self.repo.query(
            "SELECT * FROM agent.checkouts ORDER BY created_at DESC LIMIT 1", one=True
        )

    def test_unpaid_prompts_once_without_links(self):
        checkout = self.ready()
        self.assertFalse([x for x in self.repo.pending(self.cid, 0) if x["kind"] == "result"])
        self.run_async(self.payments.notify_ready())
        self.assertFalse([x for x in self.repo.pending(self.cid, 0) if x["kind"] == "result"])
        self.session.signed.return_value = {"data": detail(1)}
        self.assertFalse(self.run_async(self.payments.refresh(ORDER)))
        self.payments.allocate()
        self.run_async(self.payments.notify_ready())
        self.run_async(self.payments.notify_ready())
        notices = [x for x in self.repo.pending(self.cid, 0) if x["kind"] == "result"]
        self.assertEqual(len(notices), 1)
        self.assertIn("awaiting_payment", notices[0]["content"])
        self.assertFalse(payment_valid(self.repo, checkout["id"]))
        self.assertEqual(self.shopping.delivery_message(self.cid), ("", []))
        self.assertIsNone(
            self.repo.query("SELECT paid_at FROM agent.checkouts", one=True)["paid_at"]
        )

    def test_readonly_history_discovers_order_without_customer_order_number(self):
        connection = SimpleNamespace(
            request=AsyncMock(
                return_value={
                    "code": 200,
                    "body": {
                        "userMessageModels": [
                            {
                                "message": {
                                    "extension": {
                                        "reminderUrl": f"fleamarket://order_detail?id={ORDER}"
                                    }
                                }
                            }
                        ]
                    },
                }
            )
        )
        self.repo.query("DELETE FROM agent.xianyu_orders")
        self.run_async(self.payments.discover(connection, "400"))
        self.assertIsNotNone(self.repo.query("SELECT * FROM agent.xianyu_orders", one=True))
        request = connection.request.call_args.args[0]
        self.assertEqual(request["lwp"], "/r/MessageManager/listUserMessages")
        self.assertFalse(self.repo.query("SELECT * FROM agent.checkouts"))
        self.ready()
        self.payments.discovered_at.clear()
        self.run_async(self.payments.notify_ready())
        self.assertFalse([x for x in self.repo.pending(self.cid, 0) if x["kind"] == "result"])

    def test_incomplete_history_is_not_treated_as_no_payment(self):
        connection = SimpleNamespace(
            request=AsyncMock(
                return_value={
                    "code": 200,
                    "body": {"userMessageModels": [], "hasMore": 1, "nextCursor": 42},
                }
            )
        )
        self.ready()
        self.run_async(self.payments.discover(connection, "400"))
        self.assertNotIn("400", self.payments.history_complete)
        self.assertLessEqual(connection.request.await_count, 3)
        self.run_async(self.payments.notify_ready())
        self.assertFalse([x for x in self.repo.pending(self.cid, 0) if x["kind"] == "result"])

    def test_history_scan_visits_buyers_beyond_the_first_batch(self):
        channel = ChannelRepository(self.repo)
        for number in range(25):
            channel.route("100", str(1000 + number), str(2000 + number))
        found = set()
        for _ in range(3):
            found.update(x["external_chat_id"] for x in self.payments.history_chats())
        self.assertEqual(len(found), 26)
        self.assertFalse(self.payments.bootstrap)

    def test_prepaid_order_delivers_only_after_actual_send_receipt(self):
        self.assertTrue(self.run_async(self.payments.refresh(ORDER)))
        self.payments.allocate()
        checkout = self.ready()
        self.payments.allocate()
        self.run_async(self.payments.notify_ready())
        self.run_async(self.payments.notify_ready())
        self.assertTrue(payment_valid(self.repo, checkout["id"]))
        notices = [x for x in self.repo.pending(self.cid, 0) if x["kind"] == "result"]
        self.assertEqual(len(notices), 1)
        self.assertIn("platform_payment_verified", notices[0]["content"])
        content, ids = self.shopping.delivery_message(self.cid)
        self.assertIn("pan.baidu.com", content)
        seq = self.repo.latest(self.cid)
        self.assertTrue(self.repo.finish(self.cid, seq, content, [], checkout_ids=ids))
        self.assertIsNone(
            self.repo.query("SELECT delivered_at FROM agent.checkouts", one=True)["delivered_at"]
        )
        store = ChannelRepository(self.repo)
        row = store.claim("100")
        self.run_async(self.payments.verify_for_send(row))
        store.record(row["id"], [{"state": "sent"}], "sent")
        self.assertIsNotNone(
            self.repo.query("SELECT delivered_at FROM agent.checkouts", one=True)["delivered_at"]
        )
        self.assertEqual(self.shopping.delivery_message(self.cid), ("", []))

    def test_order_quantity_is_not_double_spent_under_concurrent_allocators(self):
        for _ in range(3):
            self.ready()
        self.session.signed.return_value = {"data": detail(quantity="2")}
        self.run_async(self.payments.refresh(ORDER))
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: self.payments.allocate(), range(3)))
        self.assertEqual(
            self.repo.query("SELECT count(*) n FROM agent.xianyu_payment_allocations", one=True)[
                "n"
            ],
            2,
        )
        self.assertEqual(
            self.repo.query(
                "SELECT count(*) n FROM agent.checkouts WHERE paid_at IS NULL", one=True
            )["n"],
            1,
        )

    def test_foreign_buyer_and_unapproved_product_cannot_credit_checkout(self):
        checkout = self.ready()
        self.session.signed.return_value = {"data": detail(buyer="201")}
        self.run_async(self.payments.refresh(ORDER))
        self.payments.allocate()
        self.assertFalse(payment_valid(self.repo, checkout["id"]))
        self.session.signed.return_value = {"data": detail(listing="301")}
        self.assertFalse(self.run_async(self.payments.refresh(ORDER)))
        self.assertEqual(
            self.repo.query("SELECT state FROM agent.xianyu_orders", one=True)["state"], "excluded"
        )
        self.assertEqual(self.shopping.delivery_message(self.cid), ("", []))

    def test_expired_check_network_failure_and_refund_block_queued_delivery(self):
        checkout = self.ready()
        self.run_async(self.payments.refresh(ORDER))
        self.payments.allocate()
        content, ids = self.shopping.delivery_message(self.cid)
        seq = self.repo.latest(self.cid)
        self.assertTrue(self.repo.finish(self.cid, seq, content, [], checkout_ids=ids))
        row = ChannelRepository(self.repo).claim("100")
        self.repo.query("UPDATE agent.xianyu_orders SET checked_at=now()-interval '31 seconds'")
        self.assertFalse(payment_valid(self.repo, checkout["id"]))
        self.session.signed.side_effect = ChannelError("HTTP_REQUEST_FAILED")
        with self.assertRaises(ChannelError):
            self.run_async(self.payments.verify_for_send(row))
        self.assertEqual(self.shopping.delivery_message(self.cid), ("", []))
        self.session.signed.side_effect = None
        refunded = detail()
        refunded["utArgs"]["orderStatusName"] = "退款处理中"
        self.session.signed.return_value = {"data": refunded}
        with self.assertRaises(ChannelError):
            self.run_async(self.payments.verify_for_send(row))
        self.assertIsNone(
            self.repo.query("SELECT delivered_at FROM agent.checkouts", one=True)["delivered_at"]
        )
