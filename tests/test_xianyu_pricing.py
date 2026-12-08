"""报价门禁、改价回读及真实 PG 的报价份数分配；写接口均使用替身。"""

import asyncio
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from psycopg.types.json import Jsonb
from test_repository import PostgresTestCase
from test_xianyu_payments import detail as payment_detail

from bookfinder_shop.agent.repository import AgentRepository
from bookfinder_shop.agent.shopping import selection_key
from bookfinder_shop.channels.xianyu.payments import PaymentCoordinator, payment_valid
from bookfinder_shop.channels.xianyu.pricing import PricingCoordinator, price_payload
from bookfinder_shop.channels.xianyu.protocol import ChannelError
from bookfinder_shop.channels.xianyu.repository import ChannelRepository

ORDER = "900000000000001"


def detail(status=1, amount="1.00"):
    d = payment_detail(status)
    d["components"][0]["data"]["priceInfo"]["amount"]["value"] = amount
    return {"data": d}


def form():
    return {
        "modifyPriceRenderList": [
            {"key": "modifyFee", "price": "1.00"},
            {"key": "newTransportFee", "price": "0.00"},
        ]
    }


class PriceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.repo = SimpleNamespace(
            query=Mock(return_value={"order_id": ORDER}), receive=Mock(return_value=True)
        )
        self.session = SimpleNamespace(account="100", signed=AsyncMock())
        self.runtime = SimpleNamespace(
            repo=self.repo,
            session=self.session,
            telemetry=SimpleNamespace(emit=Mock()),
            service=SimpleNamespace(shopping=SimpleNamespace(current=Mock()), wake=Mock()),
        )
        self.pricing = PricingCoordinator(
            SimpleNamespace(runtime=self.runtime, repo=self.repo), 100
        )
        self.pricing.claim = Mock(return_value=True)
        self.row = dict(
            account_id="100", order_id=ORDER, buyer_id="200", listing_id="300", quantity=1
        )
        self.quote = dict(
            id=str(uuid4()),
            conversation_id=str(uuid4()),
            checkout_ids=[str(uuid4()), str(uuid4())],
            amount_cents=200,
            state="pending",
            error=None,
        )

    async def test_write_once_with_cents_and_readback_then_notify(self):
        self.session.signed.side_effect = [
            detail(),
            {"data": form()},
            detail(),
            {"data": {}},
            detail(amount="2.00"),
        ]
        await self.pricing.apply(self.row, self.quote)
        calls = self.session.signed.await_args_list
        self.assertEqual(
            calls[3].args,
            (
                "mtop.taobao.idle.trade.user.adjust.price",
                {"orderId": ORDER, "modifyFee": "200", "newTransportFee": "0"},
            ),
        )
        event = self.repo.receive.call_args.args[2]
        self.assertIn("order_price_ready", event)
        self.assertIn('"amount_cents": 200', event)

    async def test_paid_order_is_never_modified(self):
        self.session.signed.return_value = detail(2)
        await self.pricing.apply(self.row, self.quote)
        self.assertEqual(self.session.signed.await_count, 1)
        self.repo.receive.assert_not_called()

    async def test_payment_between_form_and_submit_blocks_write(self):
        self.session.signed.side_effect = [detail(), {"data": form()}, detail(2)]
        await self.pricing.apply(self.row, self.quote)
        self.assertEqual(self.session.signed.await_count, 3)
        self.repo.receive.assert_not_called()

    async def test_timeout_unknown_does_not_write_again(self):
        self.session.signed.side_effect = [
            detail(),
            {"data": form()},
            detail(),
            ChannelError("HTTP_REQUEST_FAILED"),
        ]
        await self.pricing.apply(self.row, self.quote)
        self.repo.receive.assert_not_called()
        self.session.signed.reset_mock(side_effect=True)
        self.session.signed.return_value = detail()
        await self.pricing.apply(self.row, {**self.quote, "state": "unknown"})
        self.assertEqual(self.session.signed.await_count, 1)

    async def test_recovery_reads_matching_paid_price_without_resubmit_or_catalyzing_payment(self):
        self.session.signed.return_value = detail(2, "2.00")
        await self.pricing.apply(self.row, {**self.quote, "state": "applying"})
        self.assertEqual(self.session.signed.await_count, 1)
        self.assertIn('"payment_state": "paid"', self.repo.receive.call_args.args[2])

    async def test_stale_cart_and_wrong_buyer_do_not_write(self):
        self.runtime.service.shopping.current.side_effect = ValueError("changed")
        await self.pricing.apply(self.row, self.quote)
        self.session.signed.assert_not_awaited()
        self.repo.receive.assert_not_called()

    def test_unknown_form_postage_and_stale_amount_rejected(self):
        for data in (
            {},
            {"modifyPriceRenderList": [None, None]},
            {
                "modifyPriceRenderList": [
                    {"key": "evil", "price": 1},
                    {"key": "newTransportFee", "price": 0},
                ]
            },
        ):
            with self.assertRaises(ChannelError):
                price_payload(data, ORDER, 100, 200)
        data = form()
        data["modifyPriceRenderList"][1]["price"] = "1.00"
        with self.assertRaises(ChannelError):
            price_payload(data, ORDER, 200, 200)
        with self.assertRaises(ChannelError):
            price_payload(form(), ORDER, 200, 200)
        data = form()
        data["modifyPriceRenderList"][0]["price"] = "NaN"
        with self.assertRaises(ChannelError):
            price_payload(data, ORDER, 100, 200)


