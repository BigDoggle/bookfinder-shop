"""通过真实网页 HTTP 入口、Deep Agents 及两种存储验证 Router/Worker。"""

import asyncio
import io
import json
import time
import unittest
from datetime import datetime
from threading import Event
from uuid import uuid4

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from PIL import Image
from sqlite_fixture import sqlite_settings
from test_agent import model, tool_call

from bookfinder_shop.agent.harness import build_harness
from bookfinder_shop.agent.lookup import build_worker
from bookfinder_shop.agent.sqlite_repository import SQLiteWebRepository
from bookfinder_shop.agent.tools import search_entry, web_candidates, web_item
from bookfinder_shop.agent.web import WEB_WORKSPACE_ID, create_app
from bookfinder_shop.agent.web_research import source_ref
from bookfinder_shop.books.models import BookfinderError, Candidate, ErrorCode, SourceRef, ToolError
from bookfinder_shop.books.search import SearchService
from bookfinder_shop.books.tools import BookTools

ALPHA, BETA = "化工原理", "国际组织"
CATALOG = "https://catalog.example/book/"
ACADEMIC_INPUT = "帮我找天津大学的化工原理第四版，上下册 PDF。"
ACADEMIC_TASK = "查找天津大学编写的《化工原理》第四版，优先提供上下册的 PDF 来源。"
LAW_TITLE = "National Security and International Economic Law: Restoring Balance"
LAW_ISBN = "9781009649124"
LAW_PUBLISHER = "Cambridge University Press"
TRAVEL_PLAN = "## 杭州两天行程\n\n1. **第一天**沿西湖散步。\n2. **第二天**安排博物馆。"


def call(name, args):
    return tool_call(name, args, uuid4().hex)


def last_input(messages):
    # 替身按真实收件序号辨认业务输入。重启时额外的恢复提示没有序号，也不是用户新消息。
    return next(
        message
        for message in reversed(messages)
        if isinstance(message, HumanMessage) and "input_seq" in message.additional_kwargs
    )


class Source:
    name = "zlibrary"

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
            source=SourceRef(provider=self.name, adapter="zlibrary_eapi", record_id=record_id),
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


