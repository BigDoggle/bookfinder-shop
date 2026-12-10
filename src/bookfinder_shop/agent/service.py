"""持久收件箱驱动 Agent；下载结果和用户消息使用同一会话执行权。"""

import asyncio
import hashlib
import json
import time
from uuid import UUID, uuid4

from langchain_core.messages import HumanMessage, ToolMessage
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from ..books.links import library_link
from ..books.models import BookfinderError, BookMetadata
from ..books.review import ReviewService
from .finder import FindingReport, accept_report, finder_message, sample_covers
from .harness import RunContext
from .lookup import WebTaskWorker
from .media import MediaError, MediaStore
from .replies import CustomerReply, WebReply
from .reply_policy import PAYMENT_CLAIM, PRICE_CLAIM, ReplyPolicyError, validate_customer_text
from .repository import TASK_RESULT_REF, has_task_result
from .shopping import ShoppingCoordinator
from .status import selection_status
from .telemetry import TRACE, compact_exception, error_details
from .tools import book_label, found_books_line, public_item
from .web_research import unverified_links

_WEB_RECOVERY = (
    "[恢复未发布的回复] 上次草稿没有发给用户。请按最新要求处理待回复的输入。"
    "可用 task_results 采用原稿并附来源，也可自行整合。不要把草稿当成已发消息。"
)
_WEB_CORRECTION = (
    "本次草稿未发送，原因 {reason}。待处理任务及版本为 {refs}。"
    "如决定转达，可在 task_results 填当前 item_id、revision、mode=quote，text 留空。"
    "系统会附上原稿和真实来源。自行整合用 summarize 并写正文。不要手写网址或宣称已发过。"
    "只展示部分书目可用 presentations。"
)


