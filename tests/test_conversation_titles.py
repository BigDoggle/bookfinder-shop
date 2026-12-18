"""对话标题与真实 SQLite、消息 API 的组合测试，不调用外部服务。"""

import asyncio
import json
import threading
import time
import unittest
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from langchain_core.exceptions import ModelConnectionError
from langchain_core.messages import AIMessage
from sqlite_fixture import sqlite_settings
from test_agent import model
from test_agent_media import png

from bookfinder_shop.agent.harness import build_harness
from bookfinder_shop.agent.media import MediaStore
from bookfinder_shop.agent.sqlite_repository import SQLiteWebRepository
from bookfinder_shop.agent.titles import ConversationTitleGenerator, build_title_model
from bookfinder_shop.agent.web import WEB_WORKSPACE_ID, create_app


class TitleRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_image_message_only_no_agent_history_tools_or_reasoning(self):
        settings = sqlite_settings(self)
        repo = SQLiteWebRepository(settings.sqlite_path, visitor=WEB_WORKSPACE_ID)
        repo.initialize()
        media = MediaStore(settings.storage_root, repo)
        cid = repo.create()["id"]
        mid = media.save(cid, png())["id"]
        repo.receive(cid, "image", "", media_ids=[mid, mid])
        repo.receive(cid, "later", "下一条不能提前交给标题模型")
        [row] = repo.title_inputs(1)
        self.assertEqual(repo.conversation(cid)["title"], "图片找书")
        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "id": "title",
                    "object": "chat.completion",
                    "model": "deepseek-flash",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "  图书编号 4827  "},
                        }
                    ],
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            llm = build_title_model(settings, http_async_client=client)
            generator = ConversationTitleGenerator(repo, llm, media, Mock())
            self.assertEqual(await generator.generate(row), "图书编号 4827")
        [payload] = requests
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertEqual(payload["max_tokens"], 64)
        self.assertEqual(payload["temperature"], 0.3)
        self.assertNotIn("tools", payload)
        self.assertEqual([m["role"] for m in payload["messages"]], ["system", "user"])
        [image] = payload["messages"][1]["content"]
        self.assertEqual(image["image_url"]["url"], media.data_url(cid, mid))


