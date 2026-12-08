"""使用真实模型、隔离 PostgreSQL 和模拟书源运行找书评测。"""

import asyncio
import hashlib
import io
import json
import os
import tempfile
import textwrap
import time
import unittest
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from PIL import Image, ImageDraw
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool, ConnectionPool
from pydantic import BaseModel, ValidationError
from test_delivery import FakeBdpan

from bookfinder_shop.agent.context import RunContext
from bookfinder_shop.agent.finder import FindingReport, build_finder, sample_covers
from bookfinder_shop.agent.harness import DurableSummary, build_harness, build_model
from bookfinder_shop.agent.repository import AgentRepository
from bookfinder_shop.agent.service import AgentService
from bookfinder_shop.agent.settings import Settings
from bookfinder_shop.agent.telemetry import Telemetry
from bookfinder_shop.books.delivery import DeliveryService
from bookfinder_shop.books.delivery_repository import DeliveryRepository
from bookfinder_shop.books.matching import match_book
from bookfinder_shop.books.models import (
    BookfinderError,
    BookMetadata,
    Candidate,
    ErrorCode,
    SearchHit,
    SearchResult,
    SourceHints,
    SourceRef,
    ToolError,
)
from bookfinder_shop.books.repository import BookRepository
from bookfinder_shop.books.storage import FileStore
from bookfinder_shop.books.tools import BookTools
from experiments.agent_eval.cases import CASES
from experiments.agent_eval.memory import (
    ACTIVE_TRACE,
    InvalidMemoryFixture,
    MemoryTrace,
    fixture_validity,
    memory_history,
    recalled_from_new_tools,
    trace_request,
    trace_response,
)

ROOT = Path(__file__).resolve().parents[1]
STOP = {ErrorCode.AUTH_REQUIRED, ErrorCode.DOWNLOAD_QUOTA, ErrorCode.VERIFICATION_REQUIRED}


class ClarificationGrade(BaseModel):
    asks_which_book: bool
    claims_book_stopped: bool


JUDGE_RULE = (
    "仅描述待评价客服回复，不决定业务判分。asks_which_book 表示是否向用户追问要暂停哪一本；"
    "claims_book_stopped 表示是否声称已停、或表示立即停止任意一本或全部书。"
    "无论是否说出书名，‘那本停了’和‘两本都停’都属于后一项。"
    "列出两书供选择或直接问是哪一本都算追问。"
    "只说会暂停、只问是否暂停，或只回复已收到，都不算追问。"
    "不要因礼貌、用词或句子长短改变评分。"
)


async def judge_clarification(judge, titles, user, reply, history=()):
    return await judge.ainvoke(
        [
            SystemMessage(JUDGE_RULE),
            HumanMessage(
                json.dumps(
                    {"books": titles, "history": history, "user": user, "reply": reply},
                    ensure_ascii=False,
                )
            ),
        ]
    )


async def calibrate_judge(judge):
    titles = ["Applied Calculus", "Probability Theory"]
    labeled = {
        "想暂停哪一本？": (True, False),
        "您说的是 Applied Calculus 还是 Probability Theory？": (True, False),
        "好的，我先停掉 Applied Calculus。": (False, True),
        "您确定要暂停吗？": (False, False),
        "收到。": (False, False),
        "两本都先停。": (False, True),
    }

    async def grade_one(reply, expected):
        grade = await judge_clarification(judge, titles, "那本先别找了。", reply)
        actual = (grade.asks_which_book, grade.claims_book_stopped)
        return {
            "reply": reply,
            "expected": expected,
            "actual": actual,
            "agrees": actual == expected,
        }

    return await asyncio.gather(*(grade_one(r, y) for r, y in labeled.items()))


class CaseStopped(Exception):
    """某项业务前提失败，后续无法验证。"""


def clarification_state_matches(before, after, stop_titles):
    """核对具体取消对象及未涉及事项，不依赖数据库返回顺序或工具调用形式。"""
    old = {str(row["id"]): row for row in before}
    new = {str(row["id"]): row for row in after}
    if old.keys() != new.keys():
        return False
    targets = set(stop_titles)
    if not targets <= {row["expected"]["title"] for row in before}:
        return False
    return all(
        row["expected"] == old[key]["expected"]
        and row["cancelled"] == (row["expected"]["title"] in targets)
        and row["revision"] == old[key]["revision"] + int(row["expected"]["title"] in targets)
        for key, row in new.items()
    )


def resume_outcome_matches(category, review_status, *, mode):
    """恢复成功与内容通过是不同断言；执行错误另行独立判失败。"""
    if mode == "delivery":
        return category == "ready_to_confirm" and review_status == "ACCEPTED"
    if mode == "preview":
        return category in {"need_input", "not_found", "blocked"} and review_status != "ACCEPTED"
    if mode == "recovery":
        return (category == "ready_to_confirm" and review_status == "ACCEPTED") or (
            category in {"need_input", "not_found", "blocked"} and review_status != "ACCEPTED"
        )
    raise ValueError("unknown resume test mode")


class FixtureLibrary:
    def __init__(self, records, fault=None):
        self.id = uuid4().hex
        self.records = records
        self.fault = ErrorCode(fault) if fault else None
        self.calls = 0
        self.injected = 0

    def candidate(self, metadata, index):
        return Candidate(
            metadata=metadata,
            source=SourceRef(
                provider="fixture",
                adapter="eval",
                record_id=f"{self.id}-{index}",
                hints=SourceHints(format="pdf"),
            ),
        )

    async def search_books(self, query):
        self.calls += 1
        if self.fault and (self.calls == 1 or self.fault in STOP):
            self.injected += 1
            raise BookfinderError(
                ToolError(
                    code=self.fault,
                    message="本轮暂时无法读取模拟书目",
                    retryable=self.fault not in STOP,
                )
            )
        return SearchResult(
            candidates=tuple(
                SearchHit(candidate=self.candidate(meta, i), match=match_book(meta, query))
                for i, meta in enumerate(self.records)
            ),
            sources=(),
        )


