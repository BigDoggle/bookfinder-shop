"""协议、真实 PG 入出站和连接替身测试；不向闲鱼账号发送消息。"""

import asyncio
import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import httpx
import msgpack
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from test_agent import model
from test_repository import PostgresTestCase

from bookfinder_shop.agent.harness import build_harness
from bookfinder_shop.agent.repository import AgentRepository
from bookfinder_shop.agent.service import AgentService
from bookfinder_shop.agent.settings import Settings
from bookfinder_shop.agent.telemetry import Telemetry
from bookfinder_shop.agent.web import create_app
from bookfinder_shop.channels.xianyu.connection import Connection
from bookfinder_shop.channels.xianyu.protocol import (
    ChannelError,
    LoginRequired,
    check_api,
    decode,
    frame,
    history_message,
    incoming,
    message_body,
    notification_chats,
    registration,
    sync_frame,
)
from bookfinder_shop.channels.xianyu.repository import ChannelRepository
from bookfinder_shop.channels.xianyu.runtime import XianyuRuntime
from bookfinder_shop.channels.xianyu.session import Session
from experiments.xianyu_channel_probe.import_authorized_session import import_session


def wire(ident="m1", sender="buyer", chat="chat-a", *, image=False):
    content = {"contentType": 1, "text": {"text": "帮我找这本书"}}
    if image:
        content = {
            "contentType": 2,
            "image": {
                "pics": [
                    {
                        "url": "https://img.alicdn.com/cover.jpg",
                        "width": 100,
                        "height": 120,
                    }
                ]
            },
        }
    return {
        "1": {
            "2": chat + "@goofish",
            "3": ident,
            "5": 1793180000000,
            "6": {"3": json.dumps(content)},
            "10": {
                "senderUserId": sender,
                "senderUserType": "0",
                "reminderContent": "[图片]" if image else "找书",
            },
        }
    }


def history_wire(value):
    data = value["1"]
    return {
        "message": {
            "cid": data["2"],
            "messageId": data["3"],
            "createAt": data["5"],
            "extension": data["10"],
            "content": {
                "contentType": 101,
                "custom": {
                    "type": 2 if json.loads(data["6"]["3"])["contentType"] == 2 else 1,
                    "data": base64.b64encode(data["6"]["3"].encode()).decode(),
                },
            },
        }
    }


class ProtocolTests(unittest.TestCase):
    def test_history_preserves_identity_and_notifications_are_not_customer_text(self):
        value = wire("stable")
        self.assertEqual(
            history_message(history_wire(value), "seller", "chat-a"), incoming(value, "seller")
        )
        self.assertIsNone(history_message(history_wire(wire(sender="seller")), "seller", "chat-a"))
        with self.assertRaises(ChannelError):
            history_message(history_wire(value), "seller", "other")
        notice = {"1": [{"1": "400@goofish"}]}
        self.assertEqual(notification_chats(notice), {"400"})
        self.assertIsNone(incoming(notice, "seller"))

    def test_request_ids_are_compatible_and_unique_in_a_burst(self):
        with patch("bookfinder_shop.channels.xianyu.protocol.now_ms", return_value=1793180000000):
            ids = [frame("/reg")["headers"]["mid"] for _ in range(2500)]
        self.assertEqual(len(set(ids)), len(ids))
        for mid in ids:
            self.assertRegex(mid, r"^\d{16} 0$")

    def test_real_numeric_envelope_filters_system_and_decodes_payload(self):
        for image in (False, True):
            value = wire(image=image)
            value["1"]["7"] = 2
            value["1"]["6"]["3"] = {"4": 2 if image else 1, "5": value["1"]["6"]["3"]}
            event = incoming(decode(base64.b64encode(msgpack.packb(value)).decode()), "seller")
            self.assertEqual(bool(event.images), image)
            value["1"]["7"] = 1
            self.assertEqual(bool(incoming(value, "seller").images), image)
            value["1"]["7"] = 2
            value["1"]["6"]["3"]["4"] = 14
            self.assertIsNone(incoming(value, "seller"))
        value = wire()
        value["1"]["6"]["3"] = {"4": 1, "5": "broken"}
        with self.assertRaises(ChannelError):
            incoming(value, "seller")

    def test_json_base64_and_messagepack_have_same_result(self):
        value = wire()
        for raw in (
            value,
            json.dumps(value),
            base64.b64encode(json.dumps(value).encode()).decode(),
            base64.b64encode(msgpack.packb(value, use_bin_type=True)).decode(),
        ):
            event = incoming(decode(raw), "seller")
            self.assertEqual(event.text, "帮我找这本书")
            self.assertEqual(event.external_id, "m1")
            self.assertEqual(event.chat, "chat-a")
        self.assertIsNone(incoming(wire(sender="seller"), "seller"))

    def test_image_is_real_url_not_reminder_text(self):
        event = incoming(wire(image=True), "seller")
        self.assertEqual(event.text, "")
        self.assertEqual(event.images, ("https://img.alicdn.com/cover.jpg",))
        value = wire()
        value["1"].pop("3")
        with self.assertRaises(ChannelError):
            incoming(value, "seller")

    def test_payload_routing_and_stable_identity(self):
        value = message_body("seller", "c1", "buyer", {"type": "text", "text": "是这本吗"}, "id1")
        self.assertEqual(value[0]["uuid"], "id1")
        self.assertEqual(value[1]["actualReceivers"], ["buyer@goofish", "seller@goofish"])
        payload = json.loads(base64.b64decode(value[0]["content"]["custom"]["data"]))
        self.assertEqual(payload["text"]["text"], "是这本吗")

    def test_auth_errors_are_distinct_and_do_not_expose_payload(self):
        for ret, code in [
            ("FAIL_SYS_USER_VALIDATE RGV587 secret", "ACCOUNT_VERIFICATION_REQUIRED"),
            ("FAIL_SYS_SESSION_EXPIRED secret", "LOGIN_EXPIRED"),
        ]:
            with self.assertRaises(LoginRequired) as caught:
                check_api({"ret": [ret], "data": {"url": "https://private.invalid/token"}})
            self.assertEqual(str(caught.exception), code)
            self.assertNotIn("secret", str(caught.exception))


class ConversationRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_recovery_only_queues_persisted_admitted_chats(self):
        runtime = object.__new__(XianyuRuntime)
        runtime.session = SimpleNamespace(account="100")
        runtime.payments = SimpleNamespace(discovery_pending=set())
        runtime.telemetry = SimpleNamespace(emit=Mock())
        runtime.repo = SimpleNamespace(
            query=Mock(
                return_value=[
                    {"external_chat_id": "200", "external_peer_id": "300"},
                    {"external_chat_id": "400", "external_peer_id": "500"},
                ]
            )
        )
        from bookfinder_shop.channels.xianyu.admission import Scope

        runtime.checked_scope = AsyncMock(side_effect=[Scope("100", "200", "300", "600"), None])
        runtime.store = SimpleNamespace(scope_matches=Mock(return_value=True))
        connection = SimpleNamespace(request=AsyncMock())
        await runtime.recover_conversations(connection)
        self.assertEqual(runtime.payments.discovery_pending, {"200"})
        connection.request.assert_not_awaited()
        sql = runtime.repo.query.call_args.args[0]
        self.assertIn("channel_scope<>", sql)
        self.assertIn("NOT paused", sql)


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_authorized_import_checks_scope_and_preserves_encrypted_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            original = Session(directory)
            original.client.cookies.set("unb", "seller", domain=".goofish.com")
            original.verification_url = "https://h5api.m.goofish.com/verify?proof=private"
            original.save()
            await original.close()
            before = (Path(directory) / "session.enc").read_bytes()
            for cookie in (
                {"name": "unb", "value": "seller", "domain": ".unrelated.invalid", "path": "/"},
                {"name": "unb", "value": "another-seller", "domain": ".goofish.com", "path": "/"},
            ):
                with self.assertRaises(ChannelError):
                    await import_session(
                        directory, {"cookies": [cookie], "user_agent": "Browser/1"}
                    )
                self.assertEqual((Path(directory) / "session.enc").read_bytes(), before)
            result = await import_session(
                directory,
                {
                    "cookies": [
                        {"name": "unb", "value": "seller", "domain": ".goofish.com", "path": "/"},
                        {
                            "name": "x5sec",
                            "value": "private-cookie-proof",
                            "domain": ".goofish.com",
                            "path": "/",
                        },
                    ],
                    "user_agent": "Browser/1",
                },
            )
            self.assertTrue(result["same_seller_verified"])
            restored = Session(directory)
            self.assertEqual(restored.cookie("x5sec"), "private-cookie-proof")
            self.assertEqual(restored.user_agent, "Browser/1")
            self.assertIsNotNone(restored.verification_url)
            self.assertEqual(
                (Path(directory) / "session.before-browser-import.enc").read_bytes(), before
            )
            self.assertNotIn(
                b"private-cookie-proof", (Path(directory) / "session.enc").read_bytes()
            )
            await restored.close()

    async def test_both_scanned_spellings_wait_for_phone_confirmation(self):
        statuses = iter(("NEW", "SCANED", "SCANNED", "CONFIRMED"))

        def respond(request):
            status = next(statuses)
            return httpx.Response(
                200,
                headers={"set-cookie": "unb=seller; Domain=.goofish.com; Path=/"}
                if status == "CONFIRMED"
                else {},
                json={"content": {"data": {"qrCodeStatus": status}}},
            )

        with tempfile.TemporaryDirectory() as directory:
            session = Session(directory, transport=httpx.MockTransport(respond))
            for _ in range(3):
                self.assertFalse(await session.poll_login({}))
            self.assertTrue(await session.poll_login({}))
            await session.close()

    async def test_navigation_success_does_not_clear_pending_im_verification(self):
        def respond(request):
            data = (
                {}
                if request.url.params["api"] == "mtop.idle.web.user.page.nav"
                else {"accessToken": "im"}
            )
            return httpx.Response(200, json={"ret": ["SUCCESS"], "data": data})

        with tempfile.TemporaryDirectory() as directory:
            session = Session(directory, transport=httpx.MockTransport(respond))
            session.client.cookies.set("unb", "seller", domain=".goofish.com")
            session.client.cookies.set("_m_h5_tk", "request_123", domain=".goofish.com")
            session.verification_url = "https://h5api.m.goofish.com/verify?proof=private"
            await session.signed("mtop.idle.web.user.page.nav", {})
            self.assertIsNotNone(session.verification_url)
            self.assertEqual(await session.token(), "im")
            self.assertIsNone(session.verification_url)
            await session.close()

    async def test_verification_link_is_encrypted_and_restricted_to_official_host(self):
        url = "https://h5api.m.goofish.com/verify?private=opaque-proof"

        def respond(request):
            return httpx.Response(
                200, json={"ret": ["FAIL_SYS_USER_VALIDATE"], "data": {"url": url}}
            )

        with tempfile.TemporaryDirectory() as directory:
            session = Session(directory, transport=httpx.MockTransport(respond))
            session.client.cookies.set("unb", "seller", domain=".goofish.com")
            session.client.cookies.set("_m_h5_tk", "request_123", domain=".goofish.com")
            with self.assertRaises(LoginRequired):
                await session.token()
            self.assertEqual(session.verification_url, url)
            self.assertNotIn(b"opaque-proof", (Path(directory) / "session.enc").read_bytes())
            await session.close()
            restored = Session(directory)
            self.assertEqual(restored.verification_url, url)
            for bad in (
                "https://goofish.com.evil.invalid/a",
                "javascript:alert(1)",
                "https://user:password@goofish.com/a",
                "http://goofish.com/a",
            ):
                self.assertIsNone(restored.official_verification_url(bad))
            await restored.close()

    async def test_encrypted_restart_and_bounded_cookie_refresh(self):
        calls = []

        def respond(request):
            calls.append(request)
            if len(calls) == 1:
                return httpx.Response(
                    200,
                    headers={"set-cookie": "_m_h5_tk=newtoken_123; Domain=.goofish.com; Path=/"},
                    json={"ret": ["FAIL_SYS_TOKEN_EXOIRED"]},
                )
            return httpx.Response(
                200, json={"ret": ["SUCCESS"], "data": {"accessToken": "private-im"}}
            )

        with tempfile.TemporaryDirectory() as directory:
            session = Session(directory, transport=httpx.MockTransport(respond))
            session.client.cookies.set("unb", "seller", domain=".goofish.com")
            session.client.cookies.set("_m_h5_tk", "oldtoken_123", domain=".goofish.com")
            session.client.cookies.set("sgcookie", "private-session", domain=".goofish.com")
            self.assertEqual(await session.token(), "private-im")
            self.assertEqual(len(calls), 2)
            self.assertNotEqual(calls[0].url.params["sign"], calls[1].url.params["sign"])
            self.assertNotIn(b"private-session", (Path(directory) / "session.enc").read_bytes())
            device = session.device
            await session.close()
            restored = Session(directory)
            self.assertEqual(restored.account, "seller")
            self.assertEqual(restored.device, device)
            self.assertEqual(restored.cookie("sgcookie"), "private-session")
            await restored.close()

    async def test_repeated_expired_token_stops_after_two_requests(self):
        counter = []

        def respond(request):
            counter.append(1)
            return httpx.Response(200, json={"ret": ["FAIL_SYS_TOKEN_EXOIRED"]})

        with tempfile.TemporaryDirectory() as directory:
            session = Session(directory, transport=httpx.MockTransport(respond))
            session.client.cookies.set("unb", "seller", domain=".goofish.com")
            session.client.cookies.set("_m_h5_tk", "oldtoken_123", domain=".goofish.com")
            with self.assertRaises(ChannelError):
                await session.token()
            self.assertEqual(len(counter), 2)
            await session.close()

    async def test_post_scan_session_bootstraps_request_token_before_im(self):
        calls = []

        def respond(request):
            calls.append(request)
            api = request.url.params["api"]
            if len(calls) == 1:
                self.assertEqual(api, "mtop.idle.web.user.page.nav")
                return httpx.Response(
                    200,
                    headers={"set-cookie": "_m_h5_tk=initial_123; Domain=.goofish.com; Path=/"},
                    json={"ret": ["FAIL_SYS_TOKEN_EMPTY"]},
                )
            if api == "mtop.taobao.idlemessage.pc.login.token":
                self.assertIn("_m_h5_tk=initial_123", request.headers["cookie"])
                return httpx.Response(200, json={"ret": ["SUCCESS"], "data": {"accessToken": "im"}})
            return httpx.Response(200, json={"ret": ["SUCCESS"], "data": {}})

        with tempfile.TemporaryDirectory() as directory:
            session = Session(directory, transport=httpx.MockTransport(respond))
            session.client.cookies.set("unb", "seller", domain=".goofish.com")
            self.assertEqual(await session.token(), "im")
            self.assertEqual(len(calls), 3)
            self.assertTrue(session.device.endswith("-seller"))
            await session.close()

    async def test_qr_flow_and_disallowed_media_have_no_browser_dependency(self):
        def respond(request):
            if "generate.do" in request.url.path:
                return httpx.Response(
                    200,
                    json={
                        "content": {
                            "data": {
                                "codeContent": "https://passport.goofish.com/test-qr",
                                "t": 1,
                                "ck": "private",
                            }
                        }
                    },
                )
            if "query.do" in request.url.path:
                return httpx.Response(
                    200,
                    headers={"set-cookie": "unb=seller; Domain=.goofish.com; Path=/"},
                    json={"content": {"data": {"qrCodeStatus": "CONFIRMED"}}},
                )
            return httpx.Response(200, text="login page")

        with tempfile.TemporaryDirectory() as directory:
            session = Session(directory, transport=httpx.MockTransport(respond))
            png, params = await session.begin_login()
            self.assertTrue(png.startswith(b"\x89PNG"))
            self.assertTrue(await session.poll_login(params))
            for url in (
                "http://127.0.0.1/a",
                "https://alicdn.com.evil.invalid/a",
                "https://user:password@img.alicdn.com/a",
                "file:///a",
            ):
                with self.assertRaises(ChannelError):
                    await session.download_image(url)
            await session.close()


