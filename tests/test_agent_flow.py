"""测试会话管理、主动结算、模拟付款和实际发送边界；不访问外部网盘。"""

import asyncio
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import test_agent_media as media_tests
from fastapi.testclient import TestClient
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from test_agent import model, tool_call
from test_delivery import FakeBdpan
from test_repository import PostgresTestCase

from bookfinder_shop.agent.auth import COOKIE_NAME
from bookfinder_shop.agent.context import RunContext
from bookfinder_shop.agent.finder import FindingReport, accept_report, sample_covers
from bookfinder_shop.agent.harness import build_harness
from bookfinder_shop.agent.reply_policy import ReplyPolicyError, validate_customer_text
from bookfinder_shop.agent.repository import AgentRepository
from bookfinder_shop.agent.service import AgentService
from bookfinder_shop.agent.settings import Settings
from bookfinder_shop.agent.shopping import ShoppingCoordinator
from bookfinder_shop.agent.status import selection_status
from bookfinder_shop.agent.telemetry import Telemetry
from bookfinder_shop.agent.tools import file_continuation, make_tools
from bookfinder_shop.agent.web import create_app
from bookfinder_shop.books.delivery import DeliveryService
from bookfinder_shop.books.delivery_repository import DeliveryRepository
from bookfinder_shop.books.models import (
    BookMatch,
    Candidate,
    MatchStatus,
    PrepareResult,
    SearchHit,
    SearchQuery,
    SearchResult,
    SourceRef,
)
from bookfinder_shop.books.storage import FileStore
from bookfinder_shop.books.tools import BookTools


class FindingReportTests(unittest.TestCase):
    def test_background_file_wait_and_ready_are_distinct(self):
        for state in ("QUEUED", "RUNNING", "WAITING_RETRY"):
            with self.subTest(state=state):
                self.assertEqual(
                    file_continuation([{"state": state}], actor="finder")["action"],
                    "wait_for_file",
                )
        self.assertEqual(
            file_continuation(
                [{"state": "NEEDS_REVIEW", "review_file_ready": True}], actor="finder"
            )["action"],
            "inspect_file",
        )
        # 有待验收记录不代表磁盘文件可读，不能误导模型继续看页或等待下载。
        self.assertEqual(
            file_continuation(
                [{"state": "NEEDS_REVIEW", "review_file_ready": False}], actor="finder"
            )["action"],
            "check_file_state",
        )

    def test_partial_failure_is_not_hidden_by_another_pending_volume(self):
        self.assertEqual(
            file_continuation(
                [{"state": "QUEUED"}, {"state": "FAILED", "error": {"code": "AUTH_REQUIRED"}}],
                actor="finder",
            )["action"],
            "handle_failure",
        )
        self.assertEqual(file_continuation([], actor="finder")["action"], "prepare_file")
        self.assertEqual(
            file_continuation([{"file_id": "cached-file"}], actor="finder")["action"],
            "inspect_file",
        )

    def test_stale_or_unknown_candidate_cannot_confirm(self):
        item_id = uuid4()
        item = {"id": item_id, "revision": 2, "candidates": [{"id": "known"}]}
        stale = FindingReport(
            item_id=item_id, revision=1, category="ready_to_confirm", candidate_ids=["known"]
        )
        unknown = FindingReport(
            item_id=item_id, revision=2, category="ready_to_confirm", candidate_ids=["other"]
        )
        self.assertEqual(accept_report(item, stale).category, "blocked")
        self.assertEqual(accept_report(item, unknown).category, "blocked")
        current = FindingReport(
            item_id=item_id, revision=2, category="waiting_file", candidate_ids=["known"]
        )
        self.assertEqual(accept_report(item, current).category, "waiting_file")

    def test_sample_requires_full_short_book_or_spread_of_long_book(self):
        self.assertTrue(sample_covers(3, [1, 2, 3]))
        self.assertFalse(sample_covers(3, [1, 3]))
        self.assertTrue(sample_covers(20, [1, 2, 4, 6, 8, 10, 14, 18]))
        self.assertFalse(sample_covers(20, [1, 2, 3, 4, 5, 6, 7, 8]))
        self.assertFalse(sample_covers(20, []))


class ReplyPolicyTests(unittest.TestCase):
    def test_web_allows_free_service_explanation_but_blocks_transaction_instructions(self):
        validate_customer_text("可以免费帮你找，不需要付款。", web_chat=True)
        for text in ["请拍下商品再给你链接。", "这本需要扫码付款。", "付款后就发链接。"]:
            with self.subTest(text=text), self.assertRaises(ReplyPolicyError):
                validate_customer_text(text, web_chat=True)

    def test_blocks_internal_phrases_urls_and_unverified_payment(self):
        for text in [
            "文件已经下好了",
            "亲，已经下载完成",
            "我先帮您上传到网盘",
            "文件正在下载中",
            "正在后台重试接口",
            "通过Z-Library找到了",
            "https://pan.baidu.com/s/guess",
            "提取码：1234",
            "已经收到您的付款",
            "亲，收到付款了",
            "确认支付成功了",
        ]:
            with self.subTest(text=text), self.assertRaises(ReplyPolicyError):
                validate_customer_text(text)
        for text in [
            "亲，这本找到了，您看是这个版本吗？",
            "亲，还在核对这个版本。",
            "付款后跟我说一下，我给您发网盘链接。",
            "您可以在百度网盘保存后下载阅读。",
        ]:
            validate_customer_text(text)