class PriceDatabaseTests(PostgresTestCase):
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
            account="100", signed=AsyncMock(return_value=detail(2, "2.00"))
        )
        self.runtime = SimpleNamespace(
            repo=self.repo,
            session=self.session,
            telemetry=SimpleNamespace(emit=Mock()),
            service=SimpleNamespace(shopping=SimpleNamespace(current=Mock()), wake=Mock()),
        )
        self.payments = PaymentCoordinator(self.runtime, {"300"})
        self.pricing = PricingCoordinator(self.payments, 100)
        self.repo.query(
            "INSERT INTO "
            "agent.xianyu_orders(account_id,order_id,buyer_id,listing_id,quantity,amount_cents,state)"
            " VALUES ('100',%s,'200','300',1,100,'unpaid')",
            (ORDER,),
        )
        self.order = dict(
            account_id="100", order_id=ORDER, buyer_id="200", listing_id="300", quantity=1
        )

    def checkout(self, title="Book", confirmed=True):
        iid, kid = uuid4(), uuid4()
        self.repo.query(
            "INSERT INTO "
            "agent.items(id,conversation_id,expected,operation_id,confirmed) "
            "VALUES (%s,%s,%s,%s,%s)",
            (
                iid,
                self.cid,
                Jsonb({"title": title}),
                str(iid),
                Jsonb({"revision": 1}) if confirmed else None,
            ),
        )
        self.repo.query(
            "INSERT INTO "
            "agent.checkouts(id,conversation_id,item_id,revision,selection_key,file_ids,ready_at)"
            " VALUES (%s,%s,%s,1,%s,'[]',now())",
            (kid, self.cid, iid, selection_key({"selections": []})),
        )
        refs = [
            {"item_id": str(i["id"]), "revision": i["revision"]} for i in self.repo.items(self.cid)
        ]
        self.repo.query(
            "UPDATE agent.conversations SET purchase_intent=%s WHERE id=%s",
            (Jsonb({"items": refs, "message_seq": 1}), self.cid),
        )
        return kid

    def test_two_books_reprice_quantity_one_but_allocate_two_only_bound_books(self):
        first, second = self.checkout("Algebra"), self.checkout("Physics")
        quote = self.pricing.save_quote(self.order)
        self.assertEqual(len(quote["checkout_ids"]), 2)
        self.assertEqual(quote["amount_cents"], 200)
        self.assertEqual(self.pricing.save_quote(self.order)["id"], quote["id"])
        third = self.checkout("Chemistry")
        quote["state"] = "ready"
        self.repo.query("UPDATE agent.xianyu_orders SET price_quote=%s", (Jsonb(quote),))
        asyncio.run(self.payments.refresh(ORDER))
        self.payments.allocate()
        for kid in (first, second):
            self.assertTrue(payment_valid(self.repo, kid))
        self.assertFalse(payment_valid(self.repo, third))
        self.assertEqual(
            self.repo.query("SELECT count(*) AS n FROM agent.xianyu_payment_allocations", one=True)[
                "n"
            ],
            2,
        )
        self.repo.query("UPDATE agent.checkouts SET delivered_at=now() WHERE id=%s", (first,))
        self.session.signed.reset_mock()
        asyncio.run(self.payments.shipping.process())
        self.session.signed.assert_not_awaited()
        self.repo.query("UPDATE agent.checkouts SET delivered_at=now() WHERE id=%s", (second,))
        shipped = detail(3, "2.00")
        shipped["data"]["utArgs"]["orderStatusName"] = "已发货，待买家确认收货"
        self.session.signed.side_effect = [detail(2, "2.00"), {"data": {}}, shipped]
        asyncio.run(self.payments.shipping.process())
        self.assertEqual(
            self.repo.query("SELECT shipping_state FROM agent.xianyu_orders", one=True)[
                "shipping_state"
            ],
            "shipped",
        )
        self.repo.query("UPDATE agent.xianyu_orders SET amount_cents=100")
        self.assertFalse(payment_valid(self.repo, first))

    def test_unready_duplicate_book_and_quantity_not_used_as_quote_count(self):
        self.checkout("Algebra")
        self.checkout("Algebra")
        self.assertIsNone(self.pricing.save_quote(self.order))
        self.repo.query("UPDATE agent.items SET expected=jsonb_build_object('title',id::text)")
        self.repo.query(
            "UPDATE agent.items SET confirmed=NULL WHERE id=(SELECT id FROM agent.items LIMIT 1)"
        )
        self.assertIsNone(self.pricing.save_quote(self.order))

    def test_quote_unknown_never_grants_two_units(self):
        self.checkout("Algebra")
        self.checkout("Physics")
        quote = self.pricing.save_quote(self.order)
        quote["state"] = "unknown"
        self.repo.query("UPDATE agent.xianyu_orders SET price_quote=%s", (Jsonb(quote),))
        asyncio.run(self.payments.refresh(ORDER))
        self.payments.allocate()
        self.assertFalse(self.repo.query("SELECT * FROM agent.xianyu_payment_allocations"))

    def test_paid_total_without_quote_cannot_be_guessed_as_book_count(self):
        self.payments.pricing = self.pricing
        self.assertFalse(asyncio.run(self.payments.refresh(ORDER)))
        row = self.repo.query("SELECT state,last_error FROM agent.xianyu_orders", one=True)
        self.assertEqual(row["state"], "unknown")
        self.assertEqual(row["last_error"], "ORDER_PRICE_NOT_VERIFIED")

    def test_ready_event_follows_atomic_amount_snapshot_and_is_deduplicated(self):
        self.checkout("Algebra")
        self.checkout("Physics")
        quote = self.pricing.save_quote(self.order)
        asyncio.run(self.pricing.mark(self.order, quote, "ready"))
        row = self.repo.query(
            "SELECT state,amount_cents,quantity,price_quote FROM agent.xianyu_orders", one=True
        )
        self.assertEqual((row["state"], row["amount_cents"], row["quantity"]), ("unpaid", 200, 1))
        self.assertEqual(row["price_quote"]["state"], "ready")
        asyncio.run(self.pricing.mark(self.order, quote, "ready"))
        self.runtime.service.wake.assert_called_once()

    def test_only_never_submitted_stale_quote_can_be_replaced(self):
        self.checkout("Algebra")
        self.checkout("Physics")
        quote = self.pricing.save_quote(self.order)
        quote.update(state="unknown", error="PRICE_CART_CHANGED")
        self.repo.query("UPDATE agent.xianyu_orders SET price_quote=%s", (Jsonb(quote),))
        self.assertEqual(self.pricing.save_quote(self.order)["id"], quote["id"])
        quote["state"] = "blocked"
        self.repo.query("UPDATE agent.xianyu_orders SET price_quote=%s", (Jsonb(quote),))
        self.assertNotEqual(self.pricing.save_quote(self.order)["id"], quote["id"])

    def test_concurrent_price_claim_has_only_one_winner(self):
        self.checkout("Algebra")
        self.checkout("Physics")
        quote = self.pricing.save_quote(self.order)

        def claim(_):
            return self.repo.query(
                "UPDATE agent.xianyu_orders SET "
                "price_quote=jsonb_set(price_quote,'{state}','\"applying\"') WHERE "
                "price_quote->>'id'=%s AND price_quote->>'state'='pending' "
                "RETURNING order_id",
                (quote["id"],),
                one=True,
            )

        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(claim, range(4)))
        self.assertEqual(sum(bool(r) for r in results), 1)


class PaymentLoopIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_history_does_not_block_known_order_detail(self):
        from unittest.mock import patch

        repo = SimpleNamespace(query=Mock(return_value=[{"order_id": ORDER}]))
        runtime = SimpleNamespace(
            repo=repo,
            session=SimpleNamespace(account="100"),
            state="ONLINE",
            connection=Mock(),
            sending=False,
            telemetry=SimpleNamespace(emit=Mock()),
        )
        payments = PaymentCoordinator(runtime, {"300"})
        payments.history_chats = Mock(return_value=[{"external_chat_id": "400"}])
        payments.discover = AsyncMock(side_effect=ChannelError("ORDER_HISTORY_UNAVAILABLE"))
        payments.refresh = AsyncMock()
        payments.allocate = Mock()
        payments.notify_ready = AsyncMock()
        with patch(
            "bookfinder_shop.channels.xianyu.payments.asyncio.sleep",
            side_effect=asyncio.CancelledError,
        ):
            with self.assertRaises(asyncio.CancelledError):
                await payments.loop()
        payments.refresh.assert_awaited_once_with(ORDER)
        payments.allocate.assert_called_once()


class PriceReplyTests(unittest.TestCase):
    def test_cannot_claim_price_change_without_verified_quote(self):
        from bookfinder_shop.agent.reply_policy import ReplyPolicyError, validate_customer_text

        for text in ("价格改好了，可以付款了。", "已经改成2元了。", "改价成功了。"):
            with self.assertRaises(ReplyPolicyError):
                validate_customer_text(text)
            validate_customer_text(text, price_verified=True)
        validate_customer_text("您先拍下不要付款，我改好后再告诉您。")
