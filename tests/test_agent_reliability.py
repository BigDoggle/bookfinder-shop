"""客服自主决策与可靠执行回归；平台、模型和飞书均不使用真实账号。"""

import asyncio
import tempfile
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import test_xianyu_admission as admission_fixtures
from psycopg.types.json import Jsonb
from test_repository import PostgresTestCase

from bookfinder_shop.agent.alert_queue import AlertQueue
from bookfinder_shop.agent.repository import AgentRepository
from bookfinder_shop.agent.support import SupportService
from bookfinder_shop.agent.trade import TradeService
from bookfinder_shop.channels.xianyu.protocol import ChannelError, LoginRequired
from bookfinder_shop.channels.xianyu.repository import ChannelRepository


class PersistentAlertTests(TestCase):
    def test_failed_alert_survives_restart_and_reuses_idempotency_uuid(self):
        now, calls = [100.0], []

        def send(text, *, message_uuid):
            calls.append(message_uuid)
            if len(calls) == 1:
                raise TimeoutError()

        with tempfile.TemporaryDirectory() as directory:
            queue = AlertQueue(directory, send, clock=lambda: now[0])
            queue.close()
            self.assertTrue(queue.put(("login",), "登录失效"))
            queue.tick()
            restarted = AlertQueue(directory, send, clock=lambda: now[0])
            restarted.close()
            now[0] += 100
            self.assertTrue(restarted.tick())
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0], calls[1])
            self.assertFalse(restarted.put(("login",), "登录失效"))

    def test_alert_retry_budget_does_not_loop_forever(self):
        now = [100.0]
        send = Mock(side_effect=TimeoutError())
        with tempfile.TemporaryDirectory() as directory:
            queue = AlertQueue(directory, send, clock=lambda: now[0])
            queue.close()
            queue.put(("offline",), "服务离线")
            for _ in range(10):
                queue.tick()
                now[0] += 1000
            self.assertEqual(send.call_count, 8)