class FlowTests(PostgresTestCase):
    fixture = media_tests.MediaAgentTests.fixture

    def setUp(self):
        super().setUp()
        self.repo = AgentRepository(self.pool)
        self.repo.initialize()
        self.repo.query(
            "TRUNCATE agent.xianyu_payment_allocations,agent.xianyu_orders,"
            "agent.checkouts,agent.outbox,agent.inbox,"
            "agent.media,agent.items,agent.conversations"
        )
        self.cid = self.repo.create()["id"]
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = Settings(
            os.environ["BOOKFINDER_TEST_DSN"],
            "placeholder",
            storage_root=Path(self.temp.name),
            simulated_payment=True,
        )
        self.books = BookTools(None, self.repository, FileStore(self.settings.storage_root))
        self.logs = Telemetry(Path(self.temp.name) / "logs")
        self.addCleanup(self.logs.close)
        self.client = FakeBdpan()
        self.delivery = DeliveryService(self.books, DeliveryRepository(self.pool), self.client)
        self.shopping = ShoppingCoordinator(
            self.repo, self.books, self.delivery, self.logs, self.settings
        )

    def confirmed(self, accepted=True):
        item, candidate, fid = self.fixture()
        # 确认消息的解析已有独立 Harness 测试；此处构造经过确认的业务记录。
        seq = self.repo.receive(self.cid, str(uuid4()), "就是这本")["seq"]
        selection = self.repo.item(self.cid, item["id"])["selections"][0]
        self.repo.select(self.cid, item["id"], 1, selection, {"message_seq": seq})
        if accepted:
            self.repo.query(
                "UPDATE bookfinder.file_assets SET review_status='ACCEPTED' WHERE id=%s", (fid,)
            )
        return self.repo.item(self.cid, item["id"]), fid

    def run_async(self, operation):
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            return runner.run(operation)

    def test_rename_archive_restore_keeps_history_and_rejects_new_work(self):
        self.repo.rename(self.cid, "新会话")
        seq = self.repo.receive(self.cid, "first", "不要自动覆盖手动名称")["seq"]
        self.assertEqual(self.repo.conversation(self.cid)["title"], "新会话")
        self.repo.rename(self.cid, "图文调试")
        self.repo.archive(self.cid)
        self.assertFalse(self.repo.conversations())
        self.assertEqual(self.repo.conversations(deleted=True)[0]["title"], "图文调试")
        self.assertFalse(self.repo.finish(self.cid, seq, "不得发出", []))
        self.assertFalse(self.repo.runnable())
        with self.assertRaises(LookupError):
            self.repo.receive(self.cid, "after", "新消息")
        restored = self.repo.restore(self.cid)
        self.assertTrue(restored["paused"])
        self.assertEqual(len(self.repo.history(self.cid)), 1)
        self.repo.pause(self.cid, False)
        self.assertTrue(self.repo.finish(self.cid, seq, "恢复后的正常回复", []))

    def test_confirmed_accepted_resource_prepares_share_and_prompts_once_without_leaking(self):
        item, _ = self.confirmed()
        self.shopping.sync()
        self.shopping.sync()
        views = self.shopping.views(self.cid)
        self.assertEqual(views[0]["stage"], "awaiting_payment")
        self.assertEqual((self.client.uploads, self.client.shares), (1, 1))
        messages = self.repo.pending(self.cid, 0)
        notices = [m for m in messages if m["kind"] == "result"]
        self.assertEqual(len(notices), 1)
        self.assertIn("awaiting_payment", notices[0]["content"])
        self.assertNotIn("https://", json.dumps(views) + notices[0]["content"])
        self.assertFalse(self.shopping.delivery_message(self.cid)[0])
        # 客户自己说已付款不能产生 paid_at。
        self.repo.receive(self.cid, "claimed-paid", "我已经付款了")
        self.assertIsNone(
            self.repo.query("SELECT paid_at FROM agent.checkouts", one=True)["paid_at"]
        )
        self.assertEqual(self.shopping.views(self.cid)[0]["quantity"], 1)
        self.assertTrue(item["confirmed"])

    def test_pending_review_and_unconfirmed_never_generate_share(self):
        item, fid = self.confirmed(accepted=False)
        self.shopping.sync()
        self.assertFalse(self.shopping.views(self.cid))
        self.repo.query(
            "UPDATE bookfinder.file_assets SET review_status='ACCEPTED' WHERE id=%s", (fid,)
        )
        self.repo.query("UPDATE agent.items SET confirmed=NULL WHERE id=%s", (item["id"],))
        self.shopping.sync()
        self.assertEqual(self.client.uploads, 0)

    def review_job(self):
        item, candidate, fid = self.fixture()
        job = self.repository.create_or_join(
            SourceRef(provider="self", adapter="test", record_id=str(uuid4()))
        )
        self.repo.query(
            "UPDATE bookfinder.download_jobs SET state='NEEDS_REVIEW',file_asset_id=%s,"
            "next_run_at=NULL WHERE id=%s",
            (fid, job["id"]),
        )
        selected = {
            "candidate_id": candidate,
            "job_id": str(job["id"]),
            "file_id": None,
            "expected": item["expected"],
        }
        self.repo.select(self.cid, item["id"], 1, selected)
        return self.repo.item(self.cid, item["id"]), selected, fid

    def test_pending_review_file_triggers_proactive_cover_without_customer_followup(self):
        async def scenario():
            item, selected, fid = self.review_job()
            status = selection_status(self.books, selected)
            self.assertIsNone(status["file_id"])
            self.assertFalse(status["file_available"])
            self.assertTrue(status["review_file_ready"])
            seq = self.repo.receive(self.cid, "request", "帮我找这本书")["seq"]
            self.repo.finish(self.cid, seq, "亲，我核对一下这个版本。", [])

            def present(messages):
                images = next(
                    json.loads(m.content)["images"]
                    for m in reversed(messages)
                    if isinstance(m, ToolMessage) and m.name == "inspect_book_pages"
                )
                return tool_call(
                    "CustomerReply",
                    {
                        "text": "亲，您看是这本上册吗？",
                        "presentations": [
                            {
                                "item_id": str(item["id"]),
                                "revision": 1,
                                "candidate_id": selected["candidate_id"],
                                "image_ids": [images[0]["id"]],
                            }
                        ],
                    },
                )

            m = model(
                tool_call(
                    "inspect_book_pages",
                    {
                        "item_id": str(item["id"]),
                        "revision": 1,
                        "candidate_id": selected["candidate_id"],
                        "pages": [3],
                    },
                ),
                present,
            )
            graph = build_harness(
                self.settings, self.repo, self.books, self.logs, InMemorySaver(), model=m
            )
            service = AgentService(graph, self.repo, self.books, self.logs, self.settings)
            service.wake = Mock()
            await service.check_results()
            # 没有追加用户消息，后台结果本身必须唤醒 Agent。
            service.wake.assert_called_once()
            results = [x for x in self.repo.pending(self.cid, seq) if x["kind"] == "result"]
            self.assertEqual(len(results), 1)
            await service.run(str(self.cid))
            self.assertEqual(len(self.repo.replies(self.cid)[-1]["images"]), 1)
            self.assertIn("您看", self.repo.replies(self.cid)[-1]["content"])
            self.assertEqual(self.repository.get_asset(fid)["review_status"], "PENDING")
            self.assertIsNone(selection_status(self.books, selected)["file_id"])
            self.assertFalse(self.shopping.views(self.cid))
            await service.check_results()
            self.assertEqual(
                len([x for x in self.repo.pending(self.cid, seq) if x["kind"] == "result"]), 1
            )

        self.run_async(scenario())

    def test_review_readiness_requires_real_intact_asset_not_only_completed_state(self):
        item, selected, fid = self.review_job()
        asset = self.repository.get_asset(fid)
        self.books.storage.asset_path(asset["sha256"]).write_bytes(b"corrupted")
        self.assertFalse(selection_status(self.books, selected)["review_file_ready"])

        async def scenario():
            service = AgentService(None, self.repo, self.books, self.logs, self.settings)
            service.wake = Mock()
            await service.check_item(item)
            service.wake.assert_not_called()
            self.assertFalse(self.repo.pending(self.cid, 0))

        self.run_async(scenario())

    def test_delegated_file_wakes_main_only_after_finder_conclusion(self):
        item, selected, fid = self.review_job()
        queued = self.repo.queue_finder(self.cid, item["id"], item["revision"])
        self.repo.query(
            "UPDATE agent.items SET finder=jsonb_set(finder,'{phase}',to_jsonb(%s::text)) "
            "WHERE id=%s",
            ("waiting_file", item["id"]),
        )
        self.repo.receive(self.cid, "user-chat", "帮我找这本书")

        class ScriptFinder:
            def __init__(self):
                self.payloads = []

            async def ainvoke(self, payload, config, context=None, durability=None):
                self.payloads.append((payload, context.actor, config["configurable"]["thread_id"]))
                return {
                    "structured_response": {
                        "item_id": str(item["id"]),
                        "revision": item["revision"],
                        "category": "ready_to_confirm",
                        "candidate_ids": [selected["candidate_id"]],
                        "checked": ["第3页书名与版次相符"],
                    }
                }

        finder = ScriptFinder()

        async def scenario():
            pending = self.repo.item(self.cid, item["id"])
            service = AgentService(
                None, self.repo, self.books, self.logs, self.settings, finder_graph=finder
            )
            service.wake = Mock()
            # 子任务尚未交回页图结论时，下载完成不能直接唤醒主客服。
            pending["finder"]["phase"] = "pending"
            await service.check_item(pending)
            service.wake.assert_not_called()
            self.assertEqual(
                [row for row in self.repo.pending(self.cid, 0) if row["kind"] == "result"], []
            )
            ready = self.repo.item(self.cid, item["id"])
            await service.check_item(ready)
            await service.dispatch_finders()
            await next(iter(service.active_finders.values()))
            message = finder.payloads[0][0]["messages"][0].content
            self.assertEqual(finder.payloads[0][1], "finder")
            self.assertEqual(finder.payloads[0][2], f"finder:{item['id']}")
            self.assertNotIn("帮我找这本书", message)
            service.wake.assert_called_once()
            results = [row for row in self.repo.pending(self.cid, 0) if row["kind"] == "result"]
            report = json.loads(results[0]["content"])
            self.assertEqual(report["category"], "blocked")
            self.assertEqual(report["note"], "抽查页数不足")
            self.assertEqual(self.repository.get_asset(fid)["review_status"], "PENDING")
            self.assertIsNone(selection_status(self.books, selected)["file_id"])
            await service.check_item(self.repo.item(self.cid, item["id"]))
            again = [row for row in self.repo.pending(self.cid, 0) if row["kind"] == "result"]
            self.assertEqual(len(again), 1)
            self.assertEqual(self.repo.item(self.cid, item["id"])["finder"]["phase"], "reported")

        self.run_async(scenario())
        self.assertEqual(queued["finder"]["thread_id"], f"finder:{item['id']}")

    def test_finder_search_refinement_keeps_user_requirements_and_can_resume(self):
        async def scenario():
            item, _, _ = self.review_job()
            self.repo.queue_finder(self.cid, item["id"], item["revision"])
            correct = Candidate.model_validate(item["candidates"][0]["candidate"])
            wrong = correct.model_copy(
                update={
                    "metadata": correct.metadata.model_copy(update={"volumes": ("下册",)}),
                    "source": correct.source.model_copy(update={"record_id": "other-volume"}),
                }
            )
            ambiguous = BookMatch(status=MatchStatus.MATCH)
            broader = SearchQuery(title=correct.metadata.title, limit=8)
            lookup = AsyncMock(
                return_value=SearchResult(
                    sources=(),
                    candidates=tuple(
                        SearchHit(candidate=c, match=ambiguous) for c in (wrong, correct)
                    ),
                )
            )
            ctx = RunContext.create(self.cid, "finder-refinement", self.settings)
            ctx.actor = "finder"
            ctx.finding_item_id = str(item["id"])
            ctx.finding_revision = item["revision"]
            runtime = ToolRuntime(
                state={},
                context=ctx,
                config={},
                stream_writer=Mock(),
                tool_call_id="search",
                store=None,
            )
            with patch.object(self.books, "search_books", lookup):
                search = next(
                    t
                    for t in make_tools(self.repo, self.books, self.logs)
                    if t.name == "search_books"
                )
                result = await search.coroutine(query=broader, runtime=runtime)
            lookup.assert_awaited_once_with(broader)
            self.assertEqual(result["item"]["expected"], item["expected"])
            self.assertEqual(
                [c["candidate"]["source"]["record_id"] for c in result["item"]["candidates"]],
                [correct.source.record_id],
            )
            self.assertEqual(len(self.repo.items(self.cid)), 1)
            saved = self.repo.item(self.cid, item["id"])
            self.assertEqual(saved["revision"], saved["finder"]["revision"])
            self.repo.claim_finder(saved["id"], saved["finder"]["epoch"], ["pending"], "running")
            self.repo.complete_finder(saved["id"], saved["finder"]["epoch"], "waiting_file", True)
            service = AgentService(None, self.repo, self.books, self.logs, self.settings)
            await service.check_item(self.repo.item(self.cid, item["id"]))
            self.assertEqual(self.repo.item(self.cid, item["id"])["finder"]["phase"], "resume")

        self.run_async(scenario())

    def test_finder_sample_records_content_review_before_waking_main(self):
        from bookfinder_shop.agent.media import MediaStore

        item, selected, fid = self.review_job()
        self.repo.queue_finder(self.cid, item["id"], item["revision"])
        self.repo.query(
            "UPDATE agent.items SET finder=jsonb_set(finder,'{phase}',to_jsonb(%s::text)) "
            "WHERE id=%s",
            ("waiting_file", item["id"]),
        )
        media = MediaStore(self.settings.storage_root, self.repo)
        binding = {
            "item_id": str(item["id"]),
            "revision": 1,
            "candidate_id": selected["candidate_id"],
        }
        asset = self.repository.get_asset(fid)
        media.pdf_pages(self.cid, self.books, asset, [1], binding)
        media.pdf_pages(self.cid, self.books, asset, [2, 3], binding)

        class ScriptFinder:
            async def ainvoke(self, payload, config, context=None, durability=None):
                return {
                    "structured_response": {
                        "item_id": str(item["id"]),
                        "revision": item["revision"],
                        "category": "ready_to_confirm",
                        "candidate_ids": [selected["candidate_id"]],
                        "checked": ["抽查封面和正文可阅读"],
                    }
                }

        async def scenario():
            service = AgentService(
                None, self.repo, self.books, self.logs, self.settings, finder_graph=ScriptFinder()
            )
            service.wake = Mock()
            await service.check_item(self.repo.item(self.cid, item["id"]))
            await service.dispatch_finders()
            await next(iter(service.active_finders.values()))
            service.wake.assert_called_once()
            report = json.loads(
                next(
                    row["content"]
                    for row in self.repo.pending(self.cid, 0)
                    if row["kind"] == "result"
                )
            )
            self.assertEqual(report["category"], "ready_to_confirm")
            reviewed = self.repository.get_asset(fid)
            self.assertEqual(reviewed["review_status"], "ACCEPTED")
            self.assertEqual(reviewed["review"]["method"], "page_sample")
            self.assertIsNotNone(selection_status(self.books, selected)["file_id"])

        self.run_async(scenario())

    def test_finder_keeps_waiting_when_conclusion_cites_candidate_saved_during_run(self):
        from psycopg.types.json import Jsonb

        expected = {
            "title": "高等数学",
            "authors": [],
            "institution": "同济大学",
            "edition": "第八版",
            "language": None,
            "volumes": ["上册"],
            "isbns": [],
            "format": None,
        }
        item = self.repo.save_search(self.cid, "delegate-snapshot", expected, [])
        self.repo.queue_finder(self.cid, item["id"], item["revision"])
        candidate_id = str(uuid4())

        class ScriptFinder:
            async def ainvoke(self, payload, config, context=None, durability=None):
                self_repo.query(
                    "UPDATE agent.items SET candidates=%s WHERE id=%s",
                    (
                        Jsonb(
                            [
                                {
                                    "id": candidate_id,
                                    "match": {"status": "MATCH"},
                                    "candidate": {},
                                }
                            ]
                        ),
                        item["id"],
                    ),
                )
                return {
                    "structured_response": {
                        "item_id": str(item["id"]),
                        "revision": item["revision"],
                        "category": "ready_to_confirm",
                        "candidate_ids": [candidate_id],
                        "checked": ["书目命中"],
                    }
                }

        self_repo = self.repo
        finder = ScriptFinder()

        async def scenario():
            service = AgentService(
                None, self.repo, self.books, self.logs, self.settings, finder_graph=finder
            )
            service.wake = Mock()
            await service.dispatch_finders()
            await next(iter(service.active_finders.values()))
            service.wake.assert_not_called()
            saved = self.repo.item(self.cid, item["id"])
            self.assertEqual(saved["finder"]["phase"], "waiting_file")
            self.assertFalse(
                [row for row in self.repo.pending(self.cid, 0) if row["kind"] == "result"]
            )

        self.run_async(scenario())

    def test_one_natural_confirmation_can_confirm_a_disjoint_upper_lower_bundle(self):
        from copy import deepcopy

        from psycopg.types.json import Jsonb

        async def scenario():
            item, first_id, _ = self.fixture()
            second = deepcopy(item["candidates"][0])
            second["id"] = str(uuid4())
            second["candidate"]["metadata"]["volumes"] = ["下册"]
            expected = dict(item["expected"], volumes=["上册", "下册"])
            updated = self.repo.save_search(
                self.cid, "bundle", expected, [item["candidates"][0], second], item["id"], 1
            )
            revision = updated["revision"]
            seq = self.repo.receive(self.cid, "show", "我要上下册")["seq"]
            references = [f"{item['id']}:{revision}:{cid}" for cid in [first_id, second["id"]]]
            self.repo.finish(self.cid, seq, "亲，您看是这套上下册吗？", references)
            confirmation = self.repo.receive(self.cid, "confirm-bundle", "对，就是这本")["seq"]
            self.books.prepare_book = Mock(return_value=PrepareResult(file_id=uuid4()))
            m = model(
                *[
                    tool_call(
                        "prepare_book",
                        {
                            "item_id": str(item["id"]),
                            "revision": revision,
                            "candidate_id": candidate_id,
                            "confirmation_seq": confirmation,
                        },
                        "prepare-" + str(n),
                    )
                    for n, candidate_id in enumerate([first_id, second["id"]])
                ],
                AIMessage(content="好的亲。"),
            )
            graph = build_harness(
                self.settings, self.repo, self.books, self.logs, InMemorySaver(), model=m
            )
            await AgentService(graph, self.repo, self.books, self.logs, self.settings).run(
                str(self.cid)
            )
            self.assertEqual(self.books.prepare_book.call_count, 2)
            current = self.repo.item(self.cid, item["id"])
            self.assertEqual(len(current["confirmed"]["candidates"]), 2)
            # 展示多本时由客服选定其中一本；程序接受已展示的候选，不按说法拦截。
            second["candidate"]["metadata"]["volumes"] = ["上册"]
            self.repo.query(
                "UPDATE agent.items SET confirmed=NULL,candidates=%s WHERE id=%s",
                (Jsonb([item["candidates"][0], second]), item["id"]),
            )
            self.books.prepare_book.reset_mock()
            again = self.repo.receive(self.cid, "again", "行，就要这版")["seq"]
            m2 = model(
                tool_call(
                    "prepare_book",
                    {
                        "item_id": str(item["id"]),
                        "revision": revision,
                        "candidate_id": first_id,
                        "confirmation_seq": again,
                    },
                ),
                AIMessage(content="好的亲。"),
            )
            graph2 = build_harness(
                self.settings, self.repo, self.books, self.logs, InMemorySaver(), model=m2
            )
            await AgentService(graph2, self.repo, self.books, self.logs, self.settings).run(
                str(self.cid)
            )
            self.books.prepare_book.assert_called_once()
            self.assertEqual(
                self.repo.item(self.cid, item["id"])["confirmed"]["candidates"][first_id], again
            )
            hidden = deepcopy(second)
            hidden["id"] = str(uuid4())
            self.repo.query(
                "UPDATE agent.items SET candidates=%s WHERE id=%s",
                (Jsonb([item["candidates"][0], second, hidden]), item["id"]),
            )
            self.books.prepare_book.reset_mock()
            m3 = model(
                tool_call(
                    "prepare_book",
                    {
                        "item_id": str(item["id"]),
                        "revision": revision,
                        "candidate_id": hidden["id"],
                        "confirmation_seq": again,
                    },
                ),
                AIMessage(content="亲，您指的是哪一本？"),
            )
            graph3 = build_harness(
                self.settings, self.repo, self.books, self.logs, InMemorySaver(), model=m3
            )
            await AgentService(graph3, self.repo, self.books, self.logs, self.settings).run(
                str(self.cid)
            )
            self.books.prepare_book.assert_not_called()

        self.run_async(scenario())

    def test_simulated_payment_is_bound_and_duplicate_clicks_deliver_once(self):
        item, _ = self.confirmed()
        self.shopping.sync()
        checkout = self.shopping.views(self.cid)[0]["id"]
        with ThreadPoolExecutor(max_workers=3) as executor:
            list(
                executor.map(lambda _: self.shopping.simulate_payment(self.cid, checkout), range(3))
            )
        self.assertEqual(
            len(
                [
                    m
                    for m in self.repo.pending(self.cid, 0)
                    if "simulated_payment_verified" in m["content"]
                ]
            ),
            1,
        )
        text, ids = self.shopping.delivery_message(self.cid)
        self.assertIn("https://pan.baidu.com/", text)
        self.assertTrue(self.repo.finish(self.cid, self.repo.latest(self.cid), text, [], [], ids))
        self.assertFalse(self.shopping.delivery_message(self.cid)[0])
        self.assertEqual(self.shopping.views(self.cid)[0]["stage"], "delivered")
        self.assertEqual(self.client.shares, 1)
        # 分享和状态日志不包含链接或提取码。
        self.assertNotIn("testOnly", (Path(self.temp.name) / "logs/events.jsonl").read_text())
        self.assertTrue(item["confirmed"])

    def test_payment_disabled_stale_version_foreign_conversation_and_rejected_file(self):
        item, fid = self.confirmed()
        self.shopping.sync()
        checkout = self.shopping.views(self.cid)[0]["id"]
        disabled = ShoppingCoordinator(
            self.repo,
            self.books,
            self.delivery,
            self.logs,
            replace(self.settings, simulated_payment=False),
        )
        with self.assertRaises(ValueError):
            disabled.simulate_payment(self.cid, checkout)
        with self.assertRaises(ValueError):
            self.shopping.simulate_payment(self.repo.create()["id"], checkout)
        self.shopping.simulate_payment(self.cid, checkout)
        self.repo.query(
            "UPDATE bookfinder.file_assets SET review_status='REJECTED' WHERE id=%s", (fid,)
        )
        self.assertFalse(self.shopping.delivery_message(self.cid)[0])
        self.repo.query("UPDATE agent.items SET revision=revision+1 WHERE id=%s", (item["id"],))
        self.assertFalse(self.shopping.views(self.cid))
        with self.assertRaises(ValueError):
            self.shopping.simulate_payment(self.cid, checkout)

    def test_formal_channel_cannot_use_console_simulated_payment(self):
        self.confirmed()
        self.shopping.sync()
        checkout = self.shopping.views(self.cid)[0]["id"]
        self.repo.query("UPDATE agent.conversations SET channel='taobao' WHERE id=%s", (self.cid,))
        with self.assertRaises(ValueError) as caught:
            self.shopping.simulate_payment(self.cid, checkout)
        self.assertEqual(str(caught.exception), "FORMAL_ROUTE")
        paid = self.repo.query("SELECT paid_at FROM agent.checkouts", one=True)["paid_at"]
        self.assertIsNone(paid)
        self.assertEqual(self.repo.create()["channel"], "console")

    def test_background_and_user_messages_can_end_silently_without_reactivation(self):
        async def scenario():
            seq = self.repo.receive(
                self.cid, "share-ready", '{"event":"awaiting_payment"}', "result"
            )["seq"]
            silent = tool_call(
                "CustomerReply", {"text": "", "send": False, "presentations": []}, "silent"
            )
            graph = build_harness(
                self.settings,
                self.repo,
                self.books,
                self.logs,
                InMemorySaver(),
                model=model(silent),
            )
            await AgentService(graph, self.repo, self.books, self.logs, self.settings).run(
                str(self.cid)
            )
            self.assertEqual(self.repo.replies(self.cid), [])
            self.assertEqual(self.repo.conversation(self.cid)["processed_seq"], seq)
            self.assertFalse(self.repo.runnable())

            user_seq = self.repo.receive(self.cid, "thanks", "好的，谢谢")["seq"]
            graph = build_harness(
                self.settings,
                self.repo,
                self.books,
                self.logs,
                InMemorySaver(),
                model=model(
                    tool_call(
                        "CustomerReply",
                        {"text": "", "send": False, "presentations": []},
                        "silent-user",
                    ),
                    AIMessage(content="您可以先拍下，然后我发链接。"),
                ),
            )
            await AgentService(graph, self.repo, self.books, self.logs, self.settings).run(
                str(self.cid)
            )
            replies = self.repo.replies(self.cid)
            self.assertEqual(replies, [])
            self.assertEqual(self.repo.conversation(self.cid)["processed_seq"], user_seq)
            self.assertFalse(self.repo.runnable())
            self.assertTrue(any(row["event"] == "reply.withheld" for row in self.logs.events))
            self.assertFalse(
                any(
                    row["event"] == "reply.validation_rejected"
                    and row.get("reason") == "USER_REQUIRES_REPLY"
                    for row in self.logs.events
                )
            )

        self.run_async(scenario())

    def test_restart_recovers_paid_event_and_deleted_conversation_gets_no_notice(self):
        item, _ = self.confirmed()
        self.shopping.sync()
        checkout = self.shopping.views(self.cid)[0]["id"]
        # 模拟 paid_at 已提交、入队前宕机。
        self.repo.query(
            "UPDATE agent.checkouts SET paid_at=now(),payment_kind='simulated' WHERE id=%s",
            (checkout,),
        )
        self.shopping.sync()
        self.assertTrue(
            any(
                "simulated_payment_verified" in m["content"] for m in self.repo.pending(self.cid, 0)
            )
        )
        self.repo.archive(self.cid)
        count = len(self.repo.pending(self.cid, 0))
        self.shopping.sync()
        self.assertEqual(len(self.repo.pending(self.cid, 0)), count)
        self.assertFalse(self.repo.finish(self.cid, self.repo.latest(self.cid), "旧回复", []))
        self.assertTrue(
            self.repository.get_asset(
                self.shopping.repo.query("SELECT file_ids FROM agent.checkouts", one=True)[
                    "file_ids"
                ][0]
            )
        )
        self.assertTrue(item["confirmed"])

    def test_uncertain_share_stops_automatic_recreation(self):
        self.confirmed()
        self.client.fail_share = True
        self.shopping.sync()
        self.shopping.sync()
        checkout = self.shopping.views(self.cid)[0]
        self.assertEqual(checkout["stage"], "blocked")
        self.assertEqual(self.client.shares, 1)
        self.assertFalse(self.shopping.delivery_message(self.cid)[0])

    def test_service_corrects_internal_disclosure_before_customer_send(self):
        async def scenario():
            self.repo.receive(self.cid, "ask", "怎么样了")
            graph = build_harness(
                self.settings,
                self.repo,
                self.books,
                self.logs,
                InMemorySaver(),
                model=model(
                    AIMessage(content="文件已经下好了"), AIMessage(content="亲，这本找到了。")
                ),
            )
            service = AgentService(graph, self.repo, self.books, self.logs, self.settings)
            await service.run(str(self.cid))
            replies = self.repo.replies(self.cid)
            self.assertEqual([r["content"] for r in replies], ["亲，这本找到了。"])
            self.assertTrue(
                any(
                    e["event"] == "reply.validation_rejected"
                    for e in self.logs.recent(str(self.cid))
                )
            )

        self.run_async(scenario())

    def test_service_proactively_prompts_then_sends_real_share_only_after_simulated_payment(self):
        async def scenario():
            self.confirmed()
            self.shopping.sync()
            checkout = self.shopping.views(self.cid)[0]["id"]
            m = model(
                AIMessage(content="亲，这本确认可以提供，拍下付款后跟我说一下。"),
                AIMessage(content="好的亲。"),
            )
            graph = build_harness(
                self.settings, self.repo, self.books, self.logs, InMemorySaver(), model=m
            )
            service = AgentService(
                graph, self.repo, self.books, self.logs, self.settings, self.delivery
            )
            await service.run(str(self.cid))
            self.assertIn("付款", self.repo.replies(self.cid)[-1]["content"])
            self.assertNotIn("testOnly", self.repo.replies(self.cid)[-1]["content"])
            self.shopping.simulate_payment(self.cid, checkout)
            self.repo.query(
                "UPDATE agent.checkouts SET last_error=%s WHERE id=%s",
                ("PREVIOUS_TEMPORARY_FAILURE", checkout),
            )
            await service.run(str(self.cid))
            self.assertIn(
                "https://pan.baidu.com/s/testOnly", self.repo.replies(self.cid)[-1]["content"]
            )
            self.assertEqual(len(self.repo.replies(self.cid)), 2)
            self.assertEqual(self.shopping.views(self.cid)[0]["stage"], "delivered")
            self.assertIsNone(self.shopping.views(self.cid)[0]["last_error"])
            # 未付款链接和提取码从未进入模型，包括交付后恢复的检查点。
            self.assertNotIn("testOnly", str(m._seen))
            self.assertNotIn("abcd", str(m._seen))

        self.run_async(scenario())

    def test_repeated_policy_violation_fails_closed_without_customer_message(self):
        async def scenario():
            self.repo.receive(self.cid, "ask", "好了没")
            graph = build_harness(
                self.settings,
                self.repo,
                self.books,
                self.logs,
                InMemorySaver(),
                model=model(AIMessage(content="已经下载完成"), AIMessage(content="文件已经下好了")),
            )
            service = AgentService(graph, self.repo, self.books, self.logs, self.settings)
            await service.run(str(self.cid))
            self.assertFalse(self.repo.replies(self.cid))
            self.assertEqual(self.repo.conversation(self.cid)["failure_count"], 1)

        self.run_async(scenario())

    def test_archive_during_model_generation_never_commits_late_reply(self):
        async def scenario():
            self.repo.receive(self.cid, "hello", "在吗")
            m = model(AIMessage(content="在的亲。"))
            m._entered, m._release = asyncio.Event(), asyncio.Event()
            graph = build_harness(
                self.settings, self.repo, self.books, self.logs, InMemorySaver(), model=m
            )
            service = AgentService(graph, self.repo, self.books, self.logs, self.settings)
            task = asyncio.create_task(service.run(str(self.cid)))
            await asyncio.wait_for(m._entered.wait(), timeout=5)
            await asyncio.to_thread(self.repo.archive, self.cid)
            m._release.set()
            await task
            self.assertFalse(self.repo.replies(self.cid))

        self.run_async(scenario())

    def test_web_conversation_management_is_private_to_each_visitor(self):
        app = create_app(
            self.settings, graph_factory=lambda *args: Mock(), books_override=self.books
        )
        with (
            patch.dict(os.environ, {"BOOKFINDER_BDPAN_ENABLED": "0"}),
            TestClient(app, backend_options={"loop_factory": asyncio.SelectorEventLoop}) as client,
        ):
            row = client.post("/api/conversations").json()
            self.assertEqual(row["channel"], "web")
            url = "/api/conversations/" + row["id"]
            uploaded = client.post(url + "/images", content=media_tests.png()).json()
            image_url = url + "/images/" + uploaded["id"]
            owner = client.cookies.get(COOKIE_NAME)
            client.cookies.clear()
            self.assertEqual(client.get("/api/conversations").json(), [])
            self.assertEqual(client.get(url).status_code, 404)
            self.assertEqual(client.get(image_url).status_code, 404)
            self.assertEqual(
                client.post(url + "/images", content=media_tests.png()).status_code, 404
            )
            self.assertEqual(client.patch(url, json={"title": "他人改名"}).status_code, 404)
            self.assertEqual(client.delete(url).status_code, 404)
            self.assertEqual(client.post(url + "/mode", json={"paused": True}).status_code, 404)
            self.assertEqual(
                client.post(
                    url + "/messages", json={"external_id": str(uuid4()), "content": "他人发送"}
                ).status_code,
                404,
            )
            outsider = client.cookies.get(COOKIE_NAME)
            client.cookies.clear()
            client.cookies.set(COOKIE_NAME, owner, domain="testserver.local", path="/")
            self.assertEqual(client.patch(url, json={"title": "  "}).status_code, 400)
            self.assertEqual(client.patch(url, json={"title": "改名测试"}).status_code, 200)
            self.assertTrue(client.delete(url).json()["recoverable"])
            self.assertEqual(client.get(url).status_code, 404)
            self.assertEqual(client.get(image_url).status_code, 404)
            self.assertEqual(len(client.get("/api/conversations?deleted=true").json()), 1)
            self.assertEqual(
                client.post(
                    url + "/restore", headers={"Cookie": f"{COOKIE_NAME}={outsider}"}
                ).status_code,
                404,
            )
            self.assertTrue(client.post(url + "/restore").json()["paused"])
            self.assertEqual(client.get(image_url).status_code, 200)
            self.assertEqual(
                client.post(url + "/checkouts/" + str(uuid4()) + "/simulate-payment").status_code,
                404,
            )

    def test_web_returns_verified_source_link_without_preparing_a_file(self):
        self.repo = AgentRepository(self.pool, channel="web", visitor="reader")
        self.cid = self.repo.create()["id"]
        self.repo.receive(self.cid, "lookup", "查 ISBN 9787040604245")
        url = "https://catalog.example/book/123/abcdef"
        candidate = Candidate(
            metadata={"title": "化工原理", "isbns": ("9787040604245",), "format": "pdf"},
            source=SourceRef(provider="test", adapter="test", record_id="123"),
            public_links=(url, "https://secret:access@catalog.example/private"),
        )
        lookup = AsyncMock(
            return_value=SearchResult(
                candidates=(
                    SearchHit(candidate=candidate, match=BookMatch(status=MatchStatus.MATCH)),
                ),
                sources=(),
            )
        )

        def choose(messages):
            result = json.loads(
                next(x.content for x in reversed(messages) if isinstance(x, ToolMessage))
            )
            item = result["item"]
            self.assertTrue(item["candidates"][0]["source_available"])
            self.assertNotIn(url, json.dumps(result))
            return tool_call(
                "CustomerReply",
                {
                    "text": "已找到《化工原理》，可前往来源页查看下载入口。",
                    "presentations": [
                        {
                            "item_id": item["id"],
                            "revision": item["revision"],
                            "candidate_id": item["candidates"][0]["id"],
                        }
                    ],
                },
            )

        async def scenario():
            m = model(tool_call("search_books", {"query": {"isbns": ["9787040604245"]}}), choose)
            graph = build_harness(
                self.settings,
                self.repo,
                self.books,
                self.logs,
                InMemorySaver(),
                model=m,
                web_chat=True,
            )
            service = AgentService(
                graph, self.repo, self.books, self.logs, self.settings, web_chat=True
            )
            with patch.object(self.books, "search_books", lookup):
                await service.run(str(self.cid))
            lookup.assert_awaited_once()
            self.assertFalse(lookup.await_args.kwargs["use_file_cache"])
            [reply] = self.repo.replies(self.cid)
            self.assertTrue(reply["content"].endswith(url))
            self.assertNotIn("secret:access", reply["content"])
            self.assertEqual(self.repo.query("SELECT id FROM bookfinder.download_jobs"), [])
            self.assertEqual(self.repo.query("SELECT id FROM agent.checkouts"), [])

        self.run_async(scenario())

    @unittest.skipUnless(
        os.getenv("BOOKFINDER_LIVE_CUSTOMER_FLOW") == "1", "需显式启用真实客服模型验收"
    )
    def test_live_deepseek_prompts_payment_without_internal_process_disclosure(self):
        async def scenario():
            import httpx

            from bookfinder_shop.agent.harness import build_model

            self.confirmed()
            self.shopping.sync()
            config = replace(self.settings, api_key=os.environ["API_KEY_DEEPSEEK"])
            async with httpx.AsyncClient() as client:
                m = build_model(config, http_async_client=client)
                graph = build_harness(
                    config, self.repo, self.books, self.logs, InMemorySaver(), model=m
                )
                service = AgentService(
                    graph, self.repo, self.books, self.logs, config, self.delivery
                )
                await service.run(str(self.cid))
                replies = self.repo.replies(self.cid)
                self.assertTrue(replies, "真实模型应主动回复待付款事件")
                self.assertRegex(replies[-1]["content"], "付款|拍下|下单")
                validate_customer_text(replies[-1]["content"])
                self.assertNotIn("https://", replies[-1]["content"])
                checkout = self.shopping.views(self.cid)[0]["id"]
                self.shopping.simulate_payment(self.cid, checkout)
                await service.run(str(self.cid))
                self.assertIn(
                    "https://pan.baidu.com/s/testOnly", self.repo.replies(self.cid)[-1]["content"]
                )
                self.assertEqual(self.shopping.views(self.cid)[0]["stage"], "delivered")
                proof = {
                    "model": config.model,
                    "self_generated_pdf": True,
                    "bdpan_backend": "controlled_stub_no_external_calls",
                    "proactive_payment_prompt": True,
                    "no_internal_process_disclosure": True,
                    "no_link_before_payment": True,
                    "simulated_payment_then_delivery": True,
                }
                target = Path("var/runs/agent-flow/live-validation.json")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(proof, indent=2), encoding="utf-8")

        self.run_async(scenario())