class AgentService:
    def __init__(
        self,
        graph,
        repository,
        books,
        telemetry,
        settings,
        delivery=None,
        finder_graph=None,
        *,
        web_chat=False,
        worker_graph=None,
    ):
        self.graph, self.repo, self.books = graph, repository, books
        self.telemetry, self.settings = telemetry, settings
        self.finder_graph = finder_graph
        self.active = {}
        self.active_finders = {}
        self.limit = asyncio.Semaphore(settings.concurrency)
        self.finder_limit = asyncio.Semaphore(settings.concurrency)
        self.closed = asyncio.Event()
        self.media = MediaStore(settings.storage_root, repository)
        self.web_chat = web_chat
        self.lookup_worker = (
            WebTaskWorker(worker_graph, repository, telemetry, settings) if worker_graph else None
        )
        self.shopping = (
            None
            if web_chat
            else ShoppingCoordinator(repository, books, delivery, telemetry, settings)
        )
        self.shopping_task = None
        # 平台业务范围由连接器核验；缺少连接器时不能恢复平台旧任务。
        self.channel_guard = None

    async def channel_allowed(self, cid):
        conversation = await asyncio.to_thread(self.repo.conversation, cid)
        if self.web_chat:
            return conversation["channel"] == "web" and bool(conversation["account_id"])
        if conversation["channel"] == "console":
            return True
        if self.channel_guard is None:
            return False
        return await self.channel_guard(conversation)

    def resolve_reply(self, cid, result, batch_kinds=()):
        """最终选择显式校验，不能把所有搜索结果误记为已经向用户展示。"""
        reply = (WebReply if self.web_chat else CustomerReply).model_validate(
            result.get("structured_response")
        )
        if not reply.send:
            # 不发送也正常提交 consumed_seq，避免致谢或表情被反复处理。
            if reply.presentations:
                raise ValueError("SILENT_REPLY_HAS_PRESENTATION")
            return "", [], []
        if (
            self.web_chat
            and batch_kinds
            and set(batch_kinds) == {"result"}
            and not (reply.task_results or reply.presentations)
        ):
            # 单由任务回报唤醒时，最终事务也要能核对实际引用的版本，普通文字同样如此。
            raise ReplyPolicyError("TASK_RESULT_REFERENCE_REQUIRED")
        price_verified = payment_verified = False
        if not self.web_chat and (
            PRICE_CLAIM.search(reply.text) or PAYMENT_CLAIM.search(reply.text)
        ):
            from ..channels.commerce import commerce_for
            from .shopping import checkout_views

            channel = self.repo.conversation(cid)["channel"]
            port = commerce_for(self.repo, channel)
            if PRICE_CLAIM.search(reply.text):
                price_verified = any(
                    q["state"] == "ready" and q["payment_state"] in {"unpaid", "paid"}
                    for q in port.context(cid).get("quotes", [])
                )
            if PAYMENT_CLAIM.search(reply.text):
                views = checkout_views(self.repo, cid)
                # 多本有一笔未核验时不能笼统声称全部收款；历史已交付不充当新付款。
                outstanding = [x for x in views if x["stage"] != "delivered"]
                payment_verified = bool(outstanding) and all(
                    x["stage"] == "paid" for x in outstanding
                )
        viewed = set()
        for message in result.get("messages", []):
            if isinstance(message, ToolMessage) and message.name in {
                "inspect_book_pages",
                "view_images",
            }:
                try:
                    viewed.update(x["id"] for x in json.loads(message.content).get("images", []))
                except (ValueError, TypeError, KeyError):
                    continue
        references, images, links = [], [], []
        selected_labels = {}
        for selection in reply.presentations:
            item = self.repo.item(cid, selection.item_id)
            entry = next(
                (
                    x
                    for x in public_item(item)["candidates"]
                    if x["id"] == str(selection.candidate_id)
                ),
                None,
            )
            if item["cancelled"] or item["revision"] != selection.revision or entry is None:
                raise ValueError("INVALID_REPLY_PRESENTATION")
            reference = f"{selection.item_id}:{selection.revision}:{selection.candidate_id}"
            if reference in references:
                raise ValueError("DUPLICATE_REPLY_PRESENTATION")
            references.append(reference)
            if self.web_chat:
                if selection.image_ids:
                    raise ValueError("WEB_SOURCE_HAS_NO_PAGE_IMAGES")
                link = library_link(entry["candidate"])
                if not link or entry["match"]["status"] != "MATCH":
                    raise ReplyPolicyError("UNVERIFIED_BOOK_LINK")
                if link not in links:
                    links.append(link)
                selected_labels.setdefault(selection.item_id, []).append(
                    book_label(entry["candidate"]["metadata"])
                )
                continue
            current_files = set()
            for prepared in item["selections"]:
                if prepared["candidate_id"] != str(selection.candidate_id):
                    continue
                if prepared.get("job_id"):
                    fid = self.books.repository.get_job(UUID(prepared["job_id"])).get(
                        "file_asset_id"
                    )
                else:
                    fid = prepared.get("file_id")
                if fid:
                    current_files.add(str(fid))
            for mid in selection.image_ids:
                row, _ = self.media.get(cid, mid)
                binding = row["binding"]
                if (
                    str(mid) not in viewed
                    or row["kind"] != "pdf_page"
                    or binding.get("file_id") not in current_files
                    or any(
                        binding.get(k) != value
                        for k, value in (
                            ("item_id", str(selection.item_id)),
                            ("revision", selection.revision),
                            ("candidate_id", str(selection.candidate_id)),
                        )
                    )
                ):
                    raise ValueError("INVALID_REPLY_IMAGE")
                asset = self.books.repository.get_asset(UUID(binding["file_id"]))
                if (
                    not asset
                    or asset["storage_status"] != "AVAILABLE"
                    or asset["review_status"] == "REJECTED"
                ):
                    raise ValueError("INVALID_REPLY_IMAGE_SOURCE")
                images.append(self.media.describe(row))
        answers, sources = [], {}
        text = reply.text
        if self.web_chat:
            specific_items = {s.item_id for s in reply.presentations}
            for selection in reply.task_results:
                item = self.repo.item(cid, selection.item_id)
                if (
                    item["cancelled"]
                    or item["revision"] != selection.revision
                    or not has_task_result(item, TASK_RESULT_REF)
                ):
                    raise ReplyPolicyError("STALE_TASK_RESULT")
                reference = f"{selection.item_id}:{selection.revision}:{TASK_RESULT_REF}"
                if reference in references:
                    raise ReplyPolicyError("DUPLICATE_TASK_RESULT")
                references.append(reference)
                task = item["finder"]
                book_only = task.get("book_link_only", task.get("kind") == "book_lookup")
                if (
                    set(batch_kinds) == {"result"}
                    and len(reply.task_results) == 1
                    and selection.mode == "quote"
                    and (
                        task.get("answer")
                        or task.get("question")
                        or (book_only and task.get("status") == "found")
                    )
                ):
                    # 单独转交一份原稿时只发原稿。自行改写应选 summarize，混合新输入仍可另行回应。
                    text = ""
                if not book_only:
                    sources.update({src["url"]: src for src in task.get("sources", [])})
                labels = list(selected_labels.get(selection.item_id, ()))
                if task.get("status") == "found" and selection.item_id not in specific_items:
                    # 采用原稿或自行改写都交付真实入口。显式选择子集时只发选中的记录。
                    for entry in public_item(item)["candidates"]:
                        link = library_link(entry["candidate"])
                        if link and entry["match"]["status"] == "MATCH":
                            references.append(
                                f"{selection.item_id}:{selection.revision}:{entry['id']}"
                            )
                            if link not in links:
                                links.append(link)
                            labels.append(book_label(entry["candidate"]["metadata"]))
                    if book_only and not labels:
                        raise ReplyPolicyError("UNVERIFIED_BOOK_LINK")
                if book_only and task.get("status") == "found":
                    if labels and not text:
                        answers.append(found_books_line(labels))
                    continue
                if (
                    book_only
                    and len(reply.task_results) == 1
                    and text
                    and task.get("status") in {"not_found", "unavailable", "need_input"}
                ):
                    # 同一查询的原因或追问只说一次。Router 已写入正文时无需重发任务回报。
                    continue
                if selection.mode == "quote" and (
                    body := task.get("answer") or task.get("question")
                ):
                    answers.append(body)
        body = "\n\n".join(filter(None, (text, *answers)))
        if self.web_chat and unverified_links(body, sources.keys() | set(links)):
            raise ReplyPolicyError("UNVERIFIED_WEB_SOURCE")
        validate_customer_text(
            text,
            payment_verified=payment_verified,
            price_verified=price_verified,
            web_chat=self.web_chat,
            trusted_web_links=self.web_chat,
        )
        if self.web_chat and not (body or links):
            raise ReplyPolicyError("EMPTY_TASK_REPLY")
        if sources:
            # 核实等级来自工具回执，不能由模型把搜索摘要升级成已读原文。
            citations = []
            unlabeled_snippet = False
            for i, src in enumerate(sources.values(), 1):
                level = "已读取网页" if src["level"] == "page" else "仅搜索摘要"
                if src["url"] not in body:
                    citations.append(f"- [来源 {i} · {level}](<{src['url']}>)")
                elif src["level"] == "snippet" and f"[搜索摘要](<{src['url']}>)" not in body:
                    unlabeled_snippet = True
            if unlabeled_snippet:
                citations.append("部分资料仅核对了搜索摘要。")
            if citations:
                answers.append("\n".join(citations))
        text = "\n\n".join(filter(None, (text, *answers, "\n".join(links))))
        return text, references, images

    async def start(self):
        self.supervisor = asyncio.create_task(self.supervise(), name="agent-supervisor")

    async def close(self):
        self.closed.set()
        self.supervisor.cancel()
        await asyncio.gather(self.supervisor, return_exceptions=True)
        # 停止执行前保留已提交的检查点及收件箱，重启后可接手。
        tasks = [*self.active.values(), *self.active_finders.values()]
        if self.shopping:
            self.shopping.stopped.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # 线程中的外部分享请求不能靠取消 asyncio Task 停止；等待它落盘后再关闭连接池。
        if self.shopping_task:
            await asyncio.gather(self.shopping_task, return_exceptions=True)

    def wake(self, cid):
        cid = str(cid)
        if cid not in self.active:
            task = asyncio.create_task(self.run(cid), name="conversation-" + cid)
            self.active[cid] = task

            def finished(task):
                self.active.pop(cid, None)
                if not task.cancelled() and task.exception():
                    self.telemetry.emit(
                        "run.unhandled_failure",
                        conversation_id=cid,
                        level="ERROR",
                        **error_details(task.exception()),
                    )

            task.add_done_callback(finished)

    async def supervise(self):
        next_check = 0
        while not self.closed.is_set():
            try:
                for row in await asyncio.to_thread(self.repo.runnable):
                    self.wake(row["id"])
                await self.dispatch_finders()
                if not self.web_chat and time.monotonic() >= next_check:
                    await self.check_results()
                    if self.shopping and (self.shopping_task is None or self.shopping_task.done()):
                        self.shopping_task = asyncio.create_task(self.check_shopping())
                    next_check = time.monotonic() + 5
            except Exception as exc:
                self.telemetry.emit("supervisor.failed", level="ERROR", **error_details(exc))
            await asyncio.sleep(0.5)

    async def dispatch_finders(self):
        if not (self.lookup_worker or self.finder_graph) or self.closed.is_set():
            return
        try:
            due = self.repo.due_lookups if self.lookup_worker else self.repo.due_finders
            rows = await asyncio.to_thread(due)
        except Exception as exc:
            self.telemetry.emit("finder.dispatch_failed", level="ERROR", **error_details(exc))
            return
        for item in rows:
            if len(self.active_finders) >= self.settings.concurrency:
                break
            iid = str(item["id"])
            if iid in self.active_finders:
                continue
            run = self.run_lookup if self.lookup_worker else self.run_finder
            task = asyncio.create_task(run(item), name="finder-" + iid)
            self.active_finders[iid] = task

            def finished(done, key=iid):
                self.active_finders.pop(key, None)
                if not done.cancelled() and done.exception():
                    self.telemetry.emit(
                        "finder.unhandled_failure",
                        level="ERROR",
                        item_id=key,
                        **error_details(done.exception()),
                    )

            task.add_done_callback(finished)

    async def run_lookup(self, item):
        cid, iid = item["conversation_id"], item["id"]
        if await self.lookup_worker.run(cid, iid):
            self.wake(cid)

    async def run_finder(self, item):
        async with self.finder_limit:
            await self._run_finder(item)

    async def _run_finder(self, item):
        if not await self.channel_allowed(item["conversation_id"]):
            return
        finder = item["finder"]
        epoch = int(finder["epoch"])
        starting = finder["phase"] in {"pending", "running"}
        claimed = await asyncio.to_thread(
            self.repo.claim_finder,
            item["id"],
            epoch,
            ["pending", "running"] if starting else ["resume", "checking"],
            "running" if starting else "checking",
        )
        if claimed is None:
            return
        mode = "start" if starting else "resume"
        try:
            try:
                report = await self.invoke_finder(claimed, mode)
            except ValidationError as exc:
                # 结论格式错误交回同一子任务改正一次，不把整段校验堆栈塞进上下文。
                self.telemetry.emit(
                    "finder.report_rejected",
                    level="WARNING",
                    conversation_id=claimed["conversation_id"],
                    item_id=str(claimed["id"]),
                    reason=compact_exception(exc, limit=240),
                )
                report = await self.invoke_finder(
                    claimed,
                    mode,
                    correction=(
                        "[结论格式无效，不发给用户] "
                        + compact_exception(exc)
                        + "。checked 最多 8 条，image_ids 最多 6 个，note 最多 500 字。"
                        "请按这些限制重新提交结论，不要重复已经完成的搜索和看页。"
                    ),
                )
            # 搜索和准备会写入候选；必须读工具完成后的事项，不能用领取时的空列表。
            fresh = await asyncio.to_thread(
                self.repo.item, claimed["conversation_id"], claimed["id"]
            )
            report = accept_report(fresh, report)
            if report.category == "ready_to_confirm" and not await self.pages_ready(fresh, report):
                report = report.model_copy(update={"category": "waiting_file"})
            elif report.category == "ready_to_confirm":
                sampled = await self.record_sample(fresh, report)
                if sampled != "ok":
                    report = report.model_copy(
                        update={
                            "category": "blocked",
                            "note": "抽查页数不足" if sampled == "short" else "抽查验收未能记录",
                        }
                    )
        except Exception as exc:
            self.telemetry.emit(
                "finder.failed",
                level="ERROR",
                conversation_id=claimed["conversation_id"],
                item_id=str(claimed["id"]),
                **error_details(exc),
            )
            report = FindingReport(
                item_id=claimed["id"],
                revision=claimed["revision"],
                category="blocked",
                note="自动找书未能完成",
            )
        saved = await asyncio.to_thread(
            self.repo.complete_finder,
            claimed["id"],
            epoch,
            "waiting_file" if report.category == "waiting_file" else "reported",
            report.category == "waiting_file",
        )
        if saved is None or report.category == "waiting_file":
            return
        payload = report.model_dump(mode="json")
        key = (
            f"finder:{saved['id']}:{saved['revision']}:{report.category}:"
            + hashlib.sha256(
                json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()[:16]
        )
        row = await asyncio.to_thread(
            self.repo.receive,
            saved["conversation_id"],
            key,
            json.dumps(payload, ensure_ascii=False),
            "result",
        )
        if (
            row
            and not (await asyncio.to_thread(self.repo.conversation, saved["conversation_id"]))[
                "paused"
            ]
        ):
            self.telemetry.emit(
                "finder.reported",
                conversation_id=saved["conversation_id"],
                item_id=str(saved["id"]),
                revision=saved["revision"],
                category=report.category,
            )
            self.wake(saved["conversation_id"])

    async def pages_ready(self, item, report):
        """可以确认的结论必须对应已经下完、能够看页的文件。版本判断仍由子 Agent 作出。"""
        selected = {
            selection["candidate_id"]: selection
            for selection in item["selections"]
            if selection["candidate_id"] in set(report.candidate_ids)
        }
        if set(report.candidate_ids) - set(selected):
            return False
        for selection in selected.values():
            status = await asyncio.to_thread(selection_status, self.books, selection)
            if not (status.get("review_file_ready") or status.get("file_id")):
                return False
        return True

    def selection_asset(self, selection):
        if selection.get("job_id"):
            job = self.books.repository.get_job(UUID(selection["job_id"]))
            fid = job.get("file_asset_id") if job else None
        else:
            fid = selection.get("file_id")
        if not fid:
            return None
        return self.books.repository.get_asset(UUID(str(fid)))

    async def record_sample(self, item, report):
        """子 Agent 判断通过后，把已经实际打开的抽查页记成内容验收。"""
        plans = []
        for candidate_id in report.candidate_ids:
            selection = next(
                (entry for entry in item["selections"] if entry["candidate_id"] == candidate_id),
                None,
            )
            asset = await asyncio.to_thread(self.selection_asset, selection) if selection else None
            if not asset or asset["review_status"] == "REJECTED":
                return "failed"
            if asset["review_status"] == "ACCEPTED":
                continue
            try:
                viewed = await asyncio.to_thread(
                    self.media.viewed_pages, item["conversation_id"], asset["id"]
                )
                total = await asyncio.to_thread(self.media.page_count, self.books, asset)
            except MediaError:
                return "failed"
            if not sample_covers(total, viewed):
                return "short"
            metadata = BookMetadata.model_validate(asset["book_metadata"])
            if not metadata.title or metadata.format != asset["format"]:
                candidate = next(
                    (
                        entry["candidate"]["metadata"]
                        for entry in item["candidates"]
                        if entry["id"] == candidate_id
                    ),
                    None,
                )
                metadata = BookMetadata.model_validate(candidate or {})
                if metadata.format is None:
                    metadata = metadata.model_copy(update={"format": asset["format"]})
            plans.append((asset, sorted(viewed), metadata))
        review = ReviewService(self.books.repository, self.books.storage)
        for asset, pages, metadata in plans:
            try:
                await asyncio.to_thread(
                    review.review_file,
                    asset["id"],
                    expected_updated_at=asset["updated_at"],
                    verified_metadata=metadata,
                    accepted=True,
                    summary="抽样查看封面、版权页和正文",
                    evidence=tuple(f"page:{page}" for page in pages),
                    method="page_sample",
                )
            except (BookfinderError, ValueError):
                return "failed"
        return "ok"

    async def invoke_finder(self, item, mode, correction=None):
        files = None
        if correction is None and mode == "resume":
            files = []
            for selection in item["selections"]:
                status = await asyncio.to_thread(selection_status, self.books, selection)
                files.append({"candidate_id": selection["candidate_id"], **status})
        ctx = RunContext.create(item["conversation_id"], uuid4().hex, self.settings)
        ctx.actor = "finder"
        ctx.finding_item_id = str(item["id"])
        ctx.finding_revision = item["revision"]
        ctx.seen_seq = await asyncio.to_thread(self.repo.latest, item["conversation_id"])
        content = correction if correction is not None else finder_message(item, mode, files)
        result = await asyncio.wait_for(
            self.finder_graph.ainvoke(
                {
                    "messages": [
                        HumanMessage(
                            content=content,
                            id=(
                                f"finder-correction-{ctx.run_id}"
                                if correction is not None
                                else f"finder-{ctx.run_id}"
                            ),
                        )
                    ]
                },
                {"configurable": {"thread_id": item["finder"]["thread_id"]}, "recursion_limit": 80},
                context=ctx,
                durability="sync",
            ),
            timeout=self.settings.timeout,
        )
        return FindingReport.model_validate(result.get("structured_response"))

    async def check_shopping(self):
        try:
            await asyncio.to_thread(self.shopping.sync)
        except Exception as exc:
            self.telemetry.emit("checkout.sync_failed", level="ERROR", **error_details(exc))

    async def check_results(self):
        cursor = UUID(int=0)
        while not self.closed.is_set():
            rows = await asyncio.to_thread(
                self.repo.query,
                "SELECT i.* FROM agent.items i JOIN "
                "agent.conversations c ON c.id=i.conversation_id "
                "WHERE c.deleted_at IS NULL AND NOT c.paused AND NOT i.cancelled AND i.waiting "
                "AND selections<>'[]'::jsonb "
                "AND i.id>%s ORDER BY i.id LIMIT 100",
                (cursor,),
            )
            if not rows:
                break
            for item in rows:
                try:
                    await self.check_item(item)
                except Exception as exc:
                    self.telemetry.emit(
                        "result.check_failed",
                        level="ERROR",
                        conversation_id=item["conversation_id"],
                        item_id=str(item["id"]),
                        **error_details(exc),
                    )
            cursor = rows[-1]["id"]

    async def check_item(self, item):
        outcomes = []
        for selection in item["selections"]:
            result = await asyncio.to_thread(selection_status, self.books, selection)
            if result.get("state") in {"SUCCEEDED", "FAILED", "CANCELLED", "NEEDS_REVIEW"}:
                outcomes.append({"candidate_id": selection["candidate_id"], **result})
        if not outcomes:
            return
        fingerprint = json.dumps(outcomes, sort_keys=True, default=str)
        key = (
            f"result:{item['id']}:{item['revision']}:"
            + hashlib.sha256(fingerprint.encode()).hexdigest()
        )
        event = {
            "item_id": str(item["id"]),
            "revision": item["revision"],
            "results": outcomes,
            "all_selected_completed": len(outcomes) == len(item["selections"]),
            "note": (
                "核对分册是否齐全；NEEDS_REVIEW可查看页图并让用户确认版本，"
                "不能视为正文验收或可交付，不向用户报下载进度"
            ),
        }
        # 仅有部分成功不必打扰用户；失败需要决策，全部成功才评估完整分册。
        has_failure = any(x.get("state") in {"FAILED", "CANCELLED"} for x in outcomes)
        all_done = len(outcomes) == len(item["selections"]) and all(
            x.get("file_id") or x.get("review_file_ready") for x in outcomes
        )
        wanted = set(item["expected"].get("volumes", []))
        selected = {v for s in item["selections"] for v in s.get("expected", {}).get("volumes", [])}
        all_done = all_done and wanted <= selected
        if not has_failure and not all_done:
            return
        # 已委托的事项先续跑子任务；子任务的结论再进入主客服收件箱。
        if item.get("finder"):
            if item["finder"].get("phase") == "waiting_file":
                resumed = await asyncio.to_thread(
                    self.repo.resume_finder, item["id"], item["revision"]
                )
                if resumed:
                    self.telemetry.emit(
                        "finder.resume_requested",
                        conversation_id=item["conversation_id"],
                        item_id=str(item["id"]),
                        revision=item["revision"],
                    )
            return
        row = await asyncio.to_thread(
            self.repo.receive,
            item["conversation_id"],
            key,
            json.dumps(event, ensure_ascii=False),
            "result",
        )
        if row:
            self.telemetry.emit(
                "result.enqueued",
                conversation_id=item["conversation_id"],
                item_id=str(item["id"]),
                revision=item["revision"],
            )
            self.wake(item["conversation_id"])
        # 已生成稳定结果后停止周期读取大文件；新选择会再次置 waiting=true。
        await asyncio.to_thread(
            self.repo.query,
            "UPDATE agent.items SET waiting=false WHERE id=%s AND revision=%s AND selections=%s",
            (item["id"], item["revision"], Jsonb(item["selections"])),
        )

    async def run(self, cid):
        async with self.limit:
            conn = await asyncio.to_thread(self.repo.try_lock, cid)
            if conn is None:
                return
            run_id = uuid4().hex
            trace = TRACE.set((cid, run_id))
            self.telemetry.emit("run.started", conversation_id=cid, run_id=run_id)
            started = time.monotonic()
            try:
                # 一次预算覆盖本轮中途追加输入，不因新消息无限重置预算。
                async with asyncio.timeout(self.settings.timeout):
                    ctx = RunContext.create(cid, run_id, self.settings)
                    config = {"configurable": {"thread_id": cid}, "recursion_limit": 100}
                    correction = None
                    corrections = 0
                    while True:
                        if not await self.channel_allowed(cid):
                            self.telemetry.emit("run.channel_blocked", conversation_id=cid)
                            return
                        incoming = correction
                        correction = None
                        snapshot = await self.graph.aget_state(config)
                        previous = snapshot.values.get("consumed_seq", 0)
                        ctx.seen_seq = previous
                        if self.web_chat and previous and incoming is None and not snapshot.next:
                            if await asyncio.to_thread(self.repo.uncommitted_inputs, cid, previous):
                                incoming = {
                                    "messages": [
                                        HumanMessage(
                                            id=f"reply-recovery-{run_id}-{previous}",
                                            content=_WEB_RECOVERY,
                                        )
                                    ]
                                }
                        result = await self.graph.ainvoke(
                            incoming or (None if snapshot.next else {"messages": []}),
                            config,
                            context=ctx,
                            durability="sync",
                        )
                        seq = result.get("consumed_seq", 0)
                        inputs = (
                            await asyncio.to_thread(self.repo.uncommitted_inputs, cid, seq)
                            if self.web_chat
                            else []
                        )
                        try:
                            content, candidate_ids, images = await asyncio.to_thread(
                                self.resolve_reply, cid, result, [row["kind"] for row in inputs]
                            )
                        except (ValueError, LookupError) as exc:
                            reason = (
                                str(exc)
                                if isinstance(exc, ReplyPolicyError)
                                else "INVALID_PRESENTATION"
                            )
                            self.telemetry.emit(
                                "reply.validation_rejected",
                                conversation_id=cid,
                                run_id=run_id,
                                reason=reason,
                            )
                            if corrections >= 1:
                                raise
                            corrections += 1
                            result_ids = [
                                row["external_id"].removeprefix("lookup:")
                                for row in inputs
                                if row["kind"] == "result"
                                and row["external_id"].startswith("lookup:")
                            ][-5:]
                            feedback = (
                                _WEB_CORRECTION.format(reason=reason, refs=result_ids)
                                if self.web_chat
                                else (
                                    "回复包含内部流程、未核验付款/链接，或候选图片引用无效。"
                                    "对用户只能说找到、未找到、核对版本等真实业务事实；"
                                    "不要自行输出网址或提取码。请核对当前版本，只选真正展示的候选、"
                                    "已查看且属于它的图片。无法核对时用普通文字澄清。"
                                )
                            )
                            correction = {
                                "messages": [
                                    HumanMessage(
                                        content="[内部回复校验反馈，不发给用户] "
                                        + feedback
                                        + (
                                            "完成所需派工后再用 CustomerReply 结束本轮。"
                                            if self.web_chat
                                            else "使用CustomerReply重新输出。"
                                        ),
                                        id="reply-correction-" + run_id,
                                    )
                                ]
                            }
                            continue
                        checkout_ids = ()
                        if self.shopping:
                            delivery_text, checkout_ids = await asyncio.to_thread(
                                self.shopping.delivery_message, cid, seq
                            )
                            if delivery_text:
                                content, candidate_ids, images = delivery_text, [], []
                        if await asyncio.to_thread(
                            self.repo.finish,
                            cid,
                            seq,
                            content,
                            candidate_ids,
                            images,
                            checkout_ids,
                        ):
                            self.telemetry.emit(
                                "reply.committed" if content else "reply.withheld",
                                conversation_id=cid,
                                run_id=run_id,
                                through_seq=seq,
                                characters=len(content),
                            )
                            if checkout_ids:
                                channel = (await asyncio.to_thread(self.repo.conversation, cid))[
                                    "channel"
                                ]
                                self.telemetry.emit(
                                    "checkout.delivered"
                                    if channel == "console"
                                    else "checkout.delivery_queued",
                                    conversation_id=cid,
                                    checkout_count=len(checkout_ids),
                                )
                            break
                        if (await asyncio.to_thread(self.repo.conversation, cid))["paused"]:
                            break
                        self.telemetry.emit("reply.superseded", conversation_id=cid, run_id=run_id)
            except asyncio.CancelledError:
                self.telemetry.emit("run.cancelled", conversation_id=cid, run_id=run_id)
                raise
            except Exception as exc:
                await asyncio.to_thread(self.repo.fail, cid, type(exc).__name__)
                self.telemetry.emit(
                    "run.failed",
                    conversation_id=cid,
                    run_id=run_id,
                    level="ERROR",
                    **error_details(exc),
                )
            finally:
                await asyncio.to_thread(self.repo.unlock, conn, cid)
                self.telemetry.emit(
                    "run.finished",
                    conversation_id=cid,
                    run_id=run_id,
                    elapsed_ms=round((time.monotonic() - started) * 1000),
                )
                TRACE.reset(trace)