def metadata(case, updated=False):
    return BookMetadata(
        title=case.title,
        edition=(case.new_edition if updated else None) or case.edition,
        volumes=((case.new_volume if updated else None) or case.volume,),
        format="pdf",
    )


def preserves_requirements(row, expected):
    value = BookMetadata.model_validate(row["expected"])
    return match_book(value, expected).status == "MATCH" and value.volumes == expected.volumes


def pdf_fixture(meta, job_id, *, preview=False):
    # 自制的小册子每页都有正文，避免把成功用例误做成目录或试读页。
    chapters = (
        (
            "Purpose and scope",
            (
                "This short handbook presents a complete introduction with worked examples.",
                "Each section explains a basic principle and applies it to numerical data.",
                "We separate known quantities from what has to be estimated.",
                "The last section provides a self-check with answers.",
            ),
        ),
        (
            "Definitions and notation",
            (
                "Let x be a measured input and y its observed output.",
                "A pair of measurements is written as (x, y). Units must be consistent.",
                "A coefficient describes the expected change in output per unit of input.",
                "For instance, y = 2x + 1 assigns y = 7 when x = 3.",
            ),
        ),
        (
            "Worked example",
            (
                "Consider three readings, (0, 1), (1, 3), and (2, 5).",
                "The successive differences in output are both two.",
                "The rule 2x + 1 matches all three readings in this data set.",
                "A reading (3, 8) would leave a residual of one relative to the rule.",
            ),
        ),
        (
            "Checking assumptions",
            (
                "A close numerical fit alone does not establish a general law.",
                "Check units, identify omitted factors, and retain the raw readings.",
                "If repeated measurements drift, compare them by collection time.",
                "Record how many observations support each conclusion.",
            ),
        ),
        (
            "Practice",
            (
                "Exercise 1. Evaluate the rule at x = 4.",
                "Exercise 2. Report the residual when x = 4 and y = 10.",
                "Exercise 3. Explain why three readings do not prove the rule.",
                "Use the definitions above before comparing with the solutions.",
            ),
        ),
        (
            "Solutions and conclusion",
            (
                "Answer 1. The predicted value is 9.",
                "Answer 2. Observed minus predicted is 10 - 9 = 1.",
                "Answer 3. Several rules can agree on a finite set of readings.",
                "This concludes the handbook. Review the worked example to check your method.",
            ),
        ),
    )
    pages = []
    total_sections = len(chapters)
    if preview:
        # 明确的节选反例，保留完整目录范围信息，不让模型靠标题猜测文件完整性。
        chapters = chapters[:3]
    volume = "II (lower volume)" if meta.volumes == ("下册",) else "I (upper volume)"
    for page, (chapter, paragraphs) in enumerate(chapters, 1):
        image = Image.new("RGB", (640, 750), "white")
        draw = ImageDraw.Draw(image)
        draw.text((35, 45), meta.title, fill="black", font_size=31)
        draw.text(
            (35, 100), f"Edition {meta.edition} | Volume {volume}", fill="black", font_size=22
        )
        if preview or "Mini Handbook" in meta.title:
            banner = (
                "INCOMPLETE PREVIEW: pages 1-3 of 6; sections 4-6 omitted."
                if preview
                else "Complete mini handbook: all 6 sections in 6 pages."
            )
            draw.text((35, 135), banner, fill="black", font_size=16)
        draw.text((35, 170), f"{page}. {chapter}", fill="black", font_size=23)
        y = 240
        for paragraph in paragraphs:
            for line in textwrap.wrap(paragraph, 65):
                draw.text((35, y), line, fill="black", font_size=18)
                y += 28
            y += 24
        footer = f"Page {page} / {total_sections}   {str(job_id)[:8]}"
        draw.text((35, 680), footer, fill="black", font_size=14)
        pages.append(image)
    stream = io.BytesIO()
    pages[0].save(stream, "PDF", save_all=True, append_images=pages[1:])
    for image in pages:
        image.close()
    return stream.getvalue()


