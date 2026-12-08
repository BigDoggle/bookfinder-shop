"""真实数据库与官方 Harness 的组合测试，模型使用可控替身，不消耗 API 配额。"""

import asyncio
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from deepagents.backends import StateBackend
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import PrivateAttr
from test_repository import PostgresTestCase

from bookfinder_shop.agent.auth import (
    SESSION_SECONDS,
    issue_session,
    session_visitor,
    visitor_cookie_name,
)
from bookfinder_shop.agent.harness import ALLOWED, DurableSummary, RunContext, build_harness
from bookfinder_shop.agent.replies import CustomerReply
from bookfinder_shop.agent.repository import AgentRepository
from bookfinder_shop.agent.service import AgentService
from bookfinder_shop.agent.settings import Settings
from bookfinder_shop.agent.shopping import payment_route
from bookfinder_shop.agent.telemetry import Telemetry, compact_exception, error_details, sanitize
from bookfinder_shop.agent.tools import tool_failure
from bookfinder_shop.agent.web import create_app
from bookfinder_shop.books.models import (
    BookMatch,
    BookMetadata,
    Candidate,
    MatchStatus,
    PrepareResult,
    SearchHit,
    SearchResult,
    SourceHints,
    SourceRef,
)


class ScriptedModel(ChatOpenAI):
    _answers: list = PrivateAttr(default_factory=list)
    _seen: list = PrivateAttr(default_factory=list)
    _entered: object = PrivateAttr(default=None)
    _release: object = PrivateAttr(default=None)

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        self._seen.append(messages)
        if len(self._seen) == 1 and self._entered:
            self._entered.set()
            await self._release.wait()
        if not self._answers:
            raise RuntimeError("测试模型响应已耗尽")
        answer = self._answers.pop(0)
        message = answer(messages) if callable(answer) else answer
        # 正式 Agent 使用框架的回复协议；摘要调用没有绑定此工具，仍返回普通文本。
        if not message.tool_calls and any(
            t.get("function", {}).get("name") == "CustomerReply" for t in kwargs.get("tools", [])
        ):
            message = tool_call(
                "CustomerReply",
                {"text": message.text, "presentations": []},
                "reply-" + str(len(self._seen)),
            )
        return ChatResult(generations=[ChatGeneration(message=message)])


def model(*answers):
    result = ScriptedModel(model="deepseek-flash", api_key="test-placeholder-not-real")
    result._answers = list(answers)
    return result


def tool_call(name, args, call_id="call-1"):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


