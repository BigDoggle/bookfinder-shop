"""直接核对模型 HTTP 载荷、来源证据与跨任务隔离，不需要账户。"""

import json
import unittest
from types import SimpleNamespace
from uuid import uuid4

import httpx
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from bookfinder_shop.agent.harness import build_model
from bookfinder_shop.agent.lookup import WorkerReport, worker_facts
from bookfinder_shop.agent.replies import WebReply
from bookfinder_shop.agent.settings import Settings
from bookfinder_shop.agent.web_research import WebResearch, source_ref, web_url

URL = "https://museum.example/visit"
OTHER = "https://museum.example/events"
TOOL = {"type": "function", "function": {"name": "read_page", "parameters": {"type": "object"}}}


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_reasoning_survives_tool_result_and_later_turn_but_is_never_in_router(self):
        wire = []

        def respond(request):
            wire.append(json.loads(request.content))
            msg = {
                "role": "assistant",
                "content": None,
                "reasoning_content": "private-test-value",
                "tool_calls": [
                    {
                        "id": "call1",
                        "type": "function",
                        "function": {"name": "read_page", "arguments": "{}"},
                    }
                ],
            }
            if len(wire) > 1:
                msg = {"role": "assistant", "content": "完成", "reasoning_content": "private-2"}
            return httpx.Response(
                200,
                json={
                    "id": "m",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "deepseek-flash",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls" if len(wire) == 1 else "stop",
                            "message": msg,
                        }
                    ],
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            settings = Settings(None, "fixture-key")
            worker = build_model(settings, thinking=True, http_async_client=client).bind(
                tools=[TOOL], tool_choice="required"
            )
            history = [HumanMessage("检查网页")]
            history.extend(
                [await worker.ainvoke(history), ToolMessage("资料", tool_call_id="call1")]
            )
            history.extend([await worker.ainvoke(history), HumanMessage("再核对一项")])
            await worker.ainvoke(history)
            await build_model(settings, http_async_client=client).ainvoke(history)
        self.assertEqual([r["thinking"]["type"] for r in wire], ["enabled"] * 3 + ["disabled"])
        self.assertEqual(wire[1]["tool_choice"], "auto")
        self.assertEqual(wire[1]["messages"][1]["reasoning_content"], "private-test-value")
        self.assertEqual(wire[2]["messages"][3]["reasoning_content"], "private-2")
        self.assertNotIn("private-test", json.dumps(wire[-1]))

    async def test_search_fetch_match_the_official_wire_format_and_separate_evidence(self):
        requests = []

        def reply(request):
            requests.append((request.url, json.loads(request.content)))
            return httpx.Response(
                200,
                json=(
                    {"results": [{"title": "馆方", "url": URL, "snippet": "开放信息"}]}
                    if request.url.path.endswith("search")
                    else {"title": "馆方", "content": "开放时间"}
                ),
            )

        api = WebResearch(Settings(None, "fixture"), transport=httpx.MockTransport(reply))
        result, summary = await api.search("开放")
        self.assertEqual(result["results"][0]["snippet"], "开放信息")
        page, read = await api.read(URL)
        self.assertEqual(
            (summary[0]["level"], read[0]["level"], page["content"]),
            ("snippet", "page", "开放时间"),
        )
        self.assertEqual(
            [(u.host, u.path) for u, _ in requests],
            [("api.deepseek.com", "/v1/tools/search"), ("api.deepseek.com", "/v1/tools/fetch")],
        )
        self.assertEqual(requests[0][1], {"query": "开放", "count": 5, "need_content": False})
        self.assertEqual(requests[1][1], {"url": URL})
        for address in (
            "https://127.0.0.1/test",
            "https://user:pw@museum.example",
            URL + "?token=key",
        ):
            self.assertIsNone(web_url(address))
            self.assertEqual((await api.read(address))[1], [])
        self.assertEqual(len(requests), 2)