class SQLiteWebLookupTests(unittest.TestCase):
    def setUp(self):
        self.settings = sqlite_settings(self)
        self.repo = SQLiteWebRepository(self.settings.sqlite_path)
        self.repo.initialize()
        self.source = Source()
        self.worker_inputs = []
        self.general_inputs = []
        self.books = BookTools(
            SearchService([self.source], max_attempts=1),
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
            ref = {"item_id": item["id"], "revision": item["revision"]}
            if result["status"] in {"completed", "need_input"}:
                return call("CustomerReply", {"text": result["answer"], "task_results": [ref]})
            if result["status"] != "found":
                return call("CustomerReply", {"text": "这次暂时没能查到。", "task_results": [ref]})
            [choice] = item["candidates"]
            self.assertTrue(choice["url"].startswith(CATALOG))
            return call(
                "CustomerReply",
                {
                    "text": f"找到了[《{choice['metadata']['title']}》](<{choice['url']}>)。",
                    "task_results": [ref],
                },
            )
        message = incoming.text.split("\n", 1)[1]
        if message.startswith("请润色："):
            return call(
                "submit_task",
                {
                    "title": "润色文字",
                    "instruction": "润色关联的用户原文。",
                    "message_seqs": [incoming.additional_kwargs["input_seq"]],
                },
            )
        if message in {"帮我制定旅游规划", "帮我制定杭州两天旅游规划", "去杭州，两天"}:
            args = {
                "title": "旅游规划",
                "instruction": message,
                "message_seqs": [incoming.additional_kwargs["input_seq"]],
            }
            if message == "去杭州，两天":
                item = next(x for x in items if x["title"] == "旅游规划")
                args.update(item_id=item["id"], revision=item["revision"])
            return call("submit_task", args)
        if message == "取消化工原理":
            item = next(x for x in items if ALPHA in x["instruction"])
            return call("cancel_task", {"item_id": item["id"], "revision": item["revision"]})
        if message in {"改找第五版", "只要第四版", "书只要下册"}:
            item = next(x for x in items if ALPHA in x["instruction"])
            return call(
                "submit_task",
                {
                    "item_id": item["id"],
                    "revision": item["revision"],
                    "instruction": f"查找《{ALPHA}》第四版，只要下册。"
                    if message == "书只要下册"
                    else f"查找《{ALPHA}》，{message}。",
                    "title": f"{ALPHA}第五版" if "第五版" in message else None,
                },
            )
        if message == ACADEMIC_INPUT:
            return call("submit_task", {"instruction": ACADEMIC_TASK, "book_link_only": True})
        if message == f"找{LAW_TITLE}":
            return call(
                "submit_task",
                {"instruction": message, "title": "找国际经济法书目", "book_link_only": True},
            )
        if message.startswith(("找", "根据这张封面", "根据这组封面")):
            title = ALPHA if message != "找国际组织" else BETA
            if message == "找暂时无法检索":
                title = "暂时无法检索"
            args = {
                "instruction": f"查找《{title}》第四版。",
                "title": f"{title}第四版",
                "book_link_only": True,
            }
            if message.startswith(("根据这张封面", "根据这组封面")):
                args["image_ids"] = incoming.additional_kwargs["media_ids"]
                args["instruction"] = f"根据相关封面查找《{ALPHA}》。"
            return call("submit_task", args)
        return call("CustomerReply", {"text": "你好，有想找的书可以告诉我。"})

    def worker(self, messages):
        incoming = last_input(messages)
        title = next(name for name in (ALPHA, BETA, "暂时无法检索") if name in incoming.text)
        edition = "4" if "第四版" in incoming.text else "5" if "第五版" in incoming.text else None
        last = next(
            m
            for m in reversed(messages)
            if m.additional_kwargs.get("input_kind") != "viewed_images"
        )
        if isinstance(last, ToolMessage):
            search = json.loads(last.text)
            self.assertNotIn("private:token", messages[-1].text)
            # 模拟 Worker 根据本轮要求核对书目，不依赖工具替它选出第一条。
            chosen = next(
                (
                    choice
                    for choice in search.get("candidates", ())
                    if choice["url"]
                    and choice["metadata"]["title"] == title
                    and (edition is None or choice["metadata"]["edition"] == edition)
                ),
                None,
            )
            if chosen is None:
                # 用容易混淆的模型结论验证程序仍能区分书源失败。
                return call(
                    "WorkerReport", {"status": "not_found", "answer": "本轮没有找到匹配条目。"}
                )
            return call(
                "WorkerReport",
                {
                    "status": "found",
                    "answer": "已核对本轮检索返回的书目。",
                    "progress": "已核对所需版次",
                    "candidate_ids": [chosen["id"]],
                },
            )
        self.worker_inputs.append((incoming, list(messages)))
        query = {"title": title, "edition": edition, "limit": 8}
        return call(
            "search_books",
            {
                "query": query,
                "requirements": {"title": title, "edition": edition},
                "progress": f"按书名查询《{title}》",
            },
        )

    def general_worker(self, messages):
        message = last_input(messages)
        self.general_inputs.append(message.text)
        if "润色关联的用户原文" in message.text:
            text = message.text.split("请润色：", 1)[1]
            return call("WorkerReport", {"status": "completed", "answer": f"润色结果：{text}"})
        if "杭州" not in message.text:
            return call("WorkerReport", {"status": "need_input", "answer": "去哪里，计划玩几天？"})
        return call("WorkerReport", {"status": "completed", "answer": TRAVEL_PLAN})

    def app(self):
        def router_factory(settings, repo, books, telemetry, saver):
            return build_harness(
                settings,
                repo,
                books,
                telemetry,
                saver,
                model=model(*[self.router] * 60),
            )

        def worker_factory(settings, repo, books, telemetry, saver):
            def execute(messages):
                instruction = last_input(messages).text
                if any(
                    name in instruction
                    for name in (ALPHA, BETA, LAW_TITLE, "暂时无法检索", "高等数学")
                ):
                    return self.worker(messages)
                return self.general_worker(messages)

            return build_worker(
                settings,
                repo,
                books,
                telemetry,
                saver,
                model=model(*[execute] * 100),
                research=getattr(self, "research", None),
            )

        return create_app(
            self.settings,
            graph_factory=router_factory,
            worker_factory=worker_factory,
            title_model_factory=None,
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

    def test_worker_can_use_linkless_catalog_metadata_to_ask_about_edition(self):
        async def lookup(query):
            return [
                Candidate(
                    metadata={
                        "title": "高等数学",
                        "edition": edition,
                        "authors": ["同济大学数学系"],
                    },
                    source=SourceRef(provider="libgen", adapter="libgen_mcp", record_id=edition),
                )
                for edition in ("6", "7")
            ]

        self.source.search = lookup
        question = "查到了同济教材的第六版和第七版，你要哪一版？"

        def worker(messages):
            if isinstance(messages[-1], ToolMessage):
                result = json.loads(messages[-1].text)
                self.assertEqual(
                    [(c["metadata"]["edition"], c["url"]) for c in result["candidates"]],
                    [("6", None), ("7", None)],
                )
                return call("WorkerReport", {"status": "need_input", "answer": question})
            return call("search_books", {"query": {"title": "高等数学"}})

        self.worker = worker
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "找高等数学")
            self.until(lambda: self.replies(client, cid))
            self.assertEqual(self.replies(client, cid)[-1], question)
            self.assertFalse(self.repo.items(cid)[0]["candidates"])

    def test_worker_sees_pdf_sizes_without_exposing_other_source_hints(self):
        # 同一著作可能有多个 PDF，文件大小有助于核对用户看到的那一条。
        cid = uuid4()
        entries = [
            search_entry(
                cid,
                Candidate(
                    metadata={"title": "The Economic Weapon", "format": "pdf"},
                    source=SourceRef(
                        provider="zlibrary",
                        adapter="zlibrary_eapi",
                        record_id=str(index),
                        hints={"size_bytes": size, "record_hash": "internal"},
                    ),
                    public_links=(CATALOG + str(index),),
                ),
            )
            for index, size in enumerate((7025082, 8513476, None))
        ]
        candidates = web_candidates(entries)
        self.assertEqual(
            [book["metadata"].get("file_size") for book in candidates],
            ["6.70 MiB (7025082 B)", "8.12 MiB (8513476 B)", None],
        )
        self.assertNotIn("internal", json.dumps(candidates))
        self.assertNotIn("file_size", entries[0]["candidate"]["metadata"])

    def test_worker_reviews_typo_against_attached_user_input_before_link_is_published(self):
        def worker(messages):
            if isinstance(messages[-1], ToolMessage):
                result = json.loads(messages[-1].text)
                [book] = result["candidates"]
                self.assertEqual(book["metadata"]["title"], "化工原理")
                self.assertEqual(book["metadata"]["authors"], ["柴诚敬"])
                self.assertEqual(book["metadata"]["edition"], "4")
                return call(
                    "WorkerReport",
                    {
                        "status": "found",
                        "answer": "原话里的化工园理有一处错字，已核对是柴诚敬的第四版。",
                        "candidate_ids": [book["id"]],
                    },
                )
            self.assertIn("找化工园理，柴诚敬，第四版", last_input(messages).text)
            return call(
                "search_books",
                {
                    "query": {"title": "化工原理", "edition": "4"},
                    "requirements": {"title": "化工园理", "authors": ["柴诚敬"], "edition": "4"},
                },
            )

        self.worker = worker
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "找化工园理，柴诚敬，第四版")
            self.until(lambda: self.replies(client, cid))
            [item] = self.repo.items(cid)
            [choice] = item["candidates"]
            self.assertEqual(choice["candidate"]["metadata"]["title"], ALPHA)
            self.assertIn(CATALOG + "alpha-4", self.replies(client, cid)[-1])

    def test_book_link_worker_can_confirm_a_candidate_on_the_publisher_website(self):
        book_url = CATALOG + "law"
        publisher_url = "https://publisher.example/books/national-security-and-economic-law"
        looked_up = []

        async def lookup(query):
            self.assertEqual(query.title, LAW_TITLE)
            return [
                Candidate(
                    metadata={"title": LAW_TITLE, "authors": ["Olga Hrynkiv"], "format": "pdf"},
                    source=SourceRef(provider="zlibrary", adapter="zlibrary_eapi", record_id="law"),
                    public_links=(book_url,),
                )
            ]

        class Research:
            async def search(self, query):
                looked_up.append(("search", query))
                src = {"url": publisher_url, "title": LAW_TITLE, "level": "snippet"}
                return {"results": [src]}, [src]

            async def read(self, requested):
                looked_up.append(("read", requested))
                src = {"url": requested, "title": LAW_TITLE, "level": "page"}
                return {
                    **src,
                    "content": f"Olga Hrynkiv，出版社 {LAW_PUBLISHER}，ISBN {LAW_ISBN}",
                }, [src]

        self.source.search = lookup
        self.research = Research()

        def worker(messages):
            last = messages[-1]
            if isinstance(last, ToolMessage) and last.name == "read_page":
                evidence = json.loads(last.text)
                self.assertIn(LAW_ISBN, evidence["content"])
                search = next(
                    m
                    for m in reversed(messages)
                    if isinstance(m, ToolMessage) and m.name == "search_books"
                )
                [book] = json.loads(search.text)["candidates"]
                return call(
                    "WorkerReport",
                    {
                        "status": "found",
                        "answer": f"核对作者和出版信息后，确认这本是 [书目入口](<{book_url}>)。",
                        "candidate_ids": [book["id"]],
                        "sources": [
                            {
                                "ref": source_ref(publisher_url),
                                "note": f"出版社列明 ISBN {LAW_ISBN}",
                            }
                        ],
                    },
                )
            if isinstance(last, ToolMessage) and last.name == "search_web":
                [page] = json.loads(last.text)["results"]
                return call("read_page", {"url": page["url"]})
            if isinstance(last, ToolMessage) and last.name == "search_books":
                [book] = json.loads(last.text)["candidates"]
                self.assertEqual(book["metadata"]["title"], LAW_TITLE)
                self.assertEqual(book["url"], book_url)
                return call("search_web", {"query": LAW_TITLE})
            return call(
                "search_books",
                {
                    "query": {"title": LAW_TITLE, "format": "pdf"},
                    # 复现已保存的线上错误参数，出版社字段不能排除这本书。
                    "requirements": {
                        "title": LAW_TITLE,
                        "authors": ["Olga Hrynkiv"],
                        "institution": LAW_PUBLISHER,
                    },
                },
            )

        self.worker = worker
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, f"找{LAW_TITLE}")
            [reply] = self.until(lambda: self.replies(client, cid))
            self.assertIn(book_url, reply)
            self.assertIn(LAW_TITLE, reply)
            self.assertEqual(looked_up, [("search", LAW_TITLE), ("read", publisher_url)])
            [item] = self.repo.items(cid)
            self.assertTrue(item["finder"]["book_link_only"])
            self.assertEqual(item["finder"]["sources"][0]["level"], "page")

    def test_throttled_catalog_keeps_publisher_in_first_worker_report(self):
        publisher = "https://publisher.example/books/fourth"
        answer = f"只有[出版社书目]({publisher})，未确认全文。"
        steps = []
        original_router = self.router

        async def limited(query):
            raise BookfinderError(
                ToolError(code=ErrorCode.RATE_LIMIT, message="稍后再试", retry_after_seconds=70)
            )

        class Research:
            async def search(self, query):
                src = {"url": publisher, "title": ALPHA, "level": "snippet"}
                return {"results": [src]}, [src]

        def worker(messages):
            last = messages[-1]
            if isinstance(last, ToolMessage) and last.name == "search_books":
                data = json.loads(last.text)
                self.assertEqual(data["errors"], {"zlibrary": "RATE_LIMIT"})
                self.assertEqual(data["retry_after_seconds"], {"zlibrary": 70})
                steps.append("search_web")
                return call("search_web", {"query": ALPHA})
            if isinstance(last, ToolMessage) and last.name == "search_web":
                # 只有网页证据，一条旁证被改写，其他可选字段也故意填错。
                steps.append("report")
                return call(
                    "WorkerReport",
                    {
                        "status": "found",
                        "answer": answer + f" [旁证]({publisher}/typo)",
                        "candidate_ids": ["wrong-id", 1],
                        "sources": [{"ref": "wrong-ref"}, None],
                        "progress": None,
                    },
                )
            steps.append("search_books")
            return call("search_books", {"query": {"title": ALPHA}})

        def router(messages):
            incoming = last_input(messages)
            if incoming.additional_kwargs.get("input_kind") != "result":
                return original_router(messages)
            result = json.loads(incoming.text.split("] ", 1)[1])
            self.assertEqual(result["status"], "found")
            self.assertIn(answer, result["answer"])
            self.assertNotIn("/typo", result["answer"])
            ref = {k: result[k] for k in ("item_id", "revision")}
            return call("CustomerReply", {"text": answer, "task_results": [ref]})

        self.source.search = limited
        self.research = Research()
        self.worker = worker
        self.router = router
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "找化工原理")
            self.assertEqual(self.until(lambda: self.replies(client, cid)), [answer])
            self.assertEqual(steps, ["search_books", "search_web", "report"])
            [item] = self.repo.items(cid)
            self.assertEqual(item["candidates"], [])
            self.assertEqual(item["finder"]["sources"][0]["url"], publisher)

    def test_router_text_is_delivered_as_written_with_or_without_a_link(self):
        original_router = self.router

        def router(messages):
            incoming = last_input(messages)
            if incoming.additional_kwargs.get("input_kind") == "result":
                event = json.loads(incoming.text.split("] ", 1)[1])
                ref = {"item_id": event["item_id"], "revision": event["revision"]}
                return call("CustomerReply", {"text": sentence, "task_results": [ref]})
            return original_router(messages)

        self.router = router
        with self.client() as client:
            for sentence in (
                "已经找到了。你只需要上册吗？",
                "可以参考[出版社书目](https://publisher.example/calc)（这里有目录）。",
                f"这本找到了，[查看书目](<{CATALOG}alpha-4>)。",
            ):
                with self.subTest(sentence=sentence):
                    cid = self.chat(client)
                    self.send(client, cid, "找化工原理")
                    self.until(lambda cid=cid: self.replies(client, cid))
                    [reply] = client.get(f"/api/conversations/{cid}").json()["replies"]
                    self.assertEqual(reply["content"], sentence)
                    self.assertNotIn("source_links", reply)
                    [card] = client.get(f"/api/conversations/{cid}").json()["tasks"]
                    self.assertEqual(card["anchor"]["role"], "assistant")

    def test_unavailable_textbook_report_reaches_router_and_router_question_reaches_user(self):
        request = "你找一下高等数学的教材。"
        report = "目前没有可以确认的条目。\n\n用户没指定教材。可以问是学校指定用书，还是任选一本。"
        question = "你们学校有指定教材吗，还是想找一本适合自学的？"
        seen = []

        def router(messages):
            incoming = last_input(messages)
            if incoming.additional_kwargs.get("input_kind") == "result":
                event = json.loads(incoming.text.split("] ", 1)[1])
                seen.append((event["status"], event["answer"]))
                ref = {k: event[k] for k in ("item_id", "revision")}
                return call("CustomerReply", {"text": question, "task_results": [ref]})
            if isinstance(messages[-1], ToolMessage):
                return call("CustomerReply", {"send": False})
            return call("submit_task", {"instruction": request, "book_link_only": True})

        self.router = router
        self.worker = lambda messages: call(
            "WorkerReport", {"status": "unavailable", "answer": report}
        )
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, request)
            self.until(lambda: self.replies(client, cid))
            self.assertEqual(seen, [("unavailable", report)])
            self.assertEqual(self.replies(client, cid), [question])

    def test_router_can_acknowledge_slow_task_or_stay_silent_before_result(self):
        original_router = self.router
        acknowledgement = "我先帮你查一下第四版，找到后把入口发给你。"
        result = f"找到了[《{ALPHA}》](<{CATALOG}alpha-4>)。"

        def router(messages):
            last = messages[-1]
            if isinstance(last, ToolMessage) and last.name == "submit_task":
                dispatch = json.loads(last.text)
                self.assertNotIn("send=false", dispatch.get("next_action", ""))
                task = dispatch["item"]
                return call(
                    "CustomerReply",
                    {
                        "text": acknowledgement,
                        "send": send_acknowledgement,
                        "task_results": [{"item_id": task["id"], "revision": task["revision"]}],
                    },
                )
            return original_router(messages)

        self.router = router
        with self.client() as client:
            for send_acknowledgement in (True, False):
                with self.subTest(sends=send_acknowledgement):
                    release = self.source.waiting[(ALPHA, "4")] = Event()
                    self.addCleanup(release.set)
                    cid = self.chat(client)
                    sent = self.send(client, cid, "找化工原理")
                    self.until(
                        lambda cid=cid, seq=sent["seq"]: (
                            self.repo.conversation(cid)["processed_seq"] == seq
                        )
                    )
                    detail = client.get(f"/api/conversations/{cid}").json()
                    [task] = detail["tasks"]
                    self.assertEqual(task["state"], "active")
                    self.assertEqual(task["anchor"], {"role": "user", "seq": sent["seq"]})
                    early_replies = [acknowledgement] if send_acknowledgement else []
                    self.assertEqual(
                        [reply["content"] for reply in detail["replies"]], early_replies
                    )
                    self.assertEqual(self.repo.conversation(cid)["failure_count"], 0)
                    self.assertEqual(self.result_keys(cid), [])

                    release.set()
                    self.until(lambda cid=cid: result in self.replies(client, cid))
                    self.assertEqual(self.replies(client, cid), [*early_replies, result])
                    self.assertEqual(len(self.result_keys(cid)), 1)

    def test_short_answer_stays_in_router_while_general_and_book_tasks_can_overlap(self):
        release = self.source.waiting[(ALPHA, "4")] = Event()
        self.addCleanup(release.set)
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "你好")
            self.until(lambda: self.replies(client, cid))
            initial = client.get(f"/api/conversations/{cid}").json()
            self.assertEqual(initial["tasks"], [])
            for payload, stored in [
                (initial["messages"][0], self.repo.history(cid)[0]),
                (initial["replies"][0], self.repo.replies(cid)[0]),
            ]:
                self.assertEqual(
                    datetime.fromisoformat(payload["created_at"]), stored["created_at"]
                )
            self.send(client, cid, "找化工原理")
            self.until(lambda: (ALPHA, "4") in self.source.calls)
            self.send(client, cid, "帮我制定杭州两天旅游规划")
            self.until(lambda: TRAVEL_PLAN in self.replies(client, cid))
            detail = client.get(f"/api/conversations/{cid}").json()
            cards = {task["title"]: task for task in detail["tasks"]}
            self.assertEqual(cards[ALPHA + "第四版"]["state"], "active")
            card = cards["旅游规划"]
            self.assertEqual(card["state"], "done")
            self.assertEqual(card["steps"], ["queued", "preparing", "working", "completed"])
            self.assertEqual(card["anchor"]["role"], "assistant")
            self.assertNotIn(ALPHA, self.general_inputs[0])
            self.assertIn("关联用户原文", self.general_inputs[0])
            release.set()
            self.until(lambda: any(CATALOG in reply for reply in self.replies(client, cid)))
            replies = client.get(f"/api/conversations/{cid}").json()["replies"]
            self.assertIn(CATALOG + "alpha-4", replies[-1]["content"])

    def test_valid_worker_report_with_extra_field_reaches_router_without_retry(self):
        calls = []

        def worker(messages):
            calls.append(last_input(messages).text)
            return call(
                "WorkerReport",
                {"status": "completed", "answer": TRAVEL_PLAN, "answer_extra": "none"},
            )

        self.general_worker = worker
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "帮我制定杭州两天旅游规划")
            self.until(lambda: TRAVEL_PLAN in self.replies(client, cid))
            self.assertEqual(self.replies(client, cid), [TRAVEL_PLAN])
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(self.result_keys(cid)), 1)

    def test_general_worker_requests_details_and_resumes_the_same_task(self):
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "帮我制定旅游规划")
            self.until(lambda: "去哪里，计划玩几天？" in self.replies(client, cid))
            [before] = client.get(f"/api/conversations/{cid}").json()["tasks"]
            self.assertEqual(before["state"], "waiting")
            self.send(client, cid, "去杭州，两天")
            self.until(lambda: TRAVEL_PLAN in self.replies(client, cid))
            [after] = client.get(f"/api/conversations/{cid}").json()["tasks"]
            self.assertEqual(
                (after["id"], after["revision"], after["state"]), (before["id"], 2, "done")
            )

    def test_rejected_draft_is_not_a_delivery_even_after_router_restart(self):
        normal, attempts = self.router, []

        def retrying(messages):
            event = next(
                (
                    m
                    for m in reversed(messages)
                    if m.additional_kwargs.get("input_kind") == "result"
                ),
                None,
            )
            if event is None:
                return normal(messages)
            fact = json.loads(event.text.split("] ", 1)[1])
            ref = {"item_id": fact["item_id"], "revision": fact["revision"]}
            attempts.append([m.text for m in messages if isinstance(m, HumanMessage)])
            if len(attempts) == 1:
                return call(
                    "CustomerReply",
                    {
                        "text": "见 https://libgen.li/file",
                        "task_results": [ref],
                    },
                )
            if len(attempts) == 2:
                return call("CustomerReply", {"text": "找到了。", "task_results": []})
            if len(attempts) == 3:
                return call("CustomerReply", {"text": "上一条已经发过链接了。"})
            return call(
                "CustomerReply", {"text": f"[查看书目](<{CATALOG}alpha-4>)", "task_results": [ref]}
            )

        self.router = retrying
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "找化工原理")
            self.until(lambda: self.repo.conversation(cid)["failure_count"] == 1)
            self.assertEqual(self.replies(client, cid), [])
        self.repo.query("UPDATE agent.conversations SET retry_at=NULL WHERE id=%s", (cid,))
        with self.client() as restarted:
            self.until(lambda: self.replies(restarted, cid))
            [sent] = self.replies(restarted, cid)
            self.assertIn(CATALOG + "alpha-4", sent)
            self.assertNotIn("上一条", sent)
            self.assertNotIn("libgen.li", sent)
            self.assertEqual(len(attempts), 4)
            self.assertTrue(any("恢复未发布的回复" in t for t in attempts[2]))
            [card] = restarted.get(f"/api/conversations/{cid}").json()["tasks"]
            self.assertEqual(card["anchor"]["role"], "assistant")

    def test_general_worker_retries_a_truncated_report_before_publishing(self):
        complete = self.general_worker
        prompts = []

        def truncated_once(messages):
            prompts.append(messages[0].text)
            if len(prompts) == 1:
                return AIMessage(
                    content="未完成的成品", response_metadata={"finish_reason": "length"}
                )
            return complete(messages)

        self.general_worker = truncated_once
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "帮我制定杭州两天旅游规划")
            self.until(lambda: TRAVEL_PLAN in self.replies(client, cid))
            self.assertEqual(self.replies(client, cid), [TRAVEL_PLAN])
            self.assertEqual(len(prompts), 2)
            self.assertIn("上一次输出触及长度上限", prompts[1])
            self.assertEqual(len(self.result_keys(cid)), 1)

    def test_identical_worker_instructions_use_their_own_user_messages(self):
        with self.client() as client:
            cid = self.chat(client)
            for source in ("春天到了。", "秋天到了。"):
                self.send(client, cid, "请润色：" + source)
                self.until(lambda source=source: "润色结果：" + source in self.replies(client, cid))
            self.assertEqual(len(self.repo.items(cid)), 2)
            self.assertIn("春天到了。", self.general_inputs[0])
            self.assertIn("秋天到了。", self.general_inputs[1])

    def test_book_and_travel_share_one_worker_graph_and_only_book_is_revised(self):
        book_gate = self.source.waiting[(ALPHA, "4")] = Event()
        page_gate = Event()
        self.addCleanup(book_gate.set)
        self.addCleanup(page_gate.set)
        url = "https://museum.example/opening"

        class Research:
            async def search(self, query):
                src = {"url": url, "title": "开放公告", "level": "snippet"}
                return {"results": [src]}, [src]

            async def read(self, requested):
                while not page_gate.is_set():
                    await asyncio.sleep(0.01)
                src = {"url": requested, "title": "开放公告", "level": "page"}
                return {**src, "content": "周一闭馆"}, [src]

        self.research = Research()

        def itinerary(messages):
            last = messages[-1]
            if isinstance(last, ToolMessage) and last.name == "read_page":
                return call(
                    "WorkerReport",
                    {
                        "status": "completed",
                        "answer": f"{TRAVEL_PLAN}\n\n[开放公告](<{url}>)",
                        "sources": [{"ref": source_ref(url), "note": "开放公告说明周一闭馆"}],
                    },
                )
            if isinstance(last, ToolMessage) and last.name == "search_web":
                return call("read_page", {"url": url})
            return call("search_web", {"query": "杭州 博物馆 开放公告"})

        self.general_worker = itinerary
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "找化工原理")
            self.until(lambda: self.source.calls)
            [first] = self.repo.items(cid)
            self.send(client, cid, "帮我制定杭州两天旅游规划")

            def detail():
                return client.get(f"/api/conversations/{cid}").json()

            self.until(lambda: any(t["action"] == "reading" for t in detail()["tasks"]))
            self.assertTrue(all(t["state"] == "active" for t in detail()["tasks"]))
            self.assertEqual(self.result_keys(cid), [])
            self.assertEqual(self.replies(client, cid), [])
            self.send(client, cid, "书只要下册")
            self.until(lambda: self.repo.item(cid, first["id"])["revision"] == 2)
            page_gate.set()
            self.until(lambda: any(url in r for r in self.replies(client, cid)))
            self.assertIn(f"{TRAVEL_PLAN}\n\n[开放公告](<{url}>)", self.replies(client, cid))
            book_gate.set()
            self.until(
                lambda: len(self.result_keys(cid)) == 2 and len(self.replies(client, cid)) == 2
            )
            book = self.repo.item(cid, first["id"])
            [travel] = [i for i in self.repo.items(cid) if i["id"] != first["id"]]
            self.assertIn("下册", book["finder"]["instruction"])
            self.assertTrue(book["finder"]["book_link_only"])
            self.assertFalse(travel["finder"]["book_link_only"])
            self.assertEqual((book["revision"], travel["revision"]), (2, 1))
            self.assertEqual(travel["finder"]["sources"][0]["level"], "page")
            self.assertNotIn("sources", web_item(travel))
            self.assertEqual(web_item(travel, include_answer=True)["sources"][0]["url"], url)
            self.assertNotIn(f"lookup:{first['id']}:1", self.result_keys(cid))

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
                    "steps": ["queued", "preparing", "working", "searching"],
                    "path": ["按书名查询《化工原理》"],
                    "caption": "按书名查询《化工原理》",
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
                cards["国际组织第四版"]["path"], ["按书名查询《国际组织》", "已核对所需版次"]
            )
            self.assertEqual(
                cards["国际组织第四版"]["steps"],
                ["queued", "preparing", "working", "searching", "checking", "found"],
            )
            self.assertEqual(
                cards["国际组织第四版"]["anchor"],
                {
                    "role": "assistant",
                    "seq": detail["replies"][0]["input_seq"],
                },
            )
            release.set()
            self.until(lambda: len(self.replies(client, cid)) == 2)
            self.assertIn(CATALOG + "alpha-4", self.replies(client, cid)[-1])
            self.assertEqual(len(self.result_keys(cid)), 2)
            self.assert_no_downloads()

    def test_worker_can_choose_the_correct_version_after_many_older_candidates(self):
        self.source.leading_records = 22
        original_worker = self.worker

        def worker(messages):
            if isinstance(messages[-1], ToolMessage) and messages[-1].name == "search_books":
                result = json.loads(messages[-1].text)
                candidates = result["candidates"]
                if len(self.source.calls) == 1:
                    self.assertEqual(len(candidates), 8)
                    self.assertEqual(result["possibly_more"], ["zlibrary"])
                    return call(
                        "search_books", {"query": {"title": ALPHA, "edition": "4", "limit": 25}}
                    )
                self.assertEqual(result["possibly_more"], [])
                self.assertEqual([c["metadata"]["edition"] for c in candidates], ["3"] * 22 + ["4"])
            return original_worker(messages)

        self.worker = worker
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "找化工原理")
            [reply] = self.until(lambda: self.replies(client, cid))
            self.assertIn(CATALOG + "alpha-4", reply)
            self.assertNotIn(CATALOG + "old-", reply)
            self.assertEqual(len(self.source.calls), 2)

    def test_worker_receives_router_summary_and_uses_the_users_original_request(self):
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, ACADEMIC_INPUT)
            [reply] = self.until(lambda: self.replies(client, cid))
            [(incoming, _)] = self.worker_inputs
            [item] = self.repo.items(cid)
            self.assertTrue(incoming.text.startswith(ACADEMIC_TASK))
            self.assertIn(ACADEMIC_INPUT, incoming.text)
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
        selected = repo.change_lookup(
            cid, latest, instruction="比较两本书", message_seqs=[original, latest]
        )
        self.assertEqual(selected["finder"]["message_seqs"], [original, latest])
        again = repo.change_lookup(
            cid, latest, instruction="比较两本书", message_seqs=[original, latest]
        )
        self.assertEqual(again["id"], selected["id"])
        with self.assertRaisesRegex(ValueError, "当前对话"):
            repo.change_lookup(cid, latest, instruction="比较", message_seqs=[original, foreign])

    def test_only_requested_image_is_passed_to_worker_and_small_talk_stays_in_router(self):
        first_scan = self.source.waiting[(ALPHA, None)] = Event()
        with self.client() as client:
            cid = self.chat(client)
            self.send(client, cid, "你好，另外这段对话与书无关")
            self.until(lambda: self.replies(client, cid))
            self.assertEqual(self.repo.items(cid), [])
            self.assertEqual(self.source.calls, [])
            image_ids = []
            for color in ("grey", "red", "blue", "green"):
                raw = io.BytesIO()
                Image.new("RGB", (160, 200), color).save(raw, "PNG")
                uploaded = client.post(
                    f"/api/conversations/{cid}/images",
                    content=raw.getvalue(),
                    headers={"Content-Type": "image/png"},
                )
                self.assertEqual(uploaded.status_code, 200, uploaded.text)
                image_ids.append(uploaded.json()["id"])
            self.send(client, cid, "根据这组封面找书", image_ids)
            self.until(lambda: (ALPHA, None) in self.source.calls)
            self.send(client, cid, "只要第四版")
            self.until(lambda: self.repo.items(cid)[0]["revision"] == 2)
            first_scan.set()
            self.until(lambda: len(self.replies(client, cid)) == 2)
            [_, (incoming, messages)] = self.worker_inputs
            self.assertEqual(incoming.additional_kwargs["media_ids"], image_ids)
            vision = [
                m for m in messages if m.additional_kwargs.get("input_kind") == "viewed_images"
            ]
            self.assertEqual(len(vision), 1)
            urls = [
                block["image_url"]["url"]
                for block in vision[0].content
                if block["type"] == "image_url"
            ]
            self.assertEqual(len(set(urls)), 4)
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
            self.assertEqual(len(self.result_keys(cid)), 1)
        gate.set()
        with self.client() as restarted:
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
        repo = self.repo.for_visitor(WEB_WORKSPACE_ID)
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

    def assert_no_downloads(self):
        self.assertIsNone(
            self.repo.query(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='download_jobs'",
                one=True,
            )
        )