class LogTests(unittest.TestCase):
    def test_visitor_session_expiration_tampering_and_key_rotation(self):
        secret = "test-visitor-secret"
        value = issue_session(secret, visitor="owner", now=1000)
        self.assertEqual(session_visitor(value, secret, now=1000), "owner")
        self.assertTrue(session_visitor(value, secret, now=1000 + SESSION_SECONDS - 1))
        self.assertIsNone(session_visitor(value, secret, now=1000 + SESSION_SECONDS))
        self.assertIsNone(session_visitor(value, "rotated-visitor-secret", now=1000))
        self.assertIsNone(session_visitor(value + "tampered", secret, now=1000))
        self.assertNotIn(secret, value)
        for invalid in ("bad", "1.nonce.签名", "x.nonce.signature"):
            self.assertIsNone(session_visitor(invalid, secret, now=0))

    def test_tool_runtime_context_has_no_secret_configuration(self):
        from dataclasses import asdict

        config = Settings("postgresql://private", "private-model-key")
        value = json.dumps(asdict(RunContext.create("conversation", "run", config)))
        self.assertNotIn("private", value)

    def test_log_redacts_credentials_urls_and_keeps_metrics(self):
        value = sanitize(
            {
                "password": "hidden",
                "api_key": "hidden",
                "input_tokens": 42,
                "message": "sk-unit-test-secret https://example.invalid/a?token=secret",
            }
        )
        self.assertNotIn("hidden", json.dumps(value))
        self.assertNotIn("example.invalid", json.dumps(value))
        self.assertEqual(value["input_tokens"], 42)

    def test_compact_exception_drops_traceback_and_validation_input(self):
        from pydantic import BaseModel, ValidationError

        class Sample(BaseModel):
            title: str

        noise = "SECRETINPUT" * 80
        with self.assertRaises(ValidationError) as caught:
            Sample.model_validate({"blob": noise})
        text = compact_exception(caught.exception)
        self.assertNotIn("SECRETINPUT", text)
        self.assertIn("title", text)
        frames = "\n".join(
            f'  File "module{i}.py", line {i}, in run\n    step()' for i in range(30)
        )
        text = compact_exception(
            ValueError("Traceback (most recent call last):\n" + frames + "\nValueError: bad page")
        )
        self.assertNotIn("module0.py", text)
        self.assertIn("module29.py", text)
        self.assertIn("bad page", text)
        self.assertLess(len(text), 500)
        stopped = tool_failure("AUTH_REQUIRED", ValueError("login expired"), True)
        self.assertEqual(stopped["error"]["action"], "stop")
        self.assertFalse(stopped["error"]["retryable"])
        self.assertIn("login expired", stopped["error"]["message"])
        retry = tool_failure("STALE_OR_INVALID_INPUT", ValueError("页码超出范围"), True)
        self.assertEqual(retry["error"]["action"], "retry")
        self.assertIn("页码超出范围", retry["error"]["message"])

    def test_silent_reply_is_allowed_and_formal_route_is_not_console(self):
        from pydantic import ValidationError

        silent = CustomerReply.model_validate({"send": False, "text": "", "presentations": []})
        self.assertFalse(silent.send)
        spoken = CustomerReply.model_validate({"text": "您可以先拍下，然后我发链接。"})
        self.assertTrue(spoken.send)
        with self.assertRaises(ValidationError):
            CustomerReply.model_validate({"send": True, "text": "  ", "presentations": []})
        self.assertEqual(payment_route("console"), "owner_test")
        self.assertEqual(payment_route("taobao"), "formal")
        self.assertEqual(payment_route("pinduoduo"), "formal")

    def test_exception_keeps_stack_without_message_or_locals(self):
        try:
            raise RuntimeError("secret-password")
        except RuntimeError as exc:
            value = error_details(exc)
        self.assertNotIn("secret-password", json.dumps(value))
        self.assertTrue(value["frames"])

    def test_telemetry_scopes_debug_events_and_writes_rotating_log(self):
        with tempfile.TemporaryDirectory() as temp:
            t = Telemetry(Path(temp))
            t.emit("one", conversation_id="A", password="never-print")
            t.emit("two", conversation_id="B")
            self.assertEqual(len(t.recent("A")), 1)
            t.close()
            self.assertNotIn("never-print", (Path(temp) / "events.jsonl").read_text())


class AgentDatabaseTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.repo = AgentRepository(self.pool)
        self.repo.initialize()
        self.repo.query(
            "TRUNCATE agent.xianyu_payment_allocations,agent.xianyu_orders,"
            "agent.checkouts, agent.outbox, agent.inbox, "
            "agent.media, agent.items, agent.conversations"
        )
        self.cid = self.repo.create()["id"]
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.logs = Telemetry(Path(self.temp.name))
        self.addCleanup(self.logs.close)
        self.settings = Settings(os.environ["BOOKFINDER_TEST_DSN"], "placeholder")
        self.books = Mock()

    def run_async(self, operation):
        # psycopg async 在 Windows 也使用官方支持的 Selector。
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            return runner.run(operation)

    def graph(self, m, saver=None):
        return build_harness(
            self.settings, self.repo, self.books, self.logs, saver or InMemorySaver(), model=m
        )

    def context(self):
        return RunContext.create(str(self.cid), uuid4().hex, self.settings)

    def test_duplicate_input_and_stale_reply(self):
        self.assertIsNotNone(self.repo.receive(self.cid, "same", "第一条"))
        self.assertIsNone(self.repo.receive(self.cid, "same", "重复"))
        seq = self.repo.latest(self.cid)
        self.repo.receive(self.cid, "second", "补充要求")
        self.assertFalse(self.repo.finish(self.cid, seq, "过时回复", []))
        self.assertFalse(self.repo.replies(self.cid))

    def test_session_lock_excludes_other_worker(self):
        conn = self.repo.try_lock(self.cid)
        self.assertIsNotNone(conn)
        try:
            self.assertIsNone(self.repo.try_lock(self.cid))
        finally:
            self.repo.unlock(conn, self.cid)

    def test_revision_change_invalidates_confirmation_and_jobs(self):
        item = self.repo.save_search(self.cid, "first", {"edition": "第四版"}, [])
        self.repo.select(
            self.cid, item["id"], 1, {"candidate_id": "A", "job_id": "J"}, {"message_seq": 1}
        )
        changed = self.repo.save_search(
            self.cid, "second", {"edition": "第五版"}, [], item["id"], 1
        )
        self.assertEqual(changed["revision"], 2)
        self.assertIsNone(changed["confirmed"])
        self.assertEqual(changed["selections"], [])
        with self.assertRaises(ValueError):
            self.repo.select(self.cid, item["id"], 1, {"candidate_id": "A"})
        with self.assertRaises(LookupError):
            self.repo.item(uuid4(), item["id"])

    def test_running_model_absorbs_followup_and_drops_old_answer(self):
        async def scenario():
            self.repo.receive(self.cid, "one", "找第四版")
            m = model(
                tool_call("CustomerReply", {"text": "第四版有的"}, "old-reply"),
                AIMessage(content="好的，按第五版找。"),
            )
            m._entered, m._release = asyncio.Event(), asyncio.Event()
            g = self.graph(m)
            task = asyncio.create_task(
                g.ainvoke(
                    {"messages": []},
                    {"configurable": {"thread_id": str(self.cid)}},
                    context=self.context(),
                )
            )
            await asyncio.wait_for(m._entered.wait(), 5)
            self.repo.receive(self.cid, "two", "改成第五版")
            m._release.set()
            result = await asyncio.wait_for(task, 10)
            self.assertEqual(result["structured_response"]["text"], "好的，按第五版找。")
            # 第二次模型调用不得收到已撤回回复的工具调用或工具结果。
            for message in m._seen[-1]:
                self.assertNotEqual(getattr(message, "tool_call_id", None), "old-reply")
                self.assertNotIn("old-reply", [x["id"] for x in getattr(message, "tool_calls", ())])
            self.assertTrue(any("第五版" in x.text for x in m._seen[-1]))
            self.assertEqual(result["consumed_seq"], self.repo.latest(self.cid))

        self.run_async(scenario())

    def test_search_tool_roundtrip_uses_actual_booktools_result(self):
        async def scenario():
            self.repo.receive(self.cid, "one", "找测试教材第四版 PDF")
            candidate = Candidate(
                metadata=BookMetadata(title="测试教材", edition="第四版", format="pdf"),
                source=SourceRef(
                    provider="test", adapter="test", record_id="1", hints=SourceHints(format="pdf")
                ),
            )
            self.books.search_books = AsyncMock(
                return_value=SearchResult(
                    sources=(),
                    candidates=(
                        SearchHit(candidate=candidate, match=BookMatch(status=MatchStatus.MATCH)),
                    ),
                )
            )
            self.books.prepare_book.return_value = PrepareResult(job_id=uuid4())

            def prepare(messages):
                response = json.loads(
                    next(x.content for x in reversed(messages) if isinstance(x, ToolMessage))
                )
                item = response["item"]
                return tool_call(
                    "prepare_book",
                    {
                        "item_id": item["id"],
                        "revision": item["revision"],
                        "candidate_id": item["candidates"][0]["id"],
                    },
                    "prepare",
                )

            m = model(
                tool_call(
                    "search_books",
                    {"query": {"title": "测试教材", "edition": "第四版", "format": "pdf"}},
                ),
                prepare,
                AIMessage(content="亲，您看是第四版这本吗？"),
            )
            result = await self.graph(m).ainvoke(
                {"messages": []},
                {"configurable": {"thread_id": str(self.cid)}},
                context=self.context(),
            )
            self.assertTrue(result["structured_response"]["text"].startswith("亲"))
            self.books.prepare_book.assert_called_once()
            self.assertEqual(len(self.repo.items(self.cid)[0]["selections"]), 1)

        self.run_async(scenario())

    def test_readonly_history_tools_do_not_allow_write(self):
        async def scenario():
            self.repo.receive(self.cid, "one", "试一下历史工具")
            m = model(
                tool_call("write_file", {"file_path": "/history.md", "content": "bad"}),
                AIMessage(content="好的"),
            )
            g = self.graph(m)
            result = await g.ainvoke(
                {"messages": []},
                {"configurable": {"thread_id": str(self.cid)}},
                context=self.context(),
            )
            self.assertFalse(result.get("files"))
            self.assertEqual(result["structured_response"]["text"], "好的")

        self.run_async(scenario())

    def test_history_failure_cannot_silently_compact(self):
        async def scenario():
            summary = DurableSummary(model(AIMessage(content="summary")), backend=StateBackend())
            backend = Mock()
            backend.adownload_files = AsyncMock(return_value=[])
            backend.awrite = AsyncMock(return_value=Mock(error="disk unavailable"))
            with self.assertRaisesRegex(RuntimeError, "HISTORY_ARCHIVE_FAILED"):
                await summary._aoffload_to_backend(backend, [], "session")

        self.run_async(scenario())

    def test_compaction_archives_history_and_model_can_read_it(self):
        async def scenario():
            # 固定客服规则和工具已超过 4k；本例验证归档回读，不依赖绕过预算检查。
            settings = replace(self.settings, input_tokens=12000)
            self.repo.receive(self.cid, "one", "请继续核对要求")

            def respond(messages):
                if any("Context Extraction Assistant" in x.text for x in messages):
                    return AIMessage(content="用户需要扫描版 PDF，之前确认的是第四版。")
                return AIMessage(content="好的亲，继续按第四版 PDF 核对。")

            m = model(*([respond] * 8))
            g = build_harness(settings, self.repo, self.books, self.logs, InMemorySaver(), model=m)
            old = []
            for n in range(12):
                text = f"历史记录{n}：用户要求扫描版PDF，版次要核对。" * 180
                old.append(HumanMessage(content=text) if n % 2 == 0 else AIMessage(content=text))
            config = {"configurable": {"thread_id": str(self.cid)}}
            result = await g.ainvoke(
                {"messages": old}, config, context=RunContext.create(self.cid, "compact", settings)
            )
            histories = {
                k: v
                for k, v in result.get("files", {}).items()
                if k.startswith("/conversation_history/")
            }
            self.assertTrue(histories)
            self.assertIn("历史记录0", json.dumps(histories, ensure_ascii=False))
            path = next(iter(histories))
            read_started = False

            def reread(messages):
                nonlocal read_started
                if any("Context Extraction Assistant" in x.text for x in messages):
                    return AIMessage(content="用户之前要扫描版 PDF，需回读历史核对。")
                if not read_started:
                    read_started = True
                    return tool_call("read_file", {"file_path": path, "offset": 0, "limit": 5})
                return AIMessage(content="您之前要扫描版 PDF。")

            m._answers = [reread] * 10
            self.repo.receive(self.cid, "two", "之前要求哪种格式？")
            result = await g.ainvoke(
                {"messages": []}, config, context=RunContext.create(self.cid, "read", settings)
            )
            self.assertIn("扫描版", result["structured_response"]["text"])
            self.assertTrue(
                any(
                    isinstance(x, ToolMessage) and x.name == "read_file" for x in result["messages"]
                )
            )

        self.run_async(scenario())

    def test_display_confirmation_is_bound_to_revision_and_message_order(self):
        seq = self.repo.receive(self.cid, "one", "找书")["seq"]
        item = self.repo.save_search(self.cid, "op", {"title": "测试教材"}, [])
        reference = f"{item['id']}:1:candidate"
        self.repo.finish(self.cid, seq, "亲，您看是这本吗？", [reference])
        confirm = self.repo.receive(self.cid, "two", "确认候选 candidate")["seq"]
        self.assertIsNotNone(self.repo.displayed(self.cid, reference, confirm))
        self.assertIsNone(self.repo.displayed(self.cid, reference, seq))
        self.assertIsNone(self.repo.displayed(self.cid, f"{item['id']}:2:candidate", confirm))

    def test_postgres_checkpoint_survives_new_graph(self):
        async def scenario():
            async with AsyncConnectionPool(
                self.settings.database_url,
                open=False,
                kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
            ) as pool:
                saver = AsyncPostgresSaver(pool)
                await saver.setup()
                config = {"configurable": {"thread_id": str(self.cid)}}
                self.repo.receive(self.cid, "one", "我需要 PDF")
                await self.graph(model(AIMessage(content="好的")), saver).ainvoke(
                    {"messages": []}, config, context=self.context()
                )
                other = self.graph(
                    model(AIMessage(content="您之前要的是 PDF")), AsyncPostgresSaver(pool)
                )
                saved = await other.aget_state(config)
                self.assertEqual(saved.values["consumed_seq"], self.repo.latest(self.cid))
                self.assertTrue(any("PDF" in x.text for x in saved.values["messages"]))

        self.run_async(scenario())

    def test_web_is_public_over_https_and_rejects_cross_origin(self):
        settings = replace(
            self.settings, log_root=Path(self.temp.name), storage_root=Path(self.temp.name)
        )

        def factory(config, repo, books, telemetry, saver):
            return build_harness(
                config, repo, books, telemetry, saver, model=model(AIMessage(content="好的"))
            )

        app = create_app(settings, graph_factory=factory, books_override=self.books)
        with TestClient(app, backend_options={"loop_factory": asyncio.SelectorEventLoop}) as client:
            self.assertEqual(client.get("https://books.example/api/status").status_code, 200)
            self.assertEqual(client.get("http://books.example/api/status").status_code, 403)
            self.assertEqual(
                client.post(
                    "/api/conversations", headers={"Origin": "https://other.invalid"}
                ).status_code,
                403,
            )
            self.assertIn("找书助手", client.get("/").text)

    def test_visitor_cookie_survives_restart_and_keeps_the_same_conversations(self):
        settings = replace(
            self.settings, log_root=Path(self.temp.name), storage_root=Path(self.temp.name)
        )

        def factory(config, repo, books, telemetry, saver):
            return build_harness(
                config, repo, books, telemetry, saver, model=model(AIMessage(content="好的"))
            )

        app = create_app(settings, graph_factory=factory, books_override=self.books)
        options = {
            "backend_options": {"loop_factory": asyncio.SelectorEventLoop},
            "base_url": "https://testserver",
        }
        with TestClient(app, **options) as client:
            self.assertEqual(client.post("/api/auth/session").status_code, 404)
            with patch("bookfinder_shop.agent.auth.time.time", return_value=1000):
                response = client.get("/api/status")
                created = client.post("/api/conversations").json()
            self.assertEqual(response.status_code, 200)
            header = response.headers["set-cookie"]
            for flag in ("HttpOnly", "Secure", "SameSite=strict", "Max-Age=2592000"):
                self.assertIn(flag, header)
            saved = client.cookies.get(visitor_cookie_name(True))
            secret = app.state.visitor_secret

        # 新浏览器默认是另一访客；恢复该浏览器先前的 Cookie 才能看到原会话。
        with TestClient(app, **options) as client:
            self.assertEqual(client.get("/api/conversations").json(), [])
            client.cookies.set(
                visitor_cookie_name(True), saved, domain="testserver.local", path="/"
            )
            with patch("bookfinder_shop.agent.auth.time.time", return_value=2000):
                response = client.get("/api/status")
                self.assertEqual(client.get("/api/conversations").json()[0]["id"], created["id"])
            self.assertEqual(response.status_code, 200)
            renewed = client.cookies.get(visitor_cookie_name(True))
            self.assertEqual(app.state.visitor_secret, secret)
            self.assertEqual(
                session_visitor(renewed, secret, now=1000 + SESSION_SECONDS),
                session_visitor(saved, secret, now=1000),
            )

    def test_web_routes_ignore_legacy_channel_and_do_not_publish_unbound_files(self):
        settings = replace(
            self.settings, log_root=Path(self.temp.name), storage_root=Path(self.temp.name)
        )

        def factory(config, repo, books, telemetry, saver):
            return build_harness(
                config,
                repo,
                books,
                telemetry,
                saver,
                model=model(AIMessage(content="好的")),
                web_chat=True,
            )

        app = create_app(settings, graph_factory=factory, books_override=self.books)
        self.repo.receive(self.cid, "legacy", "旧版待处理输入")
        legacy_web = AgentRepository(self.pool, channel="web").create()["id"]
        with (
            patch.dict(os.environ, {"BOOKFINDER_XIANYU_ENABLED": "1"}),
            TestClient(app, backend_options={"loop_factory": asyncio.SelectorEventLoop}) as client,
        ):
            url = f"/api/files/{uuid4()}/share"
            headers = {"Authorization": "Bearer console-test"}
            self.assertEqual(client.post(url, json={}, headers=headers).status_code, 404)
            self.assertEqual(client.get("/xianyu", headers=headers).status_code, 404)
            self.assertEqual(client.get("/api/xianyu/status", headers=headers).status_code, 404)
            self.assertEqual(client.get("/static/xianyu.js").status_code, 404)
            self.assertEqual(client.get("/api/conversations", headers=headers).json(), [])
            old_url = f"/api/conversations/{self.cid}"
            self.assertEqual(client.get(old_url, headers=headers).status_code, 404)
            self.assertEqual(client.delete(old_url, headers=headers).status_code, 404)
            self.assertEqual(client.get(f"/api/conversations/{legacy_web}").status_code, 404)
            self.assertEqual(app.state.repo.runnable(), [])
            self.assertEqual(self.repo.replies(self.cid), [])

    def test_paused_conversation_does_not_commit_reply(self):
        seq = self.repo.receive(self.cid, "one", "找书")["seq"]
        self.repo.pause(self.cid, True)
        self.assertFalse(self.repo.finish(self.cid, seq, "不应发送", []))

    def test_background_waits_for_all_volumes_and_deduplicates_notice(self):
        async def scenario():
            expected = {"title": "测试教材", "volumes": ["上册", "下册"]}
            item = self.repo.save_search(self.cid, "volumes", expected, [])
            upper_job, lower_job = uuid4(), uuid4()
            for candidate_id, volume, job in [
                ("upper", "上册", upper_job),
                ("lower", "下册", lower_job),
            ]:
                self.repo.select(
                    self.cid,
                    item["id"],
                    1,
                    {
                        "candidate_id": candidate_id,
                        "job_id": str(job),
                        "expected": {"title": "测试教材", "volumes": [volume]},
                    },
                )
            from bookfinder_shop.books.models import DownloadResult, JobState

            def result(job, expected):
                state = JobState.SUCCEEDED if job == upper_job else JobState.RUNNING
                return DownloadResult(
                    job_id=job,
                    state=state,
                    attempt_count=1,
                    file_id=uuid4() if state == JobState.SUCCEEDED else None,
                )

            self.books.get_download.side_effect = result
            service = AgentService(Mock(), self.repo, self.books, self.logs, self.settings)
            service.wake = Mock()
            await service.check_results()
            self.assertFalse(self.repo.pending(self.cid, 0))
            self.books.get_download.side_effect = lambda job, expected: DownloadResult(
                job_id=job, state=JobState.SUCCEEDED, attempt_count=1, file_id=uuid4()
            )
            await service.check_results()
            self.assertEqual(len(self.repo.pending(self.cid, 0)), 1)
            await service.check_results()
            self.assertEqual(len(self.repo.pending(self.cid, 0)), 1)
            service.wake.assert_called_once()

        self.run_async(scenario())

    def test_read_tool_names_are_explicit_allowlist(self):
        self.assertEqual(
            ALLOWED - {"ls", "glob", "grep", "read_file"},
            {
                "search_books",
                "update_book_request",
                "delegate_finding",
                "prepare_book",
                "get_download",
                "inspect_book_pages",
                "view_images",
                "get_trade_context",
                "choose_purchase",
                "record_service_issue",
                "resend_purchase",
                "deliver_purchase",
                "CustomerReply",
                "stop_finding",
                "inspect_purchase",
                "repair_purchase_link",
                "resolve_service_issue",
            },
        )
