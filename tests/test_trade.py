"""隔离数据库验证购买意图、付款保护、售后与补发，所有平台网络均为替身。"""

import asyncio
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from langgraph.checkpoint.memory import InMemorySaver
from psycopg.types.json import Jsonb
from test_agent import model, tool_call
from test_repository import PostgresTestCase
from test_xianyu_payments import ORDER, detail

from bookfinder_shop.agent.harness import RunContext, build_harness
from bookfinder_shop.agent.repository import AgentRepository
from bookfinder_shop.agent.settings import Settings
from bookfinder_shop.agent.shopping import selection_key
from bookfinder_shop.agent.trade import TradeService
from bookfinder_shop.channels.commerce import commerce_for
from bookfinder_shop.channels.xianyu.commerce import order_reference
from bookfinder_shop.channels.xianyu.payments import PaymentCoordinator, payment_valid
from bookfinder_shop.channels.xianyu.pricing import PricingCoordinator
from bookfinder_shop.channels.xianyu.repository import ChannelRepository


class TradeTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.repo = AgentRepository(self.pool)
        self.repo.initialize()
        self.repo.query(
            "TRUNCATE agent.xianyu_payment_allocations,agent.xianyu_orders,agent.checkouts,"
            "agent.outbox,agent.inbox,agent.media,agent.items,agent.conversations"
        )
        self.cid = ChannelRepository(self.repo).route("100", "400", "200")
        self.trade = TradeService(self.repo)
        self.runtime = SimpleNamespace(
            repo=self.repo,
            session=SimpleNamespace(
                account="100", signed=AsyncMock(return_value={"data": detail()})
            ),
            telemetry=SimpleNamespace(emit=Mock()),
            service=SimpleNamespace(
                shopping=SimpleNamespace(current=Mock(), notify=Mock()), wake=Mock()
            ),
        )
        self.payments = PaymentCoordinator(self.runtime, {"300"})
        self.payments.observe([ORDER])

    def book(self, title):
        item = self.repo.save_search(self.cid, str(uuid4()), {"title": title}, [])
        self.repo.query(
            "UPDATE agent.items SET confirmed=%s WHERE id=%s", (Jsonb({"revision": 1}), item["id"])
        )
        kid = uuid4()
        self.repo.query(
            "INSERT INTO agent.checkouts(id,conversation_id,item_id,revision,selection_key,"
            "file_ids,ready_at) "
            "VALUES (%s,%s,%s,1,%s,'[]',now())",
            (kid, self.cid, item["id"], selection_key(item)),
        )
        return {"item_id": str(item["id"]), "revision": 1}, kid

    def message(self, text="只要第一本"):
        return self.repo.receive(self.cid, str(uuid4()), text)["seq"]

    def pay(self):
        asyncio.run(self.payments.refresh(ORDER))
        self.payments.allocate()

    def test_consulted_books_are_not_purchase_and_only_selected_book_consumes_order(self):
        first, kid = self.book("Algebra")
        _, other = self.book("Physics")
        self.pay()
        self.assertFalse(payment_valid(self.repo, kid))
        self.trade.choose(self.cid, [first], self.message())
        self.pay()
        self.assertTrue(payment_valid(self.repo, kid))
        self.assertFalse(payment_valid(self.repo, other))

    def test_harness_uses_purchase_tool_without_platform_write_or_fixed_customer_phrase(self):
        first, _ = self.book("Algebra")
        self.book("Physics")
        seq = self.message("先只要代数，另外那本不要")
        scripted = model(
            tool_call(
                "choose_purchase",
                {
                    "item_ids": [first["item_id"]],
                    "revisions": [1],
                    "message_seq": seq,
                },
            ),
            tool_call("CustomerReply", {"text": "那就只要代数这本。", "presentations": []}),
        )
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(
                os.environ["BOOKFINDER_TEST_DSN"], "placeholder", storage_root=Path(directory)
            )
            graph = build_harness(
                settings, self.repo, Mock(), self.runtime.telemetry, InMemorySaver(), model=scripted
            )
            result = asyncio.run(
                graph.ainvoke(
                    {"messages": []},
                    {"configurable": {"thread_id": str(self.cid)}},
                    context=RunContext.create(str(self.cid), uuid4().hex, settings),
                )
            )
        self.assertEqual(result["structured_response"]["text"], "那就只要代数这本。")
        self.assertEqual(self.repo.conversation(self.cid)["purchase_intent"]["items"], [first])
        self.runtime.session.signed.assert_not_awaited()

    def test_refusal_stops_unpaid_purchase_and_stale_message_or_foreign_item_rejected(self):
        first, _ = self.book("Algebra")
        seq = self.message()
        self.trade.choose(self.cid, [first], seq)
        latest = self.message("不要了")
        with self.assertRaisesRegex(ValueError, "NEW_INPUT_PENDING"):
            self.trade.choose(self.cid, [first], seq)
        result = self.trade.choose(self.cid, [], latest)
        self.assertFalse(result["platform_order_cancelled"])
        self.pay()
        self.assertFalse(self.repo.query("SELECT * FROM agent.xianyu_payment_allocations"))
        with self.assertRaisesRegex(ValueError, "STALE"):
            self.trade.choose(self.cid, [{"item_id": str(uuid4()), "revision": 1}], latest)

    def test_paid_book_cannot_be_cancelled_or_silently_changed(self):
        first, kid = self.book("Algebra")
        self.trade.choose(self.cid, [first], self.message())
        self.pay()
        with self.assertRaisesRegex(ValueError, "PAID_PURCHASE"):
            self.repo.cancel(self.cid, first["item_id"], 1)
        with self.assertRaisesRegex(ValueError, "PAID_PURCHASE"):
            self.repo.save_search(self.cid, "change", {"title": "Physics"}, [], first["item_id"], 1)
        self.assertTrue(payment_valid(self.repo, kid))

    def test_agent_authorizes_delivery_and_cannot_authorize_foreign_or_unpaid_checkout(self):
        first, kid = self.book("Algebra")
        seq = self.message()
        with self.assertRaisesRegex(ValueError, "NOT_VERIFIED"):
            self.trade.deliver(self.cid, [kid], seq)
        self.trade.choose(self.cid, [first], seq)
        self.pay()
        self.trade.deliver(self.cid, [kid], seq)
        self.assertEqual(
            self.repo.query("SELECT delivery_requested_seq AS n FROM agent.checkouts", one=True)[
                "n"
            ],
            seq,
        )
        with self.assertRaisesRegex(ValueError, "NOT_VERIFIED"):
            self.trade.deliver(self.cid, [uuid4()], seq)

    def test_multiple_unpaid_orders_require_explicit_choice_before_quoting(self):
        first, kid = self.book("Algebra")
        self.book("Physics")
        self.repo.query(
            "UPDATE agent.xianyu_orders SET buyer_id='200',listing_id='300',state='unpaid',"
            "quantity=1,amount_cents=100"
        )
        other = "900000000000002"
        self.repo.query(
            "INSERT INTO agent.xianyu_orders(account_id,order_id,buyer_id,listing_id,"
            "state,quantity,amount_cents) "
            "VALUES ('100',%s,'200','300','unpaid',1,100)",
            (other,),
        )
        seq = self.message()
        self.trade.choose(self.cid, [first], seq)
        pricing = PricingCoordinator(self.payments, 100)
        self.assertIsNone(pricing.save_quote({"order_id": ORDER}))
        self.trade.choose(self.cid, [first], seq, order_reference("100", other))
        self.assertIsNone(pricing.save_quote({"order_id": ORDER}))
        quote = pricing.save_quote({"order_id": other})
        self.assertEqual(quote["checkout_ids"], [str(kid)])
        context = commerce_for(self.repo, "xianyu").context(self.cid)
        self.assertEqual(len(context["orders"]), 2)
        self.assertNotIn(ORDER, str(context))

    def test_purchase_change_and_price_claim_are_serialized(self):
        first, _ = self.book("Algebra")
        self.repo.query(
            "UPDATE agent.xianyu_orders SET buyer_id='200',listing_id='300',state='unpaid',"
            "quantity=1,amount_cents=100"
        )
        self.trade.choose(self.cid, [first], self.message())
        pricing = PricingCoordinator(self.payments, 100)
        row = {"account_id": "100", "order_id": ORDER}
        quote = pricing.save_quote(row)
        latest = self.message("不要了")

        def stop():
            try:
                self.trade.choose(self.cid, [], latest)
                return True
            except ValueError as exc:
                self.assertEqual(str(exc), "PRICE_RESULT_PENDING")
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            claim = pool.submit(pricing.claim, row, quote)
            stopped = pool.submit(stop)
            self.assertNotEqual(bool(claim.result()), stopped.result())

    def test_refund_blocks_delivery_and_withdrawal_recovers_without_reallocation(self):
        first, kid = self.book("Algebra")
        self.trade.choose(self.cid, [first], self.message())
        self.pay()
        refunded = detail()
        refunded["utArgs"]["orderStatusName"] = "退款申请中"
        self.runtime.session.signed.return_value = {"data": refunded}
        asyncio.run(self.payments.refresh(ORDER))
        self.assertFalse(payment_valid(self.repo, kid))
        self.payments.observe([ORDER])
        self.assertIsNone(
            self.repo.query("SELECT checked_at FROM agent.xianyu_orders", one=True)["checked_at"]
        )
        self.runtime.session.signed.return_value = {"data": detail()}
        self.pay()
        self.assertTrue(payment_valid(self.repo, kid))
        self.assertEqual(len(self.repo.query("SELECT * FROM agent.xianyu_payment_allocations")), 1)
        self.assertEqual(
            len(
                [x for x in self.repo.pending(self.cid, 0) if "trade_state_changed" in x["content"]]
            ),
            2,
        )

    def test_repeated_refund_cycles_are_not_swallowed_by_event_deduplication(self):
        first, kid = self.book("Algebra")
        self.trade.choose(self.cid, [first], self.message())
        self.pay()
        for _ in range(2):
            for refund in (True, False):
                self.payments.observe([ORDER])
                data = detail()
                if refund:
                    data["utArgs"]["orderStatusName"] = "退款申请中"
                self.runtime.session.signed.return_value = {"data": data}
                asyncio.run(self.payments.refresh(ORDER))
                self.assertEqual(payment_valid(self.repo, kid), not refund)
        events = [
            x for x in self.repo.pending(self.cid, 0) if "trade_state_changed" in x["content"]
        ]
        self.assertEqual(len(events), 4)

    def test_resend_requires_request_current_order_and_original_buyer(self):
        first, kid = self.book("Algebra")
        self.trade.choose(self.cid, [first], self.message())
        self.pay()
        self.repo.query("UPDATE agent.checkouts SET delivered_at=now()")
        shipped = detail(3)
        shipped["utArgs"]["orderStatusName"] = "已发货，待买家确认收货"
        self.runtime.session.signed.return_value = {"data": shipped}
        asyncio.run(self.payments.refresh(ORDER))
        self.assertFalse(payment_valid(self.repo, kid))
        with patch.dict(os.environ, {"BOOKFINDER_XIANYU_PAYMENTS": "1"}):
            self.trade.resend(self.cid, kid, self.message("再发一下"))
        self.assertFalse(payment_valid(self.repo, kid))  # 请求会使旧核验失效。
        asyncio.run(self.payments.refresh(ORDER))
        self.assertTrue(payment_valid(self.repo, kid))
        self.repo.query("UPDATE agent.xianyu_orders SET buyer_id='999'")
        self.assertFalse(payment_valid(self.repo, kid))

    def test_concurrent_allocation_and_support_record_do_not_refund_or_duplicate_units(self):
        first, kid = self.book("Algebra")
        self.trade.choose(self.cid, [first], self.message())
        asyncio.run(self.payments.refresh(ORDER))
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: self.payments.allocate(), range(3)))
        self.assertEqual(len(self.repo.query("SELECT * FROM agent.xianyu_payment_allocations")), 1)
        result = self.trade.support(self.cid, kid, self.message("我想退款"), "refund_request")
        self.assertFalse(result["refund_executed"])
        self.assertTrue(payment_valid(self.repo, kid))
        unknown = commerce_for(self.repo, "pinduoduo")
        self.assertFalse(unknown.context(self.cid)["connected"])
        self.assertFalse(unknown.verified(kid))
