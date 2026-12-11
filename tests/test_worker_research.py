"""直接核对模型 HTTP 载荷、来源证据与跨任务隔离，不需要账户。"""

import json
import unittest
from types import SimpleNamespace
from uuid import uuid4

import httpx
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from bookfinder_shop.agent.harness import build_model
from bookfinder_shop.agent.lookup import match_entry, worker_facts
from bookfinder_shop.agent.replies import WebReply
from bookfinder_shop.agent.settings import Settings
from bookfinder_shop.agent.web_research import WebResearch, source_ref, web_url
from bookfinder_shop.books.fuzzy import review_score
from bookfinder_shop.books.models import BookMetadata, Candidate, SourceRef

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

    def test_review_shortlist_preserves_explicit_constraints(self):
        original = BookMetadata(
            title="Restoring Balance",
            authors=("Olga Hrynkiv",),
            edition="2",
            volumes=("下册",),
            isbns=("9781009649070",),
            language="English",
            format="pdf",
        )
        book = Candidate(
            metadata=original,
            source=SourceRef(provider="zlibrary", adapter="zlibrary_eapi", record_id="1"),
        )

        def score(**changes):
            exp = original.model_copy(update={"title": "Restoreing Balance", **changes})
            return review_score(match_entry(uuid4(), book, exp), exp)

        self.assertGreater(score(), 0)
        self.assertGreater(score(authors=("Hrynkiv",)), 0)
        for conflict in [
            {"edition": "3"},
            {"volumes": ("上册",)},
            {"format": "epub"},
            {"language": "中文"},
            {"isbns": ("9787040604245",)},
            {"authors": ("Paul Hrynkiv",)},
            {"institution": "天津大学"},
            {"title": "Travel Planner"},
        ]:
            self.assertEqual(score(**conflict), 0)

    def test_fuzzy_candidate_needs_its_own_review_and_current_user_reference(self):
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
        with self.assertRaises(ValueError):
            worker_facts(data, "current", book_link_only=True)
        ref = {"candidate_id": "book1", "source_seq": 7, "basis": "书名一处误拼，原话作者相同"}
        data["structured_response"]["reviews"] = [ref]
        with self.assertRaises(ValueError):
            worker_facts(data, "current", book_link_only=True)
        ref["source_seq"] = 9
        _, [published] = worker_facts(data, "current", book_link_only=True)
        self.assertEqual(published["review"]["strict_match"]["status"], "MISMATCH")
        self.assertEqual(entry["match"]["status"], "MISMATCH")
        data["structured_response"] = {
            "status": "need_input",
            "answer": "你要找的是哪位作者写的？",
        }
        facts, selected = worker_facts(data, "current", book_link_only=True)
        self.assertEqual((facts["status"], selected), ("need_input", []))

    def test_full_search_title_restores_subtitle_without_weakening_other_requirements(self):
        main = "National Security and International Economic Law"
        full = main + ": Restoring Balance"
        expected = BookMetadata(title=main, authors=("Olga Hrynkiv",))
        book = Candidate(
            metadata=expected.model_copy(update={"title": full}),
            source=SourceRef(provider="zlibrary", adapter="zlibrary_eapi", record_id="1"),
        )

        def check(query, required):
            return match_entry(uuid4(), book, required, query)["match"]["status"]

        self.assertEqual(check(full, expected), "MATCH")
        self.assertEqual(check(main, expected), "MISMATCH")
        self.assertEqual(check(main + ": Another Subtitle", expected), "MISMATCH")
        self.assertEqual(
            check(full, expected.model_copy(update={"authors": ("Someone else",)})), "MISMATCH"
        )
        self.assertEqual(
            check(full, expected.model_copy(update={"title": main + ": Another Subtitle"})),
            "MISMATCH",
        )

    def book_result(self, report, channels, match="MATCH", provider="zlibrary"):
        candidate = {
            "source": {"provider": provider, "adapter": "zlibrary_eapi"},
            "metadata": {"title": "示例", "edition": "4", "volumes": ["下册"]},
            "public_links": ["https://library.example/book/12"],
        }
        entries = [{"id": "book1", "match": {"status": match}, "candidate": candidate}]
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
        facts, selected = worker_facts(data, "current", book_link_only=True)
        self.assertEqual(
            (facts["answer"], facts["sources"], [s["id"] for s in selected]),
            (data["structured_response"]["answer"], [], ["book1"]),
        )
        for match, provider in [("UNKNOWN", "zlibrary"), ("MATCH", "other")]:
            data = self.book_result(
                {"status": "found", "answer": "核对过下册。", "candidate_ids": ["book1"]},
                {},
                match,
                provider,
            )
            with self.assertRaises(ValueError):
                worker_facts(data, "current", book_link_only=True)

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
            "match": {"status": "MATCH"},
            "candidate": {**entries[0]["candidate"], "public_links": [link]},
        }
        entries.append(second)
        facts, selected = worker_facts(data, "current", book_link_only=True)
        self.assertEqual(facts["answer"], report["answer"])
        self.assertEqual([entry["id"] for entry in selected], ["book1"])
        second["match"]["status"] = "UNKNOWN"
        with self.assertRaisesRegex(ValueError, "正文包含未经核验的网址"):
            worker_facts(data, "current", book_link_only=True)

    def test_public_webpage_only_cannot_complete_book_request_but_can_support_a_detailed_task(self):
        report = {
            "status": "completed",
            "answer": "## 计划\n\n1. 共同列目标\n2. 分工检查",
            "sources": [{"ref": source_ref(URL), "note": "计划所需的资料"}],
        }
        data = self.book_result(report, {})
        with self.assertRaises(ValueError):
            worker_facts(data, "current", book_link_only=True)
        self.assertEqual(worker_facts(data, "current")[0]["answer"], report["answer"])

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
            facts, _ = worker_facts(data, "current", book_link_only=True)
            self.assertEqual(facts["status"], status)
            self.assertTrue(facts["answer"])
            self.assertEqual(facts["answer"], data["structured_response"]["answer"])
            self.assertEqual(facts["sources"], [])
        data = self.book_result(
            {"status": "not_found", "answer": "只看到了其他分册。"},
            {"zlibrary": "OK", "annas": "EMPTY"},
        )
        data["messages"][-1].artifact.update(entries=[], other_versions_seen_in=["volumes"])
        self.assertEqual(
            worker_facts(data, "current", book_link_only=True)[0]["other_versions_seen_in"],
            ["volumes"],
        )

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