class EvidenceTests(unittest.TestCase):
    def test_reply_after_user_and_result_in_one_batch_requires_result_reference(self):
        from bookfinder_shop.agent.reply_policy import ReplyPolicyError
        from bookfinder_shop.agent.service import AgentService

        with self.assertRaisesRegex(ReplyPolicyError, "TASK_RESULT_REFERENCE_REQUIRED"):
            AgentService.resolve_reply(
                None,
                "unused",
                {"structured_response": {"text": "找到了几本。"}},
                ["user", "result"],
            )

    def test_result_reply_requires_a_current_reported_task(self):
        from bookfinder_shop.agent.reply_policy import ReplyPolicyError
        from bookfinder_shop.agent.service import AgentService

        ref = {"item_id": str(uuid4()), "revision": 1}
        result = {"structured_response": {"text": "找到了。", "task_results": [ref]}}
        for phase, revision, cancelled, error in (
            ("running", 1, False, "TASK_RESULT_REFERENCE_REQUIRED"),
            ("reported", 2, False, "STALE_TASK_RESULT"),
            ("reported", 1, True, "STALE_TASK_RESULT"),
        ):
            with self.subTest(phase=phase, revision=revision, cancelled=cancelled):
                item = {
                    "revision": revision,
                    "cancelled": cancelled,
                    "finder": {"kind": "general_task", "status": "found", "phase": phase},
                }
                service = SimpleNamespace(repo=SimpleNamespace(item=lambda *_, item=item: item))
                with self.assertRaisesRegex(ReplyPolicyError, error):
                    AgentService.resolve_reply(service, "unused", result, ["result"])

    def test_withdrawn_link_rejected_for_new_text_and_web_research(self):
        from bookfinder_shop.agent.reply_policy import ReplyPolicyError
        from bookfinder_shop.agent.service import AgentService

        address = "https://cdn.LIBGEN.xyz/book/sample"
        self.assertIsNone(web_url(address))
        with self.assertRaisesRegex(ReplyPolicyError, "WITHDRAWN_SOURCE_LINK"):
            AgentService.resolve_reply(
                None, "unused", {"structured_response": {"text": f"[书目]({address})"}}
            )

    def test_legacy_match_conflicts_do_not_override_worker_choice(self):
        title = "National Security and International Economic Law: Restoring Balance"
        report = {
            "status": "found",
            "answer": f"书名和作者已核对。[书库入口](https://library.example/book/12) · {title}",
            "candidate_ids": ["book1"],
        }
        for match in (
            {"status": "MISMATCH", "differences": ["institution"], "unknown_fields": []},
            {"status": "UNKNOWN", "differences": [], "unknown_fields": ["edition"]},
        ):
            with self.subTest(match=match):
                data = self.book_result(report, {"zlibrary": "OK"})
                entry = data["messages"][-1].artifact["entries"][0]
                entry["match"] = match
                entry["candidate"]["metadata"] = {
                    "title": title,
                    "authors": ["Olga Hrynkiv"],
                    "isbns": ["9781009649124"],
                }
                facts, [selected] = worker_facts(data, "current")
                self.assertEqual((facts["status"], facts["answer"]), ("found", report["answer"]))
                self.assertEqual(selected["candidate"]["metadata"], entry["candidate"]["metadata"])

    def test_legacy_review_candidates_can_be_used_without_the_old_review_fields(self):
        data = self.book_result(
            {"status": "found", "answer": "核对过下册。", "candidate_ids": ["book1"]},
            {"zlibrary": "OK"},
        )
        artifact = data["messages"][-1].artifact
        entry = artifact["entries"].pop()
        entry.update(
            review_seqs=[9],
            match={"status": "MISMATCH", "differences": ["title"], "unknown_fields": []},
        )
        artifact["review_candidates"] = [entry]
        self.assertNotIn("reviews", WorkerReport.model_json_schema()["properties"])
        for extra in ({}, {"reviews": [{"candidate_id": "legacy"}]}):
            with self.subTest(extra=extra):
                data["structured_response"].update(extra)
                _, [published] = worker_facts(data, "current")
                self.assertEqual(published["id"], "book1")
        data["structured_response"] = {
            "status": "need_input",
            "answer": "你要找的是哪位作者写的？",
        }
        facts, selected = worker_facts(data, "current")
        self.assertEqual((facts["status"], selected), ("need_input", []))

    def book_result(self, report, channels, provider="zlibrary"):
        candidate = {
            "source": {"provider": provider, "adapter": "zlibrary_eapi"},
            "metadata": {"title": "示例", "edition": "4", "volumes": ["下册"]},
            "public_links": ["https://library.example/book/12"],
        }
        entries = [{"id": "book1", "candidate": candidate}]
        return {
            "messages": [
                HumanMessage("取指定分册", id="current"),
                self.message("read_page", URL, "page"),
                ToolMessage(
                    "索引结果",
                    name="search_books",
                    tool_call_id="s",
                    artifact={"channels": channels, "entries": entries},
                ),
            ],
            "structured_response": report,
        }

    def test_book_success_preserves_worker_report_and_selected_source(self):
        data = self.book_result(
            {"status": "found", "answer": "## 检索说明\n旁证\n" * 60, "candidate_ids": ["book1"]},
            {"zlibrary": "OK", "annas": "EMPTY"},
        )
        facts, selected = worker_facts(data, "current")
        self.assertEqual(
            (facts["answer"], facts["sources"], [s["id"] for s in selected]),
            (data["structured_response"]["answer"], [], ["book1"]),
        )

    def test_book_success_requires_a_current_linked_candidate(self):
        report = {"status": "found", "answer": "核对过下册。", "candidate_ids": ["book1"]}
        for provider, links in (
            ("other", ["https://library.example/book/12"]),
            ("zlibrary", []),
        ):
            with self.subTest(provider=provider, links=links):
                data = self.book_result(report, {"zlibrary": "OK"}, provider=provider)
                data["messages"][-1].artifact["entries"][0]["candidate"]["public_links"] = links
                with self.assertRaises(ValueError):
                    worker_facts(data, "current")

        for selection in (["fabricated"], []):
            with self.subTest(selection=selection):
                data = self.book_result({**report, "candidate_ids": selection}, {"zlibrary": "OK"})
                with self.assertRaises(ValueError):
                    worker_facts(data, "current")

        data = self.book_result(report, {"zlibrary": "OK"})
        data["messages"] = [
            HumanMessage("旧任务", id="prior"),
            data["messages"][-1],
            HumanMessage("最新要求", id="current"),
        ]
        with self.assertRaises(ValueError):
            worker_facts(data, "current")

    def test_report_can_cite_verified_book_omitted_from_candidate_ids(self):
        link = "https://library.example/book/13"
        report = {
            "status": "found",
            "answer": f"找到上下册。[上册](https://library.example/book/12) [下册]({link})",
            "candidate_ids": ["book1"],
        }
        data = self.book_result(report, {"zlibrary": "OK"})
        entries = data["messages"][-1].artifact["entries"]
        second = {
            "id": "book2",
            "match": {"status": "UNKNOWN"},
            "candidate": {**entries[0]["candidate"], "public_links": [link]},
        }
        entries.append(second)
        facts, selected = worker_facts(data, "current")
        self.assertEqual(facts["answer"], report["answer"])
        self.assertEqual([entry["id"] for entry in selected], ["book1"])
        report["answer"] = f"未经核验的入口 [下册]({link}/other)"
        with self.assertRaisesRegex(ValueError, "正文包含未经核验的网址"):
            worker_facts(data, "current")

    def test_public_webpage_can_support_a_book_report(self):
        report = {
            "status": "completed",
            "answer": f"通过[馆方书目]({URL})核对了作者和出版信息。",
            "sources": [{"ref": source_ref(URL), "note": "可核对作者和出版信息"}],
        }
        data = self.book_result(report, {})
        facts, selected = worker_facts(data, "current")
        self.assertEqual(
            (facts["answer"], facts["sources"][0]["url"], selected), (report["answer"], URL, [])
        )
        report.update(
            status="found",
            answer=f"通过[馆方书目]({URL})核对了作者。[书库入口](https://library.example/book/12)",
            candidate_ids=["book1"],
        )
        facts, [book] = worker_facts(data, "current")
        self.assertEqual(
            (facts["status"], facts["sources"][0]["url"], book["id"]), ("found", URL, "book1")
        )

    def test_miss_and_incomplete_search_preserve_text_and_report_channel_facts(self):
        for channels, status in [
            ({"zlibrary": "EMPTY", "annas": "EMPTY"}, "not_found"),
            ({"zlibrary": "OK", "libgen_mcp": "FAILED"}, "unavailable"),
            ({"libgen_mcp": "EMPTY"}, "not_found"),
            ({}, "unavailable"),
        ]:
            data = self.book_result(
                {"status": "not_found", "answer": "内部检索记录\n" * 65}, channels
            )
            data["messages"][-1].artifact["entries"] = []
            facts, _ = worker_facts(data, "current")
            self.assertEqual(facts["status"], status)
            self.assertTrue(facts["answer"])
            self.assertEqual(facts["answer"], data["structured_response"]["answer"])
            self.assertEqual(facts["sources"], [])

    def test_router_owns_visible_text_and_references_have_no_delivery_mode(self):
        ref = {"item_id": str(uuid4()), "revision": 1}
        self.assertNotIn("presentations", WebReply.model_json_schema()["properties"])
        legacy = {**ref, "candidate_id": str(uuid4())}
        recovered = WebReply.model_validate({"text": "已找到", "presentations": [legacy]})
        self.assertEqual(str(recovered.presentations[0].item_id), ref["item_id"])
        self.assertEqual(
            WebReply.model_validate({"text": "要哪一版？", "task_results": [ref]}).text,
            "要哪一版？",
        )
        silent = WebReply.model_validate(
            {"send": False, "text": "稍等", "task_results": [ref], "presentations": [legacy]}
        )
        self.assertEqual(
            (silent.send, silent.text, silent.task_results, silent.presentations),
            (False, "", [], []),
        )
        for wrong in [
            {"task_results": [ref]},
            {"text": "已找到", "task_results": [{**ref, "mode": "quote"}]},
            {"text": "已找到", "mode": "summarize"},
        ]:
            with self.assertRaises(ValueError):
                WebReply.model_validate(wrong)

    def message(self, name, url, level):
        return ToolMessage(
            "公开资料",
            name=name,
            tool_call_id="call",
            artifact={
                "ok": True,
                "web_sources": [{"url": url, "title": "参观须知", "level": level}],
            },
        )

    def test_only_current_revision_sources_count_page_outranks_snippet(self):
        messages = [
            HumanMessage("早先要求", id="prior"),
            self.message("read_page", OTHER, "page"),
            HumanMessage("新要求", id="current"),
            self.message("read_page", URL, "page"),
            self.message("search_web", URL, "snippet"),
            AIMessage("结束"),
        ]
        report = {
            "status": "completed",
            "answer": f"参见[公告]({URL})",
            "sources": [{"ref": source_ref(URL), "note": "核对开放时间"}],
        }
        data = {"messages": messages, "structured_response": report}
        facts, _ = worker_facts(data, "current")
        self.assertEqual(facts["sources"][0]["level"], "page")
        report["sources"][0]["ref"] = source_ref(OTHER)
        with self.assertRaises(ValueError):
            worker_facts(data, "current")
        report["sources"][0]["ref"] = source_ref(URL)
        report["answer"] = f"伪造的链接 {URL}/other"
        with self.assertRaises(ValueError):
            worker_facts(data, "current")
