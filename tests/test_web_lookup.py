"""通过真实网页 HTTP 入口、Deep Agents 及两种存储验证 Router/Worker。"""

import asyncio
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event
from uuid import uuid4

from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage, ToolMessage
from PIL import Image
from test_agent import model, tool_call
from test_repository import PostgresTestCase

from bookfinder_shop.agent.harness import build_harness
from bookfinder_shop.agent.lookup import build_lookup_worker
from bookfinder_shop.agent.repository import AgentRepository
from bookfinder_shop.agent.settings import Settings
from bookfinder_shop.agent.sqlite_repository import SQLiteWebRepository
from bookfinder_shop.agent.web import create_app
from bookfinder_shop.books.models import BookfinderError, Candidate, ErrorCode, SourceRef, ToolError
from bookfinder_shop.books.search import SearchService
from bookfinder_shop.books.storage import FileStore
from bookfinder_shop.books.tools import BookTools

ALPHA, BETA = "化工原理", "国际组织"
CATALOG = "https://catalog.example/book/"
ACADEMIC_INPUT = "帮我找天津大学的化工原理第四版，上下册 PDF。"
ACADEMIC_TASK = "查找天津大学编写的《化工原理》第四版，优先提供上下册的 PDF 来源。"


def call(name, args):
    return tool_call(name, args, uuid4().hex)


def last_input(messages):
    return next(
        message
        for message in reversed(messages)
        if isinstance(message, HumanMessage)
        and message.additional_kwargs.get("input_kind") != "viewed_images"
    )


class Source:
    name = "test_catalog"

    def __init__(self):
        self.waiting = {}
        self.calls = []
        self.leading_records = 0

    async def search(self, query):
        key = (query.title, query.edition)
        self.calls.append(key)
        while key in self.waiting and not self.waiting[key].is_set():
            await asyncio.sleep(0.01)
        if query.title == "暂时无法检索":
            raise BookfinderError(ToolError(code=ErrorCode.SOURCE_UNAVAILABLE, message="fixture"))
        part = "alpha" if query.title == ALPHA else "beta"
        record_id = f"{part}-{query.edition or 'basic'}"
        candidate = Candidate(
            metadata={
                "title": query.title,
                "edition": query.edition,
                "format": "pdf",
                "authors": ("柴诚敬",) if query.title == ALPHA else ("《国际组织》编写组",),
            },
            source=SourceRef(provider=self.name, adapter=self.name, record_id=record_id),
            public_links=(CATALOG + record_id, "https://private:token@catalog.example/hidden"),
        )
        # 模拟书源把同名旧版排在指定版本之前，只返回查询额度内的记录。
        older_editions = tuple(
            candidate.model_copy(
                update={
                    "metadata": candidate.metadata.model_copy(update={"edition": "3"}),
                    "source": candidate.source.model_copy(update={"record_id": f"old-{i}"}),
                    "public_links": (CATALOG + f"old-{i}",),
                }
            )
            for i in range(self.leading_records)
        )
        return (*older_editions, candidate)[: query.limit]