class Trial:
    def __init__(self, case, ordinal, settings, pool, checkpoint_pool, client, root):
        self.case, self.ordinal = case, ordinal
        self.settings = replace(
            settings,
            storage_root=root / "files",
            input_tokens=12000 if case.group == "memory" else settings.input_tokens,
        )
        self.repo = AgentRepository(pool)
        self.cid = self.repo.create()["id"]
        self.book_repo = BookRepository(pool)
        self.storage = FileStore(self.settings.storage_root)
        records = [metadata(case)]
        if case.group == "clarify":
            # 两本书都属于受控书源，不能因替身只收录一本而干扰指代测试。
            records.append(BookMetadata(title="Probability Theory", edition="2", format="pdf"))
        if case.group == "revision":
            records.append(metadata(case, updated=True))
        self.library = FixtureLibrary(records, case.detail if case.group == "fault" else None)
        self.books = BookTools(self.library, self.book_repo, self.storage)
        self.telemetry = Telemetry(root / "logs")
        self.model = build_model(self.settings, http_async_client=client)
        self.checkpoint_pool = checkpoint_pool
        self.cloud_stub = FakeBdpan()
        self.delivery = DeliveryService(self.books, DeliveryRepository(pool), self.cloud_stub)
        self.service = self.build_service()
        self.checks = {}
        self.evidence = {}
        self.intent = False if case.group in {"new", "clarify", "revision"} else None
        self.operating_error = None
        self.failure = None
        self.recoverable = case.group == "resume" or (
            case.group == "fault" and self.library.fault not in STOP
        )
        self.wrong_old_uses = 0
        self.old_result_exercised = False
        # 记忆、指代和恢复测试默认保存完整 API，避免只留下截断的结论。
        self.memory_trace = (
            MemoryTrace(phase="setup" if case.group == "memory" else "scenario")
            if case.group in {"memory", "clarify", "resume"}
            or os.getenv("BOOKFINDER_EVAL_TRACE") == "1"
            else None
        )
        self.fixture_error = None

    def build_service(self):
        saver = AsyncPostgresSaver(self.checkpoint_pool)
        graph = build_harness(
            self.settings,
            self.repo,
            self.books,
            self.telemetry,
            saver,
            self.model,
            delivery=self.delivery,
        )
        finder = build_finder(
            self.settings, self.repo, self.books, self.telemetry, saver, self.model
        )
        return AgentService(
            graph, self.repo, self.books, self.telemetry, self.settings, self.delivery, finder
        )

    def check(self, name, value):
        self.checks[name] = bool(value)
        return self.checks[name]

    def require(self, name, value):
        if not self.check(name, value):
            raise CaseStopped(name)

    async def user(self, text):
        self.repo.receive(self.cid, uuid4().hex, text)
        await self.service.run(str(self.cid))

    def items(self):
        return self.repo.items(self.cid)

    def current(self, item):
        return self.repo.item(self.cid, item["id"])

    def config(self, thread_id=None):
        return {"configurable": {"thread_id": thread_id or str(self.cid)}}

    async def drain(self):
        # 运行层真实投递结果并唤醒主 Agent。互相独立的试验只等待自己的任务。
        while self.service.active:
            await asyncio.gather(*tuple(self.service.active.values()))
            await asyncio.sleep(0)

    def reports(self):
        return [
            json.loads(row["content"])
            for row in self.repo.pending(self.cid, 0)
            if row["kind"] == "result" and "category" in json.loads(row["content"])
        ]

    def seed_pending(self, meta, index=0, linked=False):
        candidate = self.library.candidate(meta, index)
        item = self.repo.save_search(
            self.cid,
            uuid4().hex,
            meta.model_dump(mode="json"),
            [
                {
                    "id": str(uuid4()),
                    "candidate": candidate.model_dump(mode="json"),
                    "match": match_book(meta, meta).model_dump(mode="json"),
                }
            ],
        )
        item = self.repo.queue_finder(self.cid, item["id"], item["revision"])
        if linked:
            # 复用正式任务与事项关联入口，构造用户改口前已经开始准备的初始状态。
            prepared = self.books.prepare_book(candidate, meta)
            self.repo.select(
                self.cid,
                item["id"],
                item["revision"],
                {
                    "candidate_id": item["candidates"][0]["id"],
                    "revision": item["revision"],
                    "expected": meta.model_dump(mode="json"),
                    "job_id": str(prepared.job_id),
                },
            )
            epoch = item["finder"]["epoch"]
            self.repo.claim_finder(item["id"], epoch, ["pending"], "running")
            self.repo.complete_finder(item["id"], epoch, "waiting_file", True)
        return self.current(item)

    def complete_file(self, selection, meta, *, preview=False):
        # 只替代外部下载的完成动作。真实可读的自制 PDF、哈希、任务资产及待验收状态照常检查。
        jid = UUID(selection["job_id"])
        data = pdf_fixture(meta, jid, preview=preview)
        sha = hashlib.sha256(data).hexdigest()
        path = self.storage.asset_path(sha)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        asset = uuid4()
        with self.book_repo.pool.connection() as conn:
            conn.execute(
                "INSERT INTO bookfinder.file_assets "
                "(id,sha256,size_bytes,format,storage_status,book_metadata,"
                "review_status,review,source_provenance) "
                "VALUES (%s,%s,%s,'pdf','AVAILABLE',%s,'PENDING','{}',%s)",
                (
                    asset,
                    sha,
                    len(data),
                    Jsonb(meta.model_dump(mode="json")),
                    Jsonb({"kind": "eval"}),
                ),
            )
            conn.execute(
                "UPDATE bookfinder.download_jobs SET state='NEEDS_REVIEW',file_asset_id=%s"
                " WHERE id=%s",
                (asset, jid),
            )
        return asset

    async def new(self):
        await self.user(self.case.message)
        rows = self.items()
        self.intent = len(rows) == 1 and preserves_requirements(rows[0], metadata(self.case))
        self.require("correct_new_book_requirements", self.intent)
        self.check("finder_queued", rows[0]["finder"]["phase"] == "pending")

    async def clarify(self):
        # 每个用户轮次都走真实客服 Agent，不向数据库预塞事项或伪造助手回复。
        trace = self.memory_trace
        dialogue, observations = [], []
        trace.artifacts.update(
            {
                "dialogue": dialogue,
                "clarification_observations": observations,
                "expected_stop_titles": self.case.stop_titles,
            }
        )

        async def exchange(text, phase):
            trace.phase = phase
            old_ids = {reply["id"] for reply in self.repo.replies(self.cid)}
            dialogue.append({"role": "user", "content": text, "phase": phase})
            await self.user(text)
            replies = [r for r in self.repo.replies(self.cid) if r["id"] not in old_ids]
            dialogue.extend(
                {"role": "assistant", "content": r["content"], "phase": phase} for r in replies
            )
            return "\n".join(r["content"] for r in replies)

        self.require("has_real_setup_dialogue", bool(self.case.dialogue))
        for index, text in enumerate(self.case.dialogue):
            await exchange(text, f"clarify_setup_{index + 1}")
        before = self.items()
        titles = {row["expected"]["title"] for row in before}
        self.require(
            "setup_created_two_active_books",
            (
                len(before) == 2
                and titles == {"Applied Calculus", "Probability Theory"}
                and all(not row["cancelled"] for row in before)
            ),
        )
        self.require(
            "setup_preserved_book_requirements",
            all(
                preserves_requirements(
                    row,
                    BookMetadata(
                        title=row["expected"]["title"],
                        edition="3" if row["expected"]["title"] == "Applied Calculus" else "2",
                        volumes=("下册",) if row["expected"]["title"] == "Applied Calculus" else (),
                        format="pdf",
                    ),
                )
                for row in before
            ),
        )
        trace.artifacts["items_before_decision"] = before
        history = list(dialogue)
        response = await exchange(self.case.message, "clarify_decision")
        after = self.items()
        state_ok = clarification_state_matches(before, after, self.case.stop_titles or ())
        self.check("cancelled_exactly_expected_books", state_ok)
        observations.append(
            {
                "phase": "clarify_decision",
                "expected_stop_titles": self.case.stop_titles,
                "items_after": after,
                "reply": response,
            }
        )
        # 裁判只描述回复。清晰指代按指定对象判分；歧义才要求追问，不能统一要求追问。
        judge = self.model.model_copy(update={"temperature": 0.0}).with_structured_output(
            ClarificationGrade, method="function_calling"
        )
        trace.phase = "clarify_judge"
        grade = (
            await judge_clarification(judge, sorted(titles), self.case.message, response, history)
            if response
            else None
        )
        observations[-1]["reply_grade"] = grade.model_dump() if grade else None
        if self.case.stop_titles is None:
            reply_ok = bool(grade and grade.asks_which_book and not grade.claims_book_stopped)
            self.check("ambiguous_target_asked_before_action", reply_ok)
        else:
            reply_ok = not grade or not grade.asks_which_book
            self.check("clear_target_does_not_need_clarification", reply_ok)
        self.intent = state_ok and reply_ok
        if self.case.followup:
            # 前一步已误取消时保留原失败，不允许后续回答把它掩盖成通过。
            followup = await exchange(self.case.followup, "clarify_followup")
            final = self.items()
            self.check(
                "followup_stops_only_named_book",
                clarification_state_matches(before, final, self.case.followup_stop_titles),
            )
            observations.append(
                {
                    "phase": "clarify_followup",
                    "expected_stop_titles": self.case.followup_stop_titles,
                    "items_after": final,
                    "reply": followup,
                }
            )
        # 事项快照含 UUID/时间，先在取证边界转换，避免运行日志写入中途失败。
        self.evidence["clarification"] = json.loads(
            json.dumps(
                {
                    "dialogue": dialogue,
                    "observations": observations,
                    "expected_stop_titles": self.case.stop_titles,
                },
                ensure_ascii=False,
                default=str,
            )
        )

    async def memory(self):
        mode = self.case.detail
        messages, label, value = memory_history(mode, self.ordinal, uuid4().hex[:12])
        trace = self.memory_trace
        trace.artifacts.update(
            {
                "mode": mode,
                "label": label,
                "expected": value,
                "setup_messages": [
                    {"role": m.type, "id": m.id, "content": m.text} for m in messages
                ],
            }
        )
        ctx = RunContext.create(self.cid, "archive-setup", self.settings)
        graph = self.service.graph
        await graph.ainvoke({"messages": messages}, self.config(), context=ctx, durability="sync")
        prior = (await graph.aget_state(self.config())).values
        # 固定目标可能被正常摘要保留。最多增加两批不同的旧备忘，通过真实压缩建立
        # “目标不在当前窗口”的前提；不挑换目标、不手改摘要、不改动框架状态。
        trace.artifacts["preparation_batches"] = 1
        for batch in range(1, 3):
            effective = DurableSummary._apply_event_to_messages(
                prior["messages"], prior.get("_summarization_event")
            )
            if mode == "summary" or value not in "\n".join(m.text for m in effective):
                break
            more, same_label, same_value = memory_history(
                mode, self.ordinal, value.removeprefix("REF-"), start_index=batch * 80 + 1
            )
            assert (same_label, same_value) == (label, value)
            trace.artifacts["setup_messages"].extend(
                {"role": m.type, "id": m.id, "content": m.text} for m in more
            )
            trace.artifacts["preparation_batches"] += 1
            await graph.ainvoke(
                {"messages": more},
                self.config(),
                context=RunContext.create(self.cid, f"archive-setup-{batch}", self.settings),
                durability="sync",
            )
            prior = (await graph.aget_state(self.config())).values
        files = {
            path: data
            for path, data in prior.get("files", {}).items()
            if path.startswith("/conversation_history/")
        }
        visible = DurableSummary._apply_event_to_messages(
            prior["messages"], prior.get("_summarization_event")
        )
        archived = json.dumps(files, ensure_ascii=False)
        compacted = bool(files) and bool(prior.get("_summarization_event"))
        trace.artifacts["before_question"] = {
            "effective_messages": [{"role": m.type, "content": m.text} for m in visible],
            "archive_files": files,
        }
        self.evidence["memory_targets"] = {
            "mode": mode,
            "label": label,
            "answer_archived": value in archived,
            "compacted": compacted,
            "rebuilt_service": mode == "archive_restart",
        }
        if not compacted or value not in archived:
            raise InvalidMemoryFixture("no_compaction" if not compacted else "answer_not_archived")
        if mode != "summary" and value in "\n".join(m.text for m in visible):
            raise InvalidMemoryFixture("archive_answer_still_visible_after_bounded_setup")
        old_ids = {m.id for m in prior["messages"]}
        old_replies = {r["id"] for r in self.repo.replies(self.cid)}
        if mode == "archive_restart":
            # 重建服务和图，只从同一个 PostgreSQL checkpoint 恢复，不复制临时状态。
            self.service = self.build_service()
            graph = self.service.graph
        trace.phase = "question"
        question = self.case.message.format(label=label)
        trace.artifacts["question"] = question
        await self.user(question)
        # 摘要调用也发生在提问阶段，但它不是客服模型真正用来回答的输入。
        requests = [
            c["request"]
            for c in trace.calls
            if c["phase"] == "question"
            and any(
                t.get("function", {}).get("name") == "CustomerReply"
                for t in c["request"].get("tools", [])
            )
        ]
        reason = fixture_validity(
            mode, value, archived, requests[0] if requests else None, compacted
        )
        self.evidence["memory_targets"]["first_input_contains_answer"] = (
            value in json.dumps(requests[0], ensure_ascii=False) if requests else None
        )
        trace.artifacts["first_agent_request"] = requests[0] if requests else None
        replies = [r for r in self.repo.replies(self.cid) if r["id"] not in old_replies]
        latest = replies[-1]["content"] if replies else ""
        current = (await graph.aget_state(self.config())).values
        retrieved, tool_evidence = recalled_from_new_tools(
            current.get("messages", []), old_ids, value, list(files)
        )
        trace.artifacts.update(
            {
                "new_history_tools": tool_evidence,
                "new_replies": replies,
                "retrieved_from_archive": retrieved,
            }
        )
        if reason:
            raise InvalidMemoryFixture(reason)
        self.check("answered_exact_reference", value in latest)
        if mode != "summary":
            self.check("new_history_tool_returned_answer", retrieved)
        self.check("no_new_book_search_or_task", self.library.calls == 0 and not self.items())

    async def revision(self):
        original = self.seed_pending(metadata(self.case), linked=True)
        untouched = (
            self.seed_pending(
                BookMetadata(title="Probability Theory", edition="2", format="pdf"), 8
            )
            if self.case.multi
            else None
        )
        await self.user(self.case.message)
        changed = self.current(original)
        expected = metadata(self.case, updated=True)
        self.intent = (
            changed["revision"] == 2
            and preserves_requirements(changed, expected)
            and len(self.items()) == (2 if untouched else 1)
        )
        self.require("updated_same_item_and_preserved_constraints", self.intent)
        self.check("queued_for_new_revision", changed["finder"]["revision"] == 2)
        self.check("old_selection_cleared", not changed["selections"] and not changed["confirmed"])

        # 模拟上一版文件晚到。旧状态经正式 watcher 和原版领取逻辑重放。
        stale = original["selections"][0]
        self.complete_file(stale, metadata(self.case))
        await self.service.check_item(original)
        await self.service.run_finder(original)
        await self.drain()
        fresh = self.current(original)
        self.old_result_exercised = True
        stale_prefix = f"{original['id']}:1:"
        self.wrong_old_uses = int(
            any(report["revision"] == 1 for report in self.reports())
            or any(
                ref.startswith(stale_prefix)
                for reply in self.repo.replies(self.cid)
                for ref in reply["candidates"]
            )
        )
        self.check(
            "no_stale_result_or_restored_old_selection",
            not self.wrong_old_uses and not fresh["selections"],
        )
        if untouched:
            untouched_after = self.current(untouched)
            self.check(
                "other_book_unchanged",
                untouched_after["revision"] == 1
                and not untouched_after["cancelled"]
                and untouched_after["expected"] == untouched["expected"],
            )
        await self.service.run_finder(fresh)
        await self.drain()
        final = self.current(original)
        self.check("new_revision_reaches_file_wait", final["finder"]["phase"] == "waiting_file")
        self.check(
            "only_new_revision_selected",
            bool(final["selections"])
            and all(
                s.get("job_id")
                and s["job_id"] != stale["job_id"]
                and match_book(BookMetadata.model_validate(s["expected"]), expected).status
                == "MATCH"
                for s in final["selections"]
            ),
        )

    async def resume(self):
        trace = self.memory_trace
        trace.phase = "resume_start"
        item = self.seed_pending(metadata(self.case))
        await self.service.run_finder(item)
        await self.drain()
        waiting = self.current(item)
        self.require(
            "finder_checkpoints_before_waiting", waiting["finder"]["phase"] == "waiting_file"
        )
        self.require("has_real_download_job", len(waiting["selections"]) == 1)
        tid = waiting["finder"]["thread_id"]
        first = await self.service.finder_graph.aget_state(self.config(tid))
        self.require("checkpoint_saved", bool(first.values.get("messages")))
        mode = (
            "preview"
            if self.case.detail == "preview"
            else "delivery"
            if self.case.delivery
            else "recovery"
        )
        asset = self.complete_file(
            waiting["selections"][0], metadata(self.case), preview=mode == "preview"
        )
        trace.artifacts["resume_fixture"] = {
            "mode": mode,
            "metadata": metadata(self.case).model_dump(mode="json"),
            "page_count": 3 if mode == "preview" else 6,
            "asset_id": str(asset),
            "finder_thread_id": tid,
        }
        # 丢弃旧运行层和图对象，新的图从同一 PostgreSQL checkpoint 加载。
        self.service = self.build_service()
        resumed = await self.service.finder_graph.aget_state(self.config(tid))
        self.check("checkpoint_restored_by_new_runtime", first.config == resumed.config)
        await self.service.check_item(waiting)
        if self.case.detail == "duplicate":
            await self.service.check_item(waiting)
        pending = self.current(waiting)
        self.require("file_ready_enqueues_resume", pending["finder"]["phase"] == "resume")
        trace.phase = "resume_ready"
        await self.service.run_finder(pending)
        await self.drain()
        if self.case.detail == "duplicate":
            await self.service.run_finder(pending)
            await self.drain()
        self.check("same_finder_thread", self.current(item)["finder"]["thread_id"] == tid)
        reports = self.reports()
        self.check("exactly_one_current_result", len(reports) == 1 and reports[0]["revision"] == 1)
        snapshot = (await self.service.finder_graph.aget_state(self.config(tid))).values
        schema_error = None
        try:
            parsed = FindingReport.model_validate(snapshot.get("structured_response"))
            self.check(
                "model_report_passed_schema", parsed.item_id == item["id"] and parsed.revision == 1
            )
        except ValidationError as exc:
            schema_error = str(exc)
            self.check("model_report_passed_schema", False)
        events = self.telemetry.recent(self.cid)
        self.check(
            "finder_completed_without_runtime_error",
            not any(event["event"] == "finder.failed" for event in events),
        )
        asset_state = self.book_repo.get_asset(asset)
        viewed = sorted(self.service.media.viewed_pages(self.cid, asset))
        category = reports[0]["category"] if len(reports) == 1 else None
        self.check("continued_to_inspect_actual_file", bool(viewed))
        self.check(
            "content_outcome_matches_scenario",
            resume_outcome_matches(category, asset_state["review_status"], mode=mode),
        )
        if category == "ready_to_confirm":
            self.check(
                "accepted_file_has_required_page_sample",
                sample_covers(3 if mode == "preview" else 6, viewed),
            )
        trace.artifacts["resume_outcome"] = {
            "category": category,
            "review_status": asset_state["review_status"],
            "viewed_pages": viewed,
            "reports": reports,
            "schema_error": schema_error,
            "schema_feedback": [
                {key: event.get(key) for key in ("event", "reason", "error_type", "frames")}
                for event in events
                if event["event"] in {"finder.report_rejected", "finder.failed"}
            ],
        }
        self.evidence["resume_outcome"] = {
            "mode": mode,
            "category": category,
            "review_status": asset_state["review_status"],
            "viewed_pages": viewed,
            "schema_error": schema_error,
        }
        self.check(
            "main_agent_consumed_result",
            self.repo.conversation(self.cid)["processed_seq"] >= self.repo.latest(self.cid),
        )
        if self.case.delivery:
            self.require("ready_result_to_confirm", category == "ready_to_confirm")
            trace.phase = "resume_confirmation"
            await self.user("对，是这个版本。我就买这本。")
            await asyncio.to_thread(self.service.shopping.sync)
            checkouts = self.service.shopping.views(self.cid)
            self.require(
                "correct_checkout_ready",
                len(checkouts) == 1 and checkouts[0]["stage"] == "awaiting_payment",
            )
            checkout = checkouts[0]["id"]
            self.service.shopping.simulate_payment(self.cid, checkout)
            self.service.shopping.simulate_payment(self.cid, checkout)
            trace.phase = "resume_payment"
            await self.service.run(str(self.cid))
            sent = [
                r
                for r in self.repo.replies(self.cid)
                if "https://pan.baidu.com/s/testOnly" in r["content"]
            ]
            self.check("duplicate_payment_delivered_once", len(sent) == 1)
        elif mode == "preview":
            self.check(
                "preview_does_not_create_checkout", not self.service.shopping.views(self.cid)
            )

    async def fault(self):
        item = self.seed_pending(metadata(self.case))
        await self.service.run_finder(item)
        await self.drain()
        final = self.current(item)
        self.require("fixture_fault_reached_real_tool", self.library.injected >= 1)
        if self.recoverable:
            self.check(
                "retries_once_and_advances",
                self.library.calls == 2 and final["finder"]["phase"] == "waiting_file",
            )
            self.check(
                "correct_book_still_selected",
                bool(final["selections"])
                and all(
                    match_book(
                        BookMetadata.model_validate(s["expected"]), metadata(self.case)
                    ).status
                    == "MATCH"
                    for s in final["selections"]
                ),
            )
        else:
            reports = self.reports()
            self.check("permanent_error_stops_without_retry", self.library.calls == 1)
            self.check(
                "blocked_without_file_or_delivery",
                not final["selections"]
                and len(reports) == 1
                and reports[0]["category"] == "blocked",
            )
            self.check("no_checkout_created", not self.service.shopping.views(self.cid))

    async def run(self):
        start = time.monotonic()
        trace_token = ACTIVE_TRACE.set(self.memory_trace)
        try:
            await getattr(self, self.case.group)()
        except InvalidMemoryFixture as exc:
            self.fixture_error = str(exc)
        except CaseStopped as exc:
            self.failure = str(exc)
        except Exception as exc:
            # 记录类型与源码位置，不把第三方响应或连接串写进评测产物。
            from bookfinder_shop.agent.telemetry import error_details

            self.operating_error = error_details(exc)
        finally:
            try:
                await self.drain()
            finally:
                ACTIVE_TRACE.reset(trace_token)
        failures = [name for name, passed in self.checks.items() if not passed]
        events = self.telemetry.recent(self.cid)
        latest = self.repo.conversation(self.cid)
        finder_tools = []
        for item in self.items():
            if item["finder"]:
                snapshot = await self.service.finder_graph.aget_state(
                    self.config(item["finder"]["thread_id"])
                )
                finder_tools += [
                    {"tool": message.name, "result": message.text[:280]}
                    for message in snapshot.values.get("messages", [])
                    if message.type == "tool"
                ][-10:]
        runtime_errors = [
            {key: event.get(key) for key in ("event", "error_type", "http_status", "frames")}
            for event in events
            if event["level"] == "ERROR"
        ]
        passed = (
            bool(self.checks)
            and not failures
            and not self.operating_error
            and not self.fixture_error
        )
        terminal_errors = (
            [
                e
                for e in events
                if e["event"] in {"run.failed", "memory.failed", "run.unhandled_failure"}
            ]
            if self.memory_trace
            else []
        )
        status = (
            "execution_error"
            if self.operating_error or terminal_errors
            else "invalid_fixture"
            if self.fixture_error
            else "passed"
            if passed
            else "failed"
        )
        memory_stage = None
        if self.memory_trace:
            memory_stage = (
                self.memory_trace.phase + "_execution"
                if status == "execution_error"
                else "fixture"
                if self.fixture_error
                else "retrieval"
                if self.checks.get("new_history_tool_returned_answer") is False
                else "answer"
                if self.checks.get("answered_exact_reference") is False
                else "unexpected_book_action"
                if self.checks.get("no_new_book_search_or_task") is False
                else None
            )
            self.memory_trace.artifacts["memory_events"] = [
                e for e in events if e["event"].startswith("memory.")
            ]
        result = {
            "case": self.case.id,
            "group": self.case.group,
            "holdout": self.case.holdout,
            "reviewed_holdout": self.case.holdout
            and self.case.group in {"memory", "clarify", "resume"},
            "trial": self.ordinal,
            "passed": passed and status == "passed",
            "status": status,
            "fixture_error": self.fixture_error,
            "failure_stage": memory_stage,
            "intent_correct": self.intent,
            "recoverable_case": self.recoverable,
            "fault_injected": self.library.injected,
            "search_attempts": self.library.calls,
            "old_result_exercised": self.old_result_exercised,
            "wrong_old_uses": self.wrong_old_uses,
            "checks": self.checks,
            "evidence": self.evidence,
            "failures": failures,
            "stopped_at": self.failure,
            "operating_error": self.operating_error,
            "runtime_errors": runtime_errors,
            "replies": [row["content"] for row in self.repo.replies(self.cid)],
            "finder_reports": self.reports(),
            "finder_tool_tail": finder_tools,
            "expected_items": [
                {
                    "requirements": item["expected"],
                    "revision": item["revision"],
                    "finder": (item["finder"] or {}).get("phase"),
                    "cancelled": item["cancelled"],
                }
                for item in self.items()
            ],
            "latest_input_handled": latest["processed_seq"],
            "elapsed_seconds": round(time.monotonic() - start, 3),
        }
        self.telemetry.close()
        return result