class InputReliabilityTests(IsolatedAsyncioTestCase):
    def runtime(self):
        return admission_fixtures.AdmissionTests().runtime()

    async def test_transient_admission_keeps_only_retry_reference_not_agent_input(self):
        runtime = self.runtime()
        runtime.store.defer = Mock()
        runtime.connection.request.side_effect = ChannelError("CONNECTION_CLOSED")
        message = admission_fixtures.AdmissionTests().message()
        await runtime.accept_message(message)
        runtime.store.defer.assert_called_once()
        runtime.repo.receive.assert_not_called()
        runtime.service.wake.assert_not_called()

    async def test_login_expiry_changes_state_and_alerts_instead_of_silent_drop(self):
        runtime = self.runtime()
        runtime.store.defer = Mock()
        runtime.connection.request.side_effect = LoginRequired("LOGIN_EXPIRED")
        await runtime.accept_message(admission_fixtures.AdmissionTests().message())
        self.assertEqual(runtime.state, "NEEDS_LOGIN")
        self.assertTrue(
            any(c.kwargs.get("level") == "ERROR" for c in runtime.telemetry.emit.call_args_list)
        )
        runtime.service.wake.assert_not_called()

    async def test_offline_discovery_excludes_other_products_and_pre_takeover_chats(self):
        from test_xianyu import history_wire, wire

        runtime = self.runtime()
        runtime.store.defer = Mock()
        good = admission_fixtures.conversation()
        single = good["singleChatUserConversation"]
        single["singleChatConversation"]["createAt"] = runtime.accept_since_ms + 1
        value = wire(sender="300", chat="200")
        value["1"]["5"] = runtime.accept_since_ms + 2
        single["lastMessage"] = history_wire(value)
        bad = admission_fixtures.conversation(listing="601")
        runtime.connection.request.return_value = {"body": [bad, good]}
        runtime.checked_scope = AsyncMock(return_value=SimpleNamespace())
        await runtime.discover_new_inputs()
        runtime.store.defer.assert_called_once()
        self.assertEqual(
            runtime.store.defer.call_args.args[1].created_ms, runtime.accept_since_ms + 1
        )
        runtime.repo.receive.assert_not_called()

    async def test_incomplete_history_is_not_silently_treated_as_recovered(self):
        runtime = self.runtime()
        runtime.connection.request.return_value = {
            "body": {"userMessageModels": [], "hasMore": True}
        }
        with self.assertRaises(ChannelError):
            await runtime.pending_history("200", 1)
        runtime.service.wake.assert_not_called()

    async def test_new_input_during_slow_checks_supersedes_before_network_send(self):
        runtime = self.runtime()
        runtime.sending = True
        runtime.can_process = AsyncMock(return_value=True)
        runtime.repo.conversation = Mock(return_value={"channel": "xianyu"})
        row = {
            "id": uuid4(),
            "conversation_id": "internal",
            "delivery": [],
            "images": [],
            "checkout_ids": [],
            "content": "旧回复",
        }
        runtime.store.claim = Mock(side_effect=[row, None])
        finished, loop = asyncio.Event(), asyncio.get_running_loop()

        def before_part(_):
            if runtime.store.before_part.call_count == 1:
                return True
            loop.call_soon_threadsafe(finished.set)
            return False

        runtime.store.before_part = Mock(side_effect=before_part)
        task = asyncio.create_task(runtime.send_loop())
        try:
            await asyncio.wait_for(finished.wait(), 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        runtime.connection.request.assert_not_awaited()

    async def test_failure_before_attempting_send_is_retried_without_marking_unknown(self):
        runtime = self.runtime()
        runtime.sending = True
        runtime.can_process = AsyncMock(side_effect=ChannelError("HTTP_REQUEST_FAILED"))
        runtime.repo.conversation = Mock(return_value={"channel": "xianyu"})
        row = {
            "id": uuid4(),
            "conversation_id": "internal",
            "delivery": [],
            "images": [],
            "checkout_ids": [],
            "content": "待发送",
            "send_attempts": 0,
        }
        runtime.store.claim = Mock(side_effect=[row, None])
        runtime.store.before_part = Mock(return_value=True)
        finished, loop = asyncio.Event(), asyncio.get_running_loop()
        runtime.store.retry_output = Mock(
            side_effect=lambda *a: loop.call_soon_threadsafe(finished.set)
        )
        task = asyncio.create_task(runtime.send_loop())
        try:
            await asyncio.wait_for(finished.wait(), 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        runtime.store.retry_output.assert_called_once()
        runtime.connection.request.assert_not_awaited()


class BusinessReliabilityTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.repo = AgentRepository(self.pool)
        self.repo.initialize()
        self.cid = self.repo.create()["id"]
        self.trade = TradeService(self.repo)

    def book(self):
        return self.repo.save_search(self.cid, str(uuid4()), {"title": "Calculus"}, [])

    def message(self, text):
        return self.repo.receive(self.cid, str(uuid4()), text)["seq"]

    def checkout(self, item):
        kid, fid = uuid4(), uuid4()
        self.repo.query(
            "INSERT INTO agent.checkouts(id,conversation_id,item_id,revision,selection_key,"
            "file_ids,paid_at,payment_kind) VALUES (%s,%s,%s,1,%s,%s,now(),'simulated')",
            (kid, self.cid, item["id"], "a" * 64, Jsonb([str(fid)])),
        )
        return kid

    def test_stop_is_atomic_removes_only_selected_unpaid_items_and_discards_old_results(self):
        first, other = self.book(), self.book()
        seq = self.message("两本都要")
        refs = [{"item_id": str(i["id"]), "revision": 1} for i in (first, other)]
        self.trade.choose(self.cid, refs, seq)
        self.repo.queue_finder(self.cid, first["id"], 1)
        self.repo.claim_finder(first["id"], 1, ["pending"], "running")
        seq = self.message("第一本不要了")
        self.trade.stop(self.cid, refs[:1], seq)
        self.assertTrue(self.repo.item(self.cid, first["id"])["cancelled"])
        self.assertFalse(self.repo.item(self.cid, other["id"])["cancelled"])
        self.assertEqual(self.repo.conversation(self.cid)["purchase_intent"]["items"], refs[1:])
        self.assertIsNone(self.repo.complete_finder(first["id"], 1, "reported", False))
        self.trade.stop(self.cid, refs[:1], seq)  # 重放幂等

    def test_paid_stop_rejected_without_partially_cancelling_other_book(self):
        first, paid = self.book(), self.book()
        self.checkout(paid)
        seq = self.message("都不要了")
        with self.assertRaises(ValueError):
            self.trade.stop(
                self.cid, [{"item_id": str(i["id"]), "revision": 1} for i in (first, paid)], seq
            )
        self.assertFalse(self.repo.item(self.cid, first["id"])["cancelled"])

    def test_link_repair_is_idempotent_and_does_not_return_link_or_send(self):
        kid = self.checkout(self.book())
        delivery = Mock()
        delivery.create_share.return_value = {"share_url": "https://private.invalid/share"}
        support = SupportService(self.repo, Mock(), delivery)
        seq = self.message("打不开链接")
        result = support.repair(self.cid, kid, seq)
        self.assertTrue(result["repaired"])
        self.assertNotIn("share", str(result))
        support.repair(self.cid, kid, seq)
        delivery.create_share.assert_called_once()
        self.assertTrue(delivery.create_share.call_args.kwargs["force"])
        support.resolve(self.cid, kid, self.message("现在可以了"))
        row = self.repo.query(
            "SELECT support_case FROM agent.checkouts WHERE id=%s", (kid,), one=True
        )
        self.assertEqual(row["support_case"]["state"], "resolved")

    def test_uncertain_repair_does_not_repeat_with_a_new_message(self):
        kid = self.checkout(self.book())
        delivery = Mock()
        delivery.create_share.side_effect = TimeoutError()
        support = SupportService(self.repo, Mock(), delivery)
        with self.assertRaises(TimeoutError):
            support.repair(self.cid, kid, self.message("修复链接"))
        with self.assertRaises(ValueError):
            support.repair(self.cid, kid, self.message("再试一下"))
        delivery.create_share.assert_called_once()

    def test_deferred_reference_survives_restart_and_has_finite_retry_budget(self):
        account = str(uuid4())
        message = admission_fixtures.AdmissionTests().message()
        store = ChannelRepository(self.repo)
        store.defer(account, message, "CONNECTION_CLOSED")
        rows = ChannelRepository(self.repo).pending_inputs(account)
        self.assertEqual(len(rows), 1)
        self.assertNotIn("content", rows[0])
        for _ in range(5):
            store.finish_input(account, message.chat, "HTTP_REQUEST_FAILED")
        self.assertEqual(store.pending_inputs(account), [])
        row = self.repo.query(
            "SELECT attempts FROM agent.xianyu_pending_inputs WHERE account_id=%s",
            (account,),
            one=True,
        )
        self.assertEqual(row["attempts"], 5)