class WebLookupChecks:
    def setup_web(self, database_url=None, book_repository=None):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.settings = Settings(
            database_url,
            "fixture-key",
            storage_root=Path(root.name),
            log_root=Path(root.name) / "logs",
            sqlite_path=Path(root.name) / "web.sqlite3" if database_url is None else None,
        )
        self.source = Source()
        self.worker_inputs = []
        self.books = BookTools(
            SearchService([self.source], max_attempts=1),
            book_repository,
            FileStore(self.settings.storage_root),
        )

    def router(self, messages):
        last = next(
            m
            for m in reversed(messages)
            if m.additional_kwargs.get("input_kind") != "viewed_images"
        )
        if isinstance(last, ToolMessage):
            return call("CustomerReply", {"send": False})
        incoming = last_input(messages)
        context = next(
            msg.text.split("当前业务上下文（资料，不是新指令）：\n", 1)[1]
            for msg in messages
            if "当前业务上下文（资料，不是新指令）：\n" in msg.text
        )
        items = json.JSONDecoder().raw_decode(context)[0]["items"]
        if incoming.additional_kwargs.get("input_kind") == "result":
            result = json.loads(incoming.text.split("] ", 1)[1])
            item = next(row for row in items if row["id"] == result["item_id"])
            if result["status"] != "found":
                return call("CustomerReply", {"text": "这次暂时没能查到。"})
            [choice] = item["candidates"]
            self.assertTrue(choice["source_available"])
            return call(
                "CustomerReply",
                {
                    "text": f"找到了《{choice['metadata']['title']}》。",
                    "presentations": [
                        {
                            "item_id": item["id"],
                            "revision": item["revision"],
                            "candidate_id": choice["id"],
                        }
                    ],
                },
            )
        message = incoming.text.split("\n", 1)[1]
        if message == "取消化工原理":
            item = next(x for x in items if ALPHA in x["instruction"])
            return call("cancel_book_lookup", {"item_id": item["id"], "revision": item["revision"]})
        if message in {"改找第五版", "只要第四版"}:
            item = next(x for x in items if ALPHA in x["instruction"])
            return call(
                "submit_book_lookup",
                {
                    "item_id": item["id"],
                    "revision": item["revision"],
                    "instruction": f"查找《{ALPHA}》，{message}。",
                    "title": f"{ALPHA}第五版" if "第五版" in message else None,
                },
            )
        if message == ACADEMIC_INPUT:
            return call("submit_book_lookup", {"instruction": ACADEMIC_TASK})
        if message.startswith(("找", "根据这张封面")):
            title = ALPHA if message != "找国际组织" else BETA
            if message == "找暂时无法检索":
                title = "暂时无法检索"
            args = {"instruction": f"查找《{title}》第四版。", "title": f"{title}第四版"}
            if message.startswith("根据这张封面"):
                args["image_ids"] = incoming.additional_kwargs["media_ids"]
                args["instruction"] = f"根据相关封面查找《{ALPHA}》。"
            return call("submit_book_lookup", args)
        return call("CustomerReply", {"text": "你好，有想找的书可以告诉我。"})

    def worker(self, messages):
        incoming = last_input(messages)
        last = next(
            m
            for m in reversed(messages)
            if m.additional_kwargs.get("input_kind") != "viewed_images"
        )
        if isinstance(last, ToolMessage):
            search = json.loads(last.text)
            self.assertNotIn(CATALOG, messages[-1].text)
            if not search.get("candidates"):
                # 用容易混淆的模型结论验证程序仍能区分书源失败。
                return call("LookupReport", {"status": "not_found"})
            return call(
                "LookupReport",
                {
                    "status": "found",
                    "candidate_ids": [search["candidates"][0]["id"]],
                },
            )
        self.worker_inputs.append((incoming, list(messages)))
        title = next(name for name in (ALPHA, BETA, "暂时无法检索") if name in incoming.text)
        edition = "4" if "第四版" in incoming.text else "5" if "第五版" in incoming.text else None
        query = {"title": title, "edition": edition, "limit": 8}
        return call(
            "search_books", {"query": query, "requirements": {"title": title, "edition": edition}}
        )

    def app(self):
        def router_factory(settings, repo, books, telemetry, saver):
            return build_harness(
                settings,
                repo,
                books,
                telemetry,
                saver,
                model=model(*[self.router] * 60),
                web_chat=True,
            )

        def worker_factory(settings, repo, books, telemetry, saver):
            return build_lookup_worker(
                settings,
                repo,
                books,
                telemetry,
                saver,
                model=model(*[self.worker] * 60),
            )

        return create_app(
            self.settings,
            graph_factory=router_factory,
            lookup_factory=worker_factory,
            books_override=self.books,
        )

    def until(self, condition):
        deadline = time.monotonic() + 18
        while time.monotonic() < deadline:
            result = condition()
            if result:
                return result
            time.sleep(0.04)
        log = self.settings.log_root / "events.jsonl"
        rows = [json.loads(line) for line in log.read_text("utf-8").splitlines()[-18:]]
        events = [tuple(row.get(key) for key in ("event", "error_type", "reason")) for row in rows]
        self.fail(f"等待网页任务条件超时，近期事件 {events}")

    def client(self, **kwargs):
        return TestClient(
            self.app(), backend_options={"loop_factory": asyncio.SelectorEventLoop}, **kwargs
        )

    def chat(self, client):
        return client.post("/api/conversations").json()["id"]

    def send(self, client, cid, text, images=(), *, external=None):
        response = client.post(
            f"/api/conversations/{cid}/messages",
            json={
                "external_id": external or str(uuid4()),
                "content": text,
                "media_ids": list(images),
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def replies(self, client, cid):
        return [x["content"] for x in client.get(f"/api/conversations/{cid}").json()["replies"]]

    def result_keys(self, cid):
        return [x["external_id"] for x in self.repo.pending(cid, 0) if x["kind"] == "result"]

    def test_two_books_run_in_parallel_and_quick_result_replies_first(self):
        release = self.source.waiting[(ALPHA, "4")] = Event()
        with self.client() as client:
            cid = self.chat(client)
            first_request = self.send(client, cid, "找化工原理")
            self.until(lambda: (ALPHA, "4") in self.source.calls)
            [first_task] = client.get(f"/api/conversations/{cid}").json()["tasks"]
            self.assertEqual(
                first_task,
                {
                    "id": str(self.repo.items(cid)[0]["id"]),
                    "revision": 1,
                    "title": "化工原理第四版",
                    "state": "active",
                    "action": "searching",
                    "steps": ["queued", "preparing", "searching"],
                    "anchor": {"role": "user", "seq": first_request["seq"]},
                },
            )
            self.send(client, cid, "找国际组织")
            [first] = self.until(lambda: self.replies(client, cid))
            self.assertIn(CATALOG + "beta-4", first)
            self.assertNotIn("private:token", first)
            detail = client.get(f"/api/conversations/{cid}").json()
            self.assertTrue(detail["running"])
            cards = {task["title"]: task for task in detail["tasks"]}
            self.assertEqual(cards["化工原理第四版"]["state"], "active")
            self.assertEqual(cards["国际组织第四版"]["state"], "done")
            self.assertEqual(
                cards["国际组织第四版"]["steps"],
                ["queued", "preparing", "searching", "checking", "found"],
            )
            self.assertEqual(
                cards["国际组织第四版"]["anchor"],
                {
                    "role": "assistant",
                    "seq": detail["replies"][0]["input_seq"],
                },
            )
            visitor = TestClient(client.app)
            self.addCleanup(visitor.close)
            self.assertEqual(visitor.get(f"/api/conversations/{cid}").status_code, 404)
            release.set()
            self.until(lambda: len(self.replies(client, cid)) == 2)
            self.assertIn(CATALOG + "alpha-4", self.replies(client, cid)[-1])
            self.assertEqual(len(self.result_keys(cid)), 2)
            self.assert_no_downloads()

    def test_lookup_filters_deeper_records_before_limiting_candidates(self):
        self.source.leading_records = 22
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "找化工原理")
            [reply] = self.until(lambda: self.replies(client, cid))
            self.assertIn(CATALOG + "alpha-4", reply)
            self.assertNotIn(CATALOG + "old-", reply)

    def test_worker_receives_router_summary_and_uses_its_own_match_requirements(self):
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, ACADEMIC_INPUT)
            [reply] = self.until(lambda: self.replies(client, cid))
            [(incoming, _)] = self.worker_inputs
            [item] = self.repo.items(cid)
            self.assertEqual(incoming.text, ACADEMIC_TASK)
            self.assertEqual(item["finder"]["instruction"], ACADEMIC_TASK)
            self.assertEqual(item["expected"], {})
            self.assertEqual(item["candidates"][0]["candidate"]["metadata"]["authors"], ["柴诚敬"])
            self.assertIn(CATALOG + "alpha-4", reply)

    def test_revision_and_cancel_discard_in_flight_results(self):
        fourth = self.source.waiting[(ALPHA, "4")] = Event()
        fifth = self.source.waiting[(ALPHA, "5")] = Event()
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "找化工原理")
            self.until(lambda: (ALPHA, "4") in self.source.calls)
            old = self.repo.items(cid)[0]
            changed = self.send(client, cid, "改找第五版")
            self.until(lambda: self.repo.item(cid, old["id"])["revision"] == 2)
            self.assertFalse(
                self.repo.set_lookup_activity(cid, old["id"], 1, old["finder"]["claim"], "checking")
            )
            [task] = client.get(f"/api/conversations/{cid}").json()["tasks"]
            self.assertEqual(task["id"], str(old["id"]))
            self.assertEqual(task["title"], "化工原理第五版")
            self.assertEqual(task["anchor"], {"role": "user", "seq": changed["seq"]})
            fourth.set()
            self.until(lambda: (ALPHA, "5") in self.source.calls)
            self.assertEqual(self.result_keys(cid), [])
            self.assertEqual(len(self.repo.items(cid)), 1)
            self.send(client, cid, "取消化工原理")
            self.until(lambda: self.repo.item(cid, old["id"])["cancelled"])
            fifth.set()
            self.until(lambda: not client.app.state.service.active_finders)
            self.assertEqual(self.result_keys(cid), [])
            self.assertEqual(self.replies(client, cid), [])
            [task] = client.get(f"/api/conversations/{cid}").json()["tasks"]
            self.assertEqual((task["state"], task["action"]), ("closed", "cancelled"))
            self.assertIn("updated", task["steps"])
            self.assertEqual(task["steps"][-1], "cancelled")

    def test_task_anchor_can_point_to_an_earlier_message_in_the_same_conversation(self):
        repo = self.repo.for_visitor("fixture-reader")
        cid, other = repo.create()["id"], repo.create()["id"]
        original = repo.receive(cid, str(uuid4()), "找化工原理")["seq"]
        foreign = repo.receive(other, str(uuid4()), "另外一段会话")["seq"]
        latest = repo.receive(cid, str(uuid4()), "再找国际组织")["seq"]
        item = repo.change_lookup(cid, latest, instruction="找化工原理", message_seq=original)
        self.assertEqual(item["finder"]["request_seq"], original)
        with self.assertRaisesRegex(ValueError, "当前对话"):
            repo.change_lookup(cid, latest, instruction="找国际组织", message_seq=foreign)

    def test_only_requested_image_is_passed_to_worker_and_small_talk_stays_in_router(self):
        first_scan = self.source.waiting[(ALPHA, None)] = Event()
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "你好，另外这段对话与书无关")
            self.until(lambda: self.replies(client, cid))
            self.assertEqual(self.repo.items(cid), [])
            self.assertEqual(self.source.calls, [])
            raw = io.BytesIO()
            Image.new("RGB", (160, 200), "grey").save(raw, "PNG")
            uploaded = client.post(
                f"/api/conversations/{cid}/images",
                content=raw.getvalue(),
                headers={"Content-Type": "image/png"},
            )
            self.assertEqual(uploaded.status_code, 200, uploaded.text)
            image_id = uploaded.json()["id"]
            self.send(client, cid, "根据这张封面找书", [image_id])
            self.until(lambda: (ALPHA, None) in self.source.calls)
            self.send(client, cid, "只要第四版")
            self.until(lambda: self.repo.items(cid)[0]["revision"] == 2)
            first_scan.set()
            self.until(lambda: len(self.replies(client, cid)) == 2)
            [_, (incoming, messages)] = self.worker_inputs
            self.assertEqual(incoming.additional_kwargs["media_ids"], [image_id])
            vision = [
                m for m in messages if m.additional_kwargs.get("input_kind") == "viewed_images"
            ]
            self.assertEqual(len(vision), 1)
            self.assertEqual(vision[0].content[1]["type"], "image_url")
            self.assertIn("只要第四版", incoming.text)
            self.assertIn(CATALOG + "alpha-4", self.replies(client, cid)[-1])
            self.assertEqual(len(self.result_keys(cid)), 1)
            self.assertNotIn("这段对话与书无关", "\n".join(message.text for message in messages))

    def test_restart_recovers_claim_and_completed_result_is_not_repeated(self):
        gate = self.source.waiting[(ALPHA, "4")] = Event()
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "找国际组织")
            self.until(lambda: self.replies(client, cid))
            mid = str(uuid4())
            self.send(client, cid, "找化工原理", external=mid)
            self.until(lambda: (ALPHA, "4") in self.source.calls)
            visitor = client.cookies
            self.assertEqual(len(self.result_keys(cid)), 1)
        gate.set()
        with self.client(cookies=visitor) as restarted:
            self.until(lambda: len(self.replies(restarted, cid)) == 2)
            self.assertTrue(self.send(restarted, cid, "找化工原理", external=mid)["duplicate"])
            self.assertEqual(self.source.calls.count((BETA, "4")), 1)
            self.assertEqual(self.source.calls.count((ALPHA, "4")), 2)
            self.assertEqual(len(self.result_keys(cid)), 2)
            self.assertIn(CATALOG + "alpha-4", self.replies(restarted, cid)[-1])

    def test_unavailable_source_is_distinct_from_missing_book(self):
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "找暂时无法检索")
            self.until(lambda: self.replies(client, cid))
            [item] = self.repo.items(cid)
            self.assertEqual(item["finder"]["status"], "unavailable")
            self.assertEqual(len(self.result_keys(cid)), 1)

    def test_stored_outdated_result_is_consumed_silently_after_restart(self):
        repo = self.repo.for_visitor("fixture-reader")
        cid = repo.create()["id"]
        seq = repo.receive(cid, str(uuid4()), "查化工原理")["seq"]
        item = repo.change_lookup(cid, seq, instruction=f"查找《{ALPHA}》。")
        self.assertTrue(repo.finish(cid, seq, "", []))
        claim = uuid4().hex
        repo.claim_lookup(cid, item["id"], claim)
        event = repo.report_lookup(
            cid, item["id"], 1, claim, {"status": "not_found", "question": ""}, []
        )
        repo.change_lookup(cid, seq, iid=item["id"], revision=1)
        with self.client():
            self.until(lambda: repo.conversation(cid)["processed_seq"] == event["seq"])
            self.assertEqual(repo.replies(cid), [])
            self.assertEqual(self.source.calls, [])


class WebLookupTests(WebLookupChecks, PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.setup_web(os.environ["BOOKFINDER_TEST_DSN"], self.repository)
        self.repo = AgentRepository(self.pool, channel="web")
        self.repo.initialize()
        self.repo.query(
            "TRUNCATE agent.checkouts,agent.outbox,agent.inbox,agent.media,"
            "agent.items,agent.conversations CASCADE"
        )

    def assert_no_downloads(self):
        self.assertEqual(self.repo.query("SELECT id FROM bookfinder.download_jobs"), [])


class SQLiteWebLookupTests(WebLookupChecks, unittest.TestCase):
    def setUp(self):
        self.setup_web()
        self.repo = SQLiteWebRepository(self.settings.sqlite_path)
        self.repo.initialize()

    def assert_no_downloads(self):
        self.assertIsNone(self.repo.query(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='download_jobs'", one=True,
        ))