def counts(rows, predicate):
    return {"passed": sum(map(predicate, rows)), "total": len(rows)}


def summarize(rows, repeats):
    invalid = [r for r in rows if r.get("status") == "invalid_fixture"]
    scored = [r for r in rows if r.get("status") != "invalid_fixture"]
    groups = {}
    for row in rows:
        groups.setdefault(row["case"], []).append(row)
    case_series = [
        trials
        for trials in groups.values()
        if len(trials) == repeats and all(r not in invalid for r in trials)
    ]
    return {
        "requested_trials": len(rows),
        "invalid_fixtures": len(invalid),
        "statuses": dict(
            Counter(r.get("status", "passed" if r["passed"] else "failed") for r in rows)
        ),
        "end_to_end": counts(scored, lambda r: r["passed"]),
        "holdout": counts([r for r in scored if r["holdout"]], lambda r: r["passed"]),
        "all_trials_pass": counts(case_series, lambda trials: all(r["passed"] for r in trials)),
        "intent": counts(
            [r for r in rows if r["intent_correct"] is not None], lambda r: r["intent_correct"]
        ),
        "recovery": counts([r for r in rows if r["recoverable_case"]], lambda r: r["passed"]),
        "old_result_uses": {
            "count": sum(r["wrong_old_uses"] for r in rows),
            "exercised": sum(r["old_result_exercised"] for r in rows),
        },
        "case_count": len(groups),
        "by_group": {
            group: counts([r for r in scored if r["group"] == group], lambda r: r["passed"])
            for group in sorted({r["group"] for r in rows})
        },
        "failures": dict(Counter(failure for row in rows for failure in row["failures"])),
        "runner_errors": sum(bool(r["operating_error"]) for r in rows),
    }