class ConversationTitleTests(unittest.TestCase):
    def setUp(self):
        self.settings = sqlite_settings(self)
        self.repo = SQLiteWebRepository(self.settings.sqlite_path, visitor=WEB_WORKSPACE_ID)
        self.repo.initialize()
        self.llm = AsyncMock()
        self.router = model(*[AIMessage(content="收到。") for _ in range(8)])

    def app(self):
        return create_app(
            self.settings,
            graph_factory=lambda *args: build_harness(*args, model=self.router),
            worker_factory=lambda *args: None,
            title_model_factory=lambda _: self.llm,
        )

    def client(self):
        return TestClient(self.app(), backend_options={"loop_factory": asyncio.SelectorEventLoop})

    def until(self, condition):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.03)
        self.fail("等待标题或对话结果超时")

    def gate_model(self, *answers):
        called, release = threading.Event(), threading.Event()
        choices = iter(answers)

        async def slow(*args, **kwargs):
            called.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
            return AIMessage(content=next(choices))

        self.llm.ainvoke.side_effect = slow
        return called, release

    def send(self, client, url, content, external=None):
        return (
            client.post(
                url + "/messages",
                json={"external_id": external or str(uuid4()), "content": content},
            )
            .raise_for_status()
            .json()
        )

    def test_slow_naming_does_not_block_chat_duplicate_or_rename_followups(self):
        called, release = self.gate_model("微积分教材选择")
        with self.client() as client:
            cid = client.post("/api/conversations").json()["id"]
            url = "/api/conversations/" + cid
            text = "你好，我在自学微积分，想问一下你有什么好的入门教材可以推荐给我吗？"
            key = str(uuid4())
            self.send(client, url, text, key)
            self.assertTrue(called.wait(8))
            self.assertTrue(client.get("/api/conversations").json()[0]["title_pending"])
            self.assertTrue(self.send(client, url, text, key)["duplicate"])
            self.until(lambda: self.repo.replies(cid))
            detail = client.get(url).json()
            self.assertEqual(detail["conversation"]["title"], text[:28])
            self.assertFalse(detail["running"])
            self.assertEqual(detail["tasks"], [])
            self.send(client, url, "换个话题，我想学做饭")
            release.set()
            self.until(lambda: self.repo.conversation(cid)["title"] == "微积分教材选择")
            self.assertFalse(client.get("/api/conversations").json()[0]["title_pending"])
            self.assertEqual(client.get("/api/conversations").json()[0]["title"], "微积分教材选择")
            self.until(lambda: len(self.repo.replies(cid)) == 2)
            self.assertNotIn("微积分教材选择", str(self.router._seen))
        with self.client() as client:
            self.send(client, url, "还是回到之前的话题")
            self.until(lambda: len(self.repo.replies(cid)) == 3)
            self.assertEqual(client.get(url).json()["conversation"]["title"], "微积分教材选择")
        self.llm.ainvoke.assert_awaited_once()

    def test_greeting_then_queued_messages_keep_first_topic_and_only_one_input(self):
        called, release = self.gate_model("-", "青岛三日行程")
        with self.client() as client:
            cid = client.post("/api/conversations").json()["id"]
            url = "/api/conversations/" + cid
            self.send(client, url, "你好")
            self.assertTrue(called.wait(8))
            self.send(client, url, "帮我规划去青岛玩三天")
            self.send(client, url, "另一个问题")
            release.set()
            self.until(lambda: self.repo.conversation(cid)["title"] == "青岛三日行程")
        self.assertEqual(
            [call.args[0][-1].text for call in self.llm.ainvoke.await_args_list],
            ["你好", "帮我规划去青岛玩三天"],
        )

    def test_manual_rename_and_delete_win_over_delayed_title(self):
        called, release = self.gate_model("不应覆盖", "不应覆盖")
        with self.client() as client:
            first, second = [client.post("/api/conversations").json()["id"] for _ in range(2)]
            urls = ["/api/conversations/" + cid for cid in (first, second)]
            for url in urls:
                self.send(client, url, "原始标题")
            self.assertTrue(called.wait(8))
            self.until(lambda: self.llm.ainvoke.await_count == 2)
            client.patch(urls[0], json={"title": "手动标题"}).raise_for_status()
            client.delete(urls[1]).raise_for_status()
            release.set()
            log = self.settings.log_root / "events.jsonl"
            self.until(lambda: log.read_text("utf8").count("title.discarded") == 2)
            self.assertEqual(self.repo.conversation(first)["title"], "手动标题")
            self.assertTrue(self.repo.conversation(first)["custom_title"])
            self.assertEqual(client.get(urls[1]).status_code, 404)
            self.assertEqual(self.repo.conversations(deleted=True)[0]["title"], "原始标题")

    def test_failure_keeps_fallback_and_does_not_log_prompt_or_mark_chat_failed(self):
        self.llm.ainvoke.side_effect = TimeoutError("sensitive-payload")
        with self.client() as client:
            cid = client.post("/api/conversations").json()["id"]
            url = "/api/conversations/" + cid
            self.send(client, url, "消息内容不应进入日志")
            self.until(lambda: self.repo.conversation(cid)["title_after"] is None)
            self.until(lambda: self.repo.replies(cid))
            data = client.get(url).json()
            self.assertFalse(data["conversation"]["has_error"])
            self.assertEqual(data["conversation"]["title"], "消息内容不应进入日志")
        log = (self.settings.log_root / "events.jsonl").read_text("utf8")
        self.assertIn("title.failed", log)
        self.assertEqual(self.llm.ainvoke.await_count, 2)
        self.assertNotIn("sensitive-payload", log)
        self.assertNotIn("消息内容不应进入日志", log)

    def test_connection_failure_retries_only_the_original_message(self):
        self.llm.ainvoke.side_effect = [
            ModelConnectionError("offline"),
            AIMessage(content="勾股定理通俗解释"),
        ]
        with self.client() as client:
            cid = client.post("/api/conversations").json()["id"]
            url = "/api/conversations/" + cid
            self.send(client, url, "请解释勾股定理")
            self.send(client, url, "另一个问题")
            self.until(lambda: self.repo.conversation(cid)["title"] == "勾股定理通俗解释")
        self.assertEqual(
            [call.args[0][-1].text for call in self.llm.ainvoke.await_args_list],
            ["请解释勾股定理"] * 2,
        )

    def test_legacy_database_untouched_restart_resumes_only_pending_work_in_scope(self):
        old = self.repo.create()["id"]
        self.repo.receive(old, "old", "旧标题")
        self.repo.pause(old, True)
        with self.repo.connection(write=True) as conn:
            conn.execute("ALTER TABLE conversations DROP COLUMN title_after")
        self.repo.initialize()
        self.assertIsNone(self.repo.conversation(old)["title_after"])
        foreign = self.repo.for_visitor("another")
        foreign.receive(foreign.create()["id"], "foreign", "不属于此工作区")
        cid = self.repo.create()["id"]
        self.repo.receive(cid, "greeting", "你好")
        [first] = self.repo.title_inputs(4)
        self.repo.finish_title(first, None, defer=True)
        self.repo.receive(cid, "result", "任务结果不参与命名", kind="result")
        self.assertFalse(any(row["title_pending"] for row in self.repo.conversations()))
        self.repo.receive(cid, "topic", "这次需要一份计划")
        self.llm.ainvoke.return_value = AIMessage(content="制定计划")
        with self.client():
            self.until(lambda: self.repo.conversation(cid)["title"] == "制定计划")
        self.llm.ainvoke.assert_awaited_once()
        self.assertEqual(self.llm.ainvoke.await_args.args[0][-1].text, "这次需要一份计划")
        self.assertEqual(self.repo.conversation(old)["title"], "旧标题")
