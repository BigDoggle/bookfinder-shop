"""业务准入回归：仅使用连接替身及独立测试库，不连接闲鱼。"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from test_repository import PostgresTestCase

from bookfinder_shop.agent.repository import AgentRepository
from bookfinder_shop.channels.xianyu.admission import Admission, Scope, conversation_scope
from bookfinder_shop.channels.xianyu.protocol import ChannelError, Incoming, now_ms
from bookfinder_shop.channels.xianyu.repository import ChannelRepository
from bookfinder_shop.channels.xianyu.runtime import XianyuRuntime


def conversation(listing="600", seller="100", peer="300", chat="200", account="100"):
    # 字段结构来自官网网页转换器及本机已加密保存的会话样本；身份使用虚构值。
    return {
        "type": 1,
        "singleChatUserConversation": {
            "singleChatConversation": {
                "cid": f"{chat}@goofish",
                "pairFirst": f"{account}@goofish",
                "pairSecond": f"{peer}@goofish",
                "extension": {"itemId": listing, "itemSellerId": seller},
            }
        },
    }


class ScopeTests(TestCase):
    def test_only_allowlisted_own_product_and_matching_participants(self):
        self.assertEqual(
            conversation_scope(conversation(), "100", "200", {"600"}),
            Scope("100", "200", "300", "600"),
        )
        for row in (
            conversation(listing="601"),
            conversation(seller="300"),
            conversation(peer="100"),
            conversation(chat="201"),
            {},
            {**conversation(), "type": 2},
        ):
            with self.subTest(row=row), self.assertRaises(ChannelError):
                conversation_scope(row, "100", "200", {"600"})

    def test_missing_metadata_and_title_or_url_cannot_grant_admission(self):
        row = conversation()
        row["singleChatUserConversation"]["singleChatConversation"]["extension"] = {
            "itemTitle": "找书商品",
            "reminderContent": "https://www.goofish.com/item?id=600",
        }
        with self.assertRaises(ChannelError):
            conversation_scope(row, "100", "200", {"600"})


class AdmissionTests(IsolatedAsyncioTestCase):
    def runtime(self):
        repo = SimpleNamespace(query=Mock(return_value=None), receive=Mock(return_value={"seq": 1}))
        session = SimpleNamespace(
            account="100",
            download_image=AsyncMock(),
            signed=AsyncMock(
                return_value={
                    "data": {"itemDO": {"itemId": "600"}, "sellerDO": {"sellerId": "100"}}
                }
            ),
        )
        with patch.dict(
            "os.environ", {"BOOKFINDER_XIANYU_ITEM_IDS": "600", "BOOKFINDER_XIANYU_PAYMENTS": "0"}
        ):
            runtime = XianyuRuntime(repo, Mock(), Mock(), Mock(), None, session=session)
        runtime.connection = SimpleNamespace(
            request=AsyncMock(return_value={"body": [conversation()]})
        )
        runtime.accept_since_ms = now_ms() - 10000
        runtime.state = "ONLINE"
        runtime.store = SimpleNamespace(
            defer=Mock(),
            admit=Mock(return_value="internal-id"),
            suspend=Mock(),
            scope_matches=Mock(return_value=True),
        )
        return runtime

    def message(self):
        return Incoming(
            "200", "300", "message-1", "这本书有吗", created_ms=now_ms(), sender_type="0"
        )

    async def test_valid_live_input_only_wakes_after_both_platform_checks(self):
        runtime = self.runtime()
        await runtime.accept_message(self.message())
        runtime.session.signed.assert_awaited_once_with(
            "mtop.taobao.idle.pc.detail", {"itemId": "600"}
        )
        runtime.repo.receive.assert_called_once()
        runtime.service.wake.assert_called_once_with("internal-id")

    async def test_other_products_buying_chats_official_and_unknown_are_dropped_before_media(self):
        for row in (
            conversation(listing="601"),
            conversation(seller="300"),
            {},
            {**conversation(), "type": 2},
        ):
            runtime = self.runtime()
            runtime.connection.request.return_value = {"body": [row]}
            await runtime.accept_message(
                replace(self.message(), images=("https://img.alicdn.com/x",))
            )
            runtime.repo.receive.assert_not_called()
            runtime.service.wake.assert_not_called()

            runtime.session.download_image.assert_not_awaited()
        for message in (
            replace(self.message(), sender_type="1"),
            replace(self.message(), sender_type=""),
            replace(self.message(), created_ms=0),
            replace(self.message(), created_ms=1),
            replace(self.message(), peer="301"),
            replace(self.message(), listing_id="601"),
        ):
            runtime = self.runtime()
            await runtime.accept_message(message)
            runtime.repo.receive.assert_not_called()
            runtime.service.wake.assert_not_called()

    async def test_excluded_notifications_do_not_create_order_or_history_work(self):
        runtime = self.runtime()
        runtime.payments = SimpleNamespace(discovery_pending=set(), observe=Mock())
        runtime.connection.request.return_value = {"body": [conversation(seller="300")]}
        await runtime.receive(
            {
                "body": {
                    "syncPushPackage": {
                        "data": [
                            {
                                "data": {
                                    "1": [{"1": "200@goofish"}],
                                    "orderId": "1234567890123456",
                                }
                            }
                        ]
                    }
                }
            }
        )
        self.assertEqual(runtime.payments.discovery_pending, set())
        runtime.payments.observe.assert_not_called()
        runtime.repo.receive.assert_not_called()
        runtime.service.wake.assert_not_called()

    async def test_empty_allowlist_bad_response_or_network_failure_never_falls_back_to_agent(self):
        runtime = self.runtime()
        runtime.admission = Admission(runtime, [])
        await runtime.accept_message(self.message())
        runtime.connection.request.assert_not_awaited()
        runtime.service.wake.assert_not_called()
        for body in ({}, [], [conversation(), conversation()]):
            runtime = self.runtime()
            runtime.connection.request.return_value = {"body": body}
            await runtime.accept_message(self.message())
            runtime.service.wake.assert_not_called()
        runtime = self.runtime()
        runtime.connection.request.side_effect = ChannelError("CONNECTION_CLOSED")
        await runtime.accept_message(self.message())
        runtime.service.wake.assert_not_called()

    async def test_product_detail_must_verify_ownership_and_account_cannot_change_mid_request(self):
        for data in (
            {},
            {"itemDO": {"itemId": "601"}, "sellerDO": {"sellerId": "100"}},
            {"itemDO": {"itemId": "600"}, "sellerDO": {"sellerId": "300"}},
        ):
            runtime = self.runtime()
            runtime.session.signed.return_value = {"data": data}
            await runtime.accept_message(self.message())
            runtime.service.wake.assert_not_called()
        runtime = self.runtime()

        async def switch_account(*args):
            runtime.session.account = "999"
            return {"data": {"itemDO": {"itemId": "600"}, "sellerDO": {"sellerId": "100"}}}

        runtime.session.signed.side_effect = switch_account
        await runtime.accept_message(self.message())
        runtime.service.wake.assert_not_called()

    async def test_history_is_read_only_by_default_and_cannot_adopt_unapproved_chat(self):
        runtime = self.runtime()
        runtime.accept_message = AsyncMock()
        await runtime.receive_history([{}], "200")
        runtime.connection.request.assert_not_awaited()
        runtime.store.scope_matches.return_value = False
        await runtime.receive_history([{}], "200", process=True)
        runtime.accept_message.assert_not_awaited()

    async def test_existing_outbox_is_blocked_before_any_send_and_before_image_upload(self):
        from uuid import uuid4

        runtime = self.runtime()
        runtime.sending = True
        runtime.repo.conversation = Mock(
            return_value={
                "channel": "xianyu",
                "account_id": "100",
                "external_chat_id": "200",
                "external_peer_id": "300",
                "channel_scope": {},
                "paused": False,
            }
        )
        row = {
            "id": uuid4(),
            "conversation_id": "internal-id",
            "delivery": [],
            "images": [],
            "checkout_ids": [],
            "content": "不应该发出",
        }
        recorded = asyncio.Event()
        loop = asyncio.get_running_loop()
        runtime.store.claim = Mock(side_effect=[row, None])
        runtime.store.before_part = Mock(return_value=True)

        def record(*args):
            loop.call_soon_threadsafe(recorded.set)

        runtime.store.record = Mock(side_effect=record)
        task = asyncio.create_task(runtime.send_loop())
        try:
            await asyncio.wait_for(recorded.wait(), 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        runtime.connection.request.assert_not_awaited()
        self.assertEqual(runtime.store.record.call_args.args[-1], "failed")

    async def test_product_changed_after_approval_stops_background_and_output(self):
        runtime = self.runtime()
        state = {
            "channel": "xianyu",
            "account_id": "100",
            "external_chat_id": "200",
            "external_peer_id": "300",
            "paused": False,
            "channel_scope": {"listing_id": "600"},
        }
        self.assertTrue(await runtime.can_process(state))
        runtime.connection.request.return_value = {"body": [conversation(listing="601")]}
        self.assertFalse(await runtime.can_process(state))
        runtime.store.suspend.assert_called()

    async def test_scope_change_during_image_upload_blocks_actual_send(self):
        from uuid import uuid4

        runtime = self.runtime()
        runtime.sending = True
        runtime.can_process = AsyncMock(side_effect=[True, False])
        runtime.repo.conversation = Mock(return_value={"channel": "xianyu"})
        runtime.media.get.return_value = ({"width": 100, "height": 120}, "fake-path")
        runtime.session.upload = AsyncMock(return_value="https://img.alicdn.com/cover.jpg")
        row = {
            "id": uuid4(),
            "conversation_id": "internal-id",
            "checkout_ids": [],
            "images": [],
            "delivery": [{"kind": "image", "state": "pending", "media_id": "img"}],
        }
        runtime.store.claim = Mock(side_effect=[row, None])
        runtime.store.before_part = Mock(return_value=True)
        recorded, loop = asyncio.Event(), asyncio.get_running_loop()
        runtime.store.record = Mock(
            side_effect=lambda *args: loop.call_soon_threadsafe(recorded.set)
        )
        task = asyncio.create_task(runtime.send_loop())
        try:
            await asyncio.wait_for(recorded.wait(), 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        runtime.session.upload.assert_awaited_once()
        runtime.connection.request.assert_not_awaited()
        self.assertEqual(runtime.store.record.call_args.args[-1], "failed")

    async def test_reconnecting_does_not_permanently_pause_valid_chat(self):
        runtime = self.runtime()
        state = {
            "channel": "xianyu",
            "account_id": "100",
            "external_chat_id": "200",
            "external_peer_id": "300",
            "paused": False,
            "channel_scope": {"listing_id": "600"},
        }
        runtime.state = "CONNECTING"
        self.assertFalse(await runtime.can_process(state))
        runtime.store.suspend.assert_not_called()
        runtime.state = "ONLINE"
        runtime.connection.request.side_effect = ChannelError("CONNECTION_CLOSED")
        self.assertFalse(await runtime.can_process(state))
        runtime.store.suspend.assert_not_called()
        runtime.connection.request.side_effect = None
        self.assertTrue(await runtime.can_process(state))

    async def test_retired_listing_only_allows_existing_paid_business(self):
        runtime = self.runtime()
        runtime.admission = Admission(runtime, {"601"}, {"600"})
        await runtime.accept_message(self.message())
        runtime.service.wake.assert_not_called()
        runtime = self.runtime()
        runtime.admission = Admission(runtime, {"601"}, {"600"})
        runtime.repo.query.side_effect = [{"exists": 1}, None]
        await runtime.accept_message(self.message())
        runtime.service.wake.assert_called_once()

    async def test_agent_and_finder_cannot_execute_without_channel_admission(self):
        from bookfinder_shop.agent.service import AgentService

        service = object.__new__(AgentService)
        service.repo = SimpleNamespace(conversation=Mock(return_value={"channel": "xianyu"}))
        service.channel_guard = None
        service.web_sharing = None
        service.finder_limit = asyncio.Semaphore(1)
        self.assertFalse(await service.channel_allowed("internal-id"))
        service.repo.claim_finder = Mock()
        await service.run_finder({"conversation_id": "internal-id"})
        service.repo.claim_finder.assert_not_called()


class AdmissionRepositoryTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.repo = AgentRepository(self.pool)
        self.repo.initialize()
        self.store = ChannelRepository(self.repo)
        from uuid import uuid4

        self.account = str(int(uuid4()) % 10**15)
        self.scope = Scope(self.account, "200", "300", "600")

    def test_legacy_conversation_is_quarantined_without_erasing_history(self):
        cid = self.store.route(self.account, "200", "300")
        seq = self.repo.receive(cid, "legacy", "保留历史")["seq"]
        self.repo.finish(cid, seq, "不能恢复自动发出", [])
        self.assertEqual(self.store.prepare_admission(self.account, {"600"}, 1000), 1000)
        self.assertTrue(self.repo.conversation(cid)["paused"])
        self.assertEqual(self.repo.history(cid)[0]["content"], "保留历史")
        self.assertEqual(
            self.repo.query(
                "SELECT state FROM agent.outbox WHERE conversation_id=%s", (cid,), one=True
            )["state"],
            "superseded",
        )
        with self.assertRaises(ChannelError):
            self.store.admit(self.scope, 2000, 1000)

    def test_takeover_is_persistent_and_listing_switch_does_not_reuse_old_agent(self):
        self.assertEqual(self.store.prepare_admission(self.account, {"600"}, 1000), 1000)
        self.assertEqual(self.store.prepare_admission(self.account, {"600"}, 3000), 1000)
        cid = self.store.admit(self.scope, 2000, 1000)
        self.assertTrue(self.store.scope_matches(self.scope))
        self.assertIsNone(self.store.admit(replace(self.scope, listing="601"), 3000, 1000))
        self.assertTrue(self.repo.conversation(cid)["paused"])
        self.assertFalse(self.store.scope_matches(self.scope))

    def test_concurrent_admission_has_one_conversation_and_removed_listing_is_paused(self):
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=4) as executor:
            ids = list(executor.map(lambda _: self.store.admit(self.scope, 2000, 1000), range(8)))
        self.assertEqual(len(set(ids)), 1)
        self.store.prepare_admission(self.account, {"601"}, 3000)
        self.assertTrue(self.repo.conversation(ids[0])["paused"])

    def test_completed_and_aftersale_customers_keep_chat_without_public_listing(self):
        self.store.admit(self.scope, 2000, 1000)
        self.repo.query(
            "INSERT INTO agent.xianyu_orders(account_id,order_id,buyer_id,listing_id,state,"
            "trade_phase,paid_seen_at) VALUES (%s,'test-order','300','600','unavailable',"
            "'completed',now())",
            (self.account,),
        )
        runtime = SimpleNamespace(
            repo=self.repo,
            session=SimpleNamespace(
                account=self.account,
                signed=AsyncMock(side_effect=ChannelError("LISTING_NOT_PUBLIC")),
            ),
            connection=SimpleNamespace(
                request=AsyncMock(
                    return_value={"body": [conversation(account=self.account, seller=self.account)]}
                )
            ),
        )
        admission = Admission(runtime, {"601"}, {"600"})
        self.assertEqual(asyncio.run(admission.resolve("200", "300")), self.scope)
        self.repo.query(
            "UPDATE agent.xianyu_orders SET trade_phase='refund_review' WHERE account_id=%s",
            (self.account,),
        )
        self.assertEqual(asyncio.run(admission.resolve("200", "300")), self.scope)
        runtime.session.signed.assert_not_awaited()
        self.repo.query(
            "UPDATE agent.xianyu_orders SET paid_seen_at=NULL WHERE account_id=%s", (self.account,)
        )
        with self.assertRaises(ChannelError):
            asyncio.run(admission.resolve("200", "300"))