class FakeSocket:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.sent = asyncio.Queue()

    def __aiter__(self):
        return self

    async def __anext__(self):
        value = await self.queue.get()
        if value is None:
            raise StopAsyncIteration
        return json.dumps(value)

    async def send(self, value):
        await self.sent.put(json.loads(value))


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_activation_requires_registration_receipt_before_sync(self):
        socket = FakeSocket()
        connection = Connection(socket, AsyncMock(), Mock())
        await connection.start()
        try:
            task = asyncio.create_task(
                connection.activate(
                    registration("test-token", "test-device", "test-agent"), sync_frame(0)
                )
            )
            reg = await asyncio.wait_for(socket.sent.get(), 1)
            self.assertEqual(reg["lwp"], "/reg")
            self.assertRegex(reg["headers"]["mid"], r"^\d{16} 0$")
            self.assertTrue(socket.sent.empty())
            self.assertFalse(task.done())
            await socket.queue.put({"code": 200, "headers": reg["headers"]})
            sync = await asyncio.wait_for(socket.sent.get(), 1)
            heartbeat = await asyncio.wait_for(socket.sent.get(), 1)
            self.assertEqual(sync["lwp"], sync_frame(0)["lwp"])
            self.assertEqual(heartbeat["lwp"], "/!")
            await socket.queue.put({"code": 200, "headers": heartbeat["headers"]})
            await asyncio.wait_for(task, 1)
            self.assertFalse(connection.pending)
        finally:
            await connection.close()

    async def test_out_of_order_receipts_while_slow_push_is_processing(self):
        socket = FakeSocket()
        entered, release = asyncio.Event(), asyncio.Event()

        async def push(value):
            entered.set()
            await release.wait()

        connection = Connection(socket, push, Mock())
        await connection.start()
        try:
            await socket.queue.put({"headers": {"mid": "push"}, "body": {"syncPushPackage": {}}})
            await asyncio.wait_for(entered.wait(), 1)
            first = asyncio.create_task(connection.request(frame("test", mid="a")))
            second = asyncio.create_task(connection.request(frame("test", mid="b")))
            await socket.sent.get()
            await socket.sent.get()
            for mid in ("b", "a"):
                await socket.queue.put({"code": 200, "headers": {"mid": mid}, "body": {}})
            values = await asyncio.wait_for(asyncio.gather(first, second), 1)
            self.assertEqual([v["headers"]["mid"] for v in values], ["a", "b"])
            self.assertFalse(release.is_set())
            release.set()
            ack = await asyncio.wait_for(socket.sent.get(), 1)
            self.assertEqual(ack["headers"]["mid"], "push")
        finally:
            release.set()
            await connection.close()

    async def test_rejection_and_disconnect_are_not_success(self):
        socket = FakeSocket()
        connection = Connection(socket, AsyncMock(), Mock())
        await connection.start()
        try:
            task = asyncio.create_task(connection.request(frame("test", mid="bad")))
            await socket.sent.get()
            await socket.queue.put({"code": 200, "headers": {"mid": "bad"}, "body": {"code": 500}})
            with self.assertRaises(ChannelError) as caught:
                await task
            self.assertFalse(caught.exception.uncertain)
            task = asyncio.create_task(connection.request(frame("test", mid="closed")))
            await socket.sent.get()
            await socket.queue.put(None)
            with self.assertRaises(ChannelError) as caught:
                await task
            self.assertTrue(caught.exception.uncertain)
        finally:
            await connection.close()


class ChannelDatabaseTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.repo = AgentRepository(self.pool)
        self.repo.initialize()
        self.repo.query(
            "TRUNCATE agent.xianyu_payment_allocations,agent.xianyu_orders,"
            "agent.checkouts,agent.outbox,agent.inbox,agent.media,"
            "agent.items,agent.conversations"
        )
        self.channel = ChannelRepository(self.repo)

    def test_mapping_pending_receipts_and_console_compatibility(self):
        cid = self.channel.route("seller", "chat-a", "buyer")
        self.assertEqual(cid, self.channel.route("seller", "chat-a", "buyer"))
        with self.assertRaises(ChannelError):
            self.channel.route("seller", "chat-a", "other")
        row = self.repo.receive(cid, "xianyu:m1", "找书")
        self.assertIsNone(self.repo.receive(cid, "xianyu:m1", "找书"))
        self.assertTrue(self.repo.finish(cid, row["seq"], "亲，是这本吗？", ["candidate"]))
        self.assertFalse(self.repo.displayed(cid, "candidate", row["seq"] + 1))
        pending = self.channel.claim("seller")
        self.assertEqual(pending["conversation_id"], cid)
        self.channel.record(pending["id"], [{"state": "sent"}], "sent")
        self.assertTrue(self.repo.displayed(cid, "candidate", row["seq"] + 1))
        console = self.repo.create()["id"]
        seq = self.repo.receive(console, "test", "你好")["seq"]
        self.repo.finish(console, seq, "您好", [])
        self.assertEqual(len(self.repo.replies(console)), 1)

    def test_web_app_does_not_expose_channel_admin_or_allow_buyer_impersonation(self):
        cid = self.channel.route("seller", "chat-a", "buyer")
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(
                os.environ["BOOKFINDER_TEST_DSN"],
                "test-placeholder",
                log_root=Path(directory),
                console_token="test-console-pass",
            )

            def factory(config, repo, books, telemetry, saver):
                return build_harness(
                    config, repo, books, telemetry, saver, model=model(AIMessage(content="你好"))
                )

            app = create_app(settings, graph_factory=factory, books_override=Mock())
            with TestClient(
                app, backend_options={"loop_factory": asyncio.SelectorEventLoop}
            ) as client:
                self.assertEqual(client.get("/api/channels/xianyu").status_code, 401)
                headers = {"Authorization": "Bearer test-console-pass"}
                status = client.get("/api/channels/xianyu", headers=headers)
                self.assertEqual(status.status_code, 404)
                self.assertEqual(
                    client.post("/api/channels/xianyu/login", headers=headers).status_code, 404
                )
                response = client.post(
                    f"/api/conversations/{cid}/messages",
                    headers=headers,
                    json={"external_id": str(uuid4()), "content": "假装买家"},
                )
                self.assertEqual(response.status_code, 404)
                self.assertEqual(self.repo.history(cid), [])

    def test_restart_unknown_blocks_next_and_new_input_supersedes_pending(self):
        cid = self.channel.route("seller", "chat-a", "buyer")
        first = self.repo.receive(cid, "a", "找第一版")["seq"]
        self.repo.finish(cid, first, "确认第一版", [])
        self.repo.receive(cid, "b", "换第二版")
        self.assertIsNone(self.channel.claim("seller"))
        state = self.repo.query("SELECT state FROM agent.outbox", one=True)
        self.assertEqual(state["state"], "superseded")
        second = self.repo.latest(cid)
        self.repo.finish(cid, second, "确认第二版", [])
        pending = self.channel.claim("seller")
        self.channel.recover("seller")
        self.assertEqual(self.channel.problems("seller")[0]["state"], "unknown")
        self.channel.resolve("seller", pending["id"], "retry")
        self.assertIsNotNone(self.channel.claim("seller"))

    def test_batch_receive_deduplicates_and_wakes_existing_agent(self):
        async def run():
            session = SimpleNamespace(account="seller")
            service = Mock()
            runtime = XianyuRuntime(self.repo, service, Mock(), Mock(), None, session=session)
            runtime.accept_since_ms = 1
            from bookfinder_shop.channels.xianyu.admission import Scope

            runtime.checked_scope = AsyncMock(
                return_value=Scope("seller", "chat-a", "buyer", "600")
            )
            runtime.store.admit = lambda scope, *args: self.channel.route(
                scope.account, scope.chat, scope.peer
            )
            runtime.store.scope_matches = Mock(return_value=True)
            packet = {
                "body": {
                    "syncPushPackage": {
                        "data": [
                            {"data": wire("one")},
                            {"data": wire("two")},
                            {"data": wire("own", sender="seller")},
                        ]
                    }
                }
            }
            await runtime.receive(packet)
            await runtime.receive(packet)
            self.assertEqual(service.wake.call_count, 2)
            cid = self.channel.route("seller", "chat-a", "buyer")
            self.assertEqual(len(self.repo.history(cid)), 2)
            await runtime.receive_history(
                [history_wire(wire("three")), history_wire(wire("two")), history_wire(wire("one"))],
                "chat-a",
            )
            await runtime.receive_history([history_wire(wire("three"))], "chat-a")
            self.assertEqual(service.wake.call_count, 2)
            self.assertEqual(len(self.repo.history(cid)), 2)
            await runtime.receive_history([history_wire(wire("three"))], "chat-a", process=True)
            self.assertEqual(service.wake.call_count, 3)

        asyncio.run(run())

    def test_existing_harness_reply_reaches_channel_without_new_user_message(self):
        async def scenario(directory):
            cid = self.channel.route("seller", "chat-a", "buyer")
            config = Settings(
                os.environ["BOOKFINDER_TEST_DSN"], "test-placeholder", storage_root=Path(directory)
            )
            logs = Telemetry(Path(directory) / "logs")
            try:
                books = Mock()
                graph = build_harness(
                    config,
                    self.repo,
                    books,
                    logs,
                    InMemorySaver(),
                    model=model(AIMessage(content="亲，要找什么书呀？")),
                )
                service = AgentService(graph, self.repo, books, logs, config)
                self.repo.receive(cid, "inbound", "在吗")
                service.channel_guard = AsyncMock(return_value=True)
                await service.run(str(cid))
                row = self.repo.query("SELECT * FROM agent.outbox", one=True)
                self.assertEqual(row["state"], "pending")
                runtime = XianyuRuntime(
                    self.repo,
                    service,
                    Mock(),
                    logs,
                    None,
                    sending=True,
                    session=SimpleNamespace(account="seller"),
                )
                runtime.connection = SimpleNamespace(
                    request=AsyncMock(
                        return_value={
                            "code": 200,
                            "body": {"messageId": "platform-id"},
                        }
                    )
                )
                runtime.state = "ONLINE"
                runtime.can_process = AsyncMock(return_value=True)
                sender = asyncio.create_task(runtime.send_loop())
                try:
                    for _ in range(100):
                        current = self.repo.query("SELECT * FROM agent.outbox", one=True)
                        if current["state"] == "sent":
                            break
                        await asyncio.sleep(0.03)
                    self.assertEqual(current["state"], "sent")
                finally:
                    sender.cancel()
                    await asyncio.gather(sender, return_exceptions=True)
                # 已成功发送后的停机不能把记录倒退成 unknown。
                current = self.repo.query("SELECT * FROM agent.outbox", one=True)
                self.assertEqual(current["state"], "sent")
                self.assertEqual(current["delivery"][0]["platform_message_id"], "platform-id")
                runtime.connection.request.assert_awaited_once()
                outgoing = runtime.connection.request.call_args.args[0]
                self.assertRegex(outgoing["headers"]["mid"], r"^\d{16} 0$")
                self.assertEqual(current["delivery"][0]["request_id"], outgoing["headers"]["mid"])
                self.assertEqual(
                    current["delivery"][0]["message_uuid"], outgoing["body"][0]["uuid"]
                )
                self.assertEqual(outgoing["body"][1]["actualReceivers"][0], "buyer@goofish")
            finally:
                logs.close()

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(scenario(directory))

    def test_partial_send_only_retries_unsent_image(self):
        async def scenario():
            cid = self.channel.route("seller", "chat-a", "buyer")
            seq = self.repo.receive(cid, "request", "找书")["seq"]
            mid = str(uuid4())
            self.repo.finish(cid, seq, "亲，是这本吗？", [], images=[{"id": mid}])
            media = SimpleNamespace(get=Mock(return_value=({"width": 100, "height": 120}, "fake")))
            session = SimpleNamespace(
                account="seller",
                upload=AsyncMock(
                    side_effect=[
                        ChannelError("IMAGE_UPLOAD_REJECTED"),
                        "https://img.alicdn.com/test.jpg",
                    ]
                ),
            )
            runtime = XianyuRuntime(
                self.repo, Mock(), media, Mock(), None, session=session, sending=True
            )
            connection = SimpleNamespace(request=AsyncMock(return_value={"code": 200, "body": {}}))
            runtime.connection = connection
            runtime.state = "ONLINE"
            runtime.can_process = AsyncMock(return_value=True)
            sender = asyncio.create_task(runtime.send_loop())
            try:
                for _ in range(100):
                    row = self.repo.query("SELECT * FROM agent.outbox", one=True)
                    if row["state"] == "failed":
                        break
                    await asyncio.sleep(0.03)
                self.assertEqual(row["state"], "failed")
                self.assertEqual(row["delivery"][0]["state"], "sent")
                self.channel.resolve("seller", row["id"], "retry")
                for _ in range(100):
                    state = self.repo.query("SELECT state FROM agent.outbox", one=True)["state"]
                    if state == "sent":
                        break
                    await asyncio.sleep(0.03)
                self.assertEqual(state, "sent")
                self.assertEqual(connection.request.await_count, 2)
                self.assertEqual(media.get.call_args.args, (cid, mid))
                body = connection.request.call_args.args[0]["body"][0]
                content = json.loads(base64.b64decode(body["content"]["custom"]["data"]))
                self.assertEqual(content["contentType"], 2)
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)

        asyncio.run(scenario())