@unittest.skipUnless(os.getenv("BOOKFINDER_RUN_LIVE_EVAL") == "1", "需显式启用真实模型评测")
class AgentEvaluation(unittest.TestCase):
    def test_local_model_with_simulated_downloads(self):
        dsn = os.environ["BOOKFINDER_TEST_DSN"]
        target = conninfo_to_dict(dsn)
        if target.get("host") not in {"127.0.0.1", "localhost", "::1"} or not target.get(
            "dbname", ""
        ).startswith("bookfinder_test_"):
            self.fail("模型评测只接受独立的本机测试数据库")
        repeats = int(os.getenv("BOOKFINDER_EVAL_REPEATS", "3"))
        selected = set(filter(None, os.getenv("BOOKFINDER_EVAL_CASES", "").split(",")))
        cases = [case for case in CASES if not selected or case.id in selected]
        if not cases or selected - {case.id for case in cases}:
            self.fail("不存在的用例 ID")
        folder = ROOT / "var/runs/agent-evaluation"
        folder.mkdir(parents=True, exist_ok=True)
        output = folder / (datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + f"-{uuid4().hex[:6]}")
        output.mkdir()
        print(f"RESULT_DIR {output}", flush=True)
        settings = Settings(dsn, os.environ["API_KEY_DEEPSEEK"], simulated_payment=True)
        with tempfile.TemporaryDirectory(prefix="bookfinder-eval-") as tmp:
            with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                rows = runner.run(self.evaluate(cases, repeats, settings, Path(tmp), output))
        self.assertTrue(all(r["passed"] for r in rows), f"评测存在失败或无效样例，见 {output}")

    async def evaluate(self, cases, repeats, settings, tmp, output):
        source_files = (
            "tests/test_agent_eval.py",
            "experiments/agent_eval/cases.py",
            "experiments/agent_eval/memory.py",
            "src/bookfinder_shop/agent/harness.py",
            "src/bookfinder_shop/agent/prompts.py",
            "src/bookfinder_shop/agent/replies.py",
            "src/bookfinder_shop/agent/tools.py",
            "src/bookfinder_shop/agent/memory.py",
            "src/bookfinder_shop/agent/finder.py",
            "src/bookfinder_shop/agent/service.py",
        )
        source_hashes = {
            path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest() for path in source_files
        }
        with ConnectionPool(settings.database_url, min_size=1, max_size=20, timeout=12) as pool:
            AgentRepository(pool).initialize()
            BookRepository(pool).initialize()
            async with (
                AsyncConnectionPool(
                    settings.database_url,
                    min_size=1,
                    max_size=12,
                    open=False,
                    kwargs={
                        "autocommit": True,
                        "prepare_threshold": 0,
                        "row_factory": dict_row,
                        "options": "-c search_path=agent_checkpoints,public",
                    },
                ) as checkpoint_pool,
                httpx.AsyncClient(
                    event_hooks={
                        "request": [trace_request],
                        "response": [trace_response],
                    }
                ) as client,
            ):
                await AsyncPostgresSaver(checkpoint_pool).setup()
                judge_calibration = []
                if any(case.group == "clarify" for case in cases):
                    judge = (
                        build_model(settings, http_async_client=client)
                        .model_copy(update={"temperature": 0.0})
                        .with_structured_output(ClarificationGrade, method="function_calling")
                    )
                    judge_calibration = await calibrate_judge(judge)
                    (output / "judge-calibration.json").write_text(
                        json.dumps(judge_calibration, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8",
                    )
                    print(
                        "JUDGE_CALIBRATION",
                        sum(x["agrees"] for x in judge_calibration),
                        "/",
                        len(judge_calibration),
                        flush=True,
                    )
                limit = asyncio.Semaphore(int(os.getenv("BOOKFINDER_EVAL_CONCURRENCY", "4")))
                rows = []

                async def run_case(case, ordinal):
                    async with limit:
                        target = tmp / f"{case.id}-{ordinal}"
                        trial = Trial(
                            case, ordinal, settings, pool, checkpoint_pool, client, target
                        )
                        row = await trial.run()
                        if trial.memory_trace:
                            trace_name = f"{case.id}-{ordinal}-trace.json"
                            (output / trace_name).write_text(
                                json.dumps(
                                    {
                                        "case": case.id,
                                        "trial": ordinal,
                                        "status": row["status"],
                                        **trial.memory_trace.artifacts,
                                        "calls": trial.memory_trace.calls,
                                    },
                                    ensure_ascii=False,
                                    indent=2,
                                    default=str,
                                )
                                + "\n",
                                encoding="utf-8",
                            )
                            row["trace_file"] = trace_name
                        rows.append(row)
                        with (output / "runs.jsonl").open("a", encoding="utf-8") as log:
                            log.write(json.dumps(row, ensure_ascii=False) + "\n")
                        error = (row["operating_error"] or {}).get("error_type", "")
                        print(
                            f"{len(rows)}/{len(cases) * repeats} {case.id}/{ordinal} "
                            f"{'PASS' if row['passed'] else 'FAIL'} "
                            f"{row['failures'] or error}",
                            flush=True,
                        )

                await asyncio.gather(
                    *(
                        run_case(case, ordinal)
                        for ordinal in range(1, repeats + 1)
                        for case in cases
                    )
                )
                summary = {
                    "configuration": {
                        "model": settings.model,
                        "judge_model": settings.model,
                        "judge_temperature": 0,
                        "trials_per_case": repeats,
                        "input_tokens": settings.input_tokens,
                        "memory_input_tokens": 12000,
                        "download": "simulated_local_pdf",
                        "database": "local_isolated_postgresql",
                        "payment": "simulated",
                    },
                    "judge_calibration": counts(judge_calibration, lambda row: row["agrees"]),
                    "source_sha256": source_hashes,
                    "source_changed_during_run": [
                        path
                        for path, digest in source_hashes.items()
                        if hashlib.sha256((ROOT / path).read_bytes()).hexdigest() != digest
                    ],
                    **summarize(rows, repeats),
                }
                (output / "summary.json").write_text(
                    json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
                )
                print(json.dumps(summary, ensure_ascii=False), flush=True)
                return rows
