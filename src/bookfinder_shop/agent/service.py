"""持久收件箱驱动 Agent；任务结果和用户消息使用同一会话执行权。"""

import asyncio
import time
from uuid import uuid4

from langchain_core.messages import HumanMessage

from ..books.links import contains_withdrawn_link, library_link
from .harness import RunContext
from .lookup import WebTaskWorker
from .replies import WebReply
from .reply_policy import ReplyPolicyError, validate_customer_text
from .repository import TASK_RESULT_REF, has_task_result
from .telemetry import TRACE, error_details
from .tools import matching_candidates
from .web_research import referenced_links

_WEB_RECOVERY = (
    "[恢复未发布的回复] 上次草稿没有发给用户。请按最新要求处理待回复的输入。"
    "如需发送，请写出完整正文并引用所用任务版本。不要把草稿当成已发消息。"
)
_WEB_CORRECTION = (
    "本次草稿未发送，原因 {reason}。待处理任务及版本为 {refs}。"
    "如决定回复，在 text 写完整正文，并在 task_results 填所用任务的 item_id、revision。"
    "系统核验并附上真实来源。不要猜网址或宣称已发过。"
    "只展示部分书目可用 presentations。"
)


class AgentService:
    def __init__(
        self,
        graph,
        repository,
        telemetry,
        settings,
        *,
        worker_graph=None,
    ):
        self.graph, self.repo = graph, repository
        self.telemetry, self.settings = telemetry, settings
        self.active = {}
        self.active_finders = {}
        self.limit = asyncio.Semaphore(settings.concurrency)
        self.closed = asyncio.Event()
        self.lookup_worker = (
            WebTaskWorker(worker_graph, repository, telemetry, settings) if worker_graph else None
        )

    async def channel_allowed(self, cid):
        conversation = await asyncio.to_thread(self.repo.conversation, cid)
        return conversation["channel"] == "web" and bool(conversation["account_id"])

    def resolve_reply(self, cid, result, batch_kinds=()):
        """最终选择显式校验，不能把所有搜索结果误记为已经向用户展示。"""
        reply = WebReply.model_validate(result.get("structured_response"))
        if not reply.send:
            # 不发送也正常提交 consumed_seq，避免致谢或表情被反复处理。
            if reply.presentations:
                raise ValueError("SILENT_REPLY_HAS_PRESENTATION")
            return "", [], []
        if (
            batch_kinds
            and set(batch_kinds) == {"result"}
            and not (reply.task_results or reply.presentations)
        ):
            # 单由任务回报唤醒时，最终事务也要能核对实际引用的版本，普通文字同样如此。
            raise ReplyPolicyError("TASK_RESULT_REFERENCE_REQUIRED")
        references, images, links = [], [], []
        for selection in reply.presentations:
            item = self.repo.item(cid, selection.item_id)
            entry = next(
                (x for x in matching_candidates(item) if x["id"] == str(selection.candidate_id)),
                None,
            )
            if item["cancelled"] or item["revision"] != selection.revision or entry is None:
                raise ValueError("INVALID_REPLY_PRESENTATION")
            reference = f"{selection.item_id}:{selection.revision}:{selection.candidate_id}"
            if reference in references:
                raise ValueError("DUPLICATE_REPLY_PRESENTATION")
            references.append(reference)
            if selection.image_ids:
                raise ValueError("WEB_SOURCE_HAS_NO_PAGE_IMAGES")
            link = library_link(entry["candidate"])
            if not link or entry["match"]["status"] != "MATCH":
                raise ReplyPolicyError("UNVERIFIED_BOOK_LINK")
            if link not in links:
                links.append(link)
        sources = {}
        body = reply.text
        if contains_withdrawn_link(body):
            raise ReplyPolicyError("WITHDRAWN_SOURCE_LINK")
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
            if not book_only:
                sources.update(
                    {
                        src["url"]: src
                        for src in task.get("sources", [])
                        if not contains_withdrawn_link(src["url"])
                    }
                )
            if selection.item_id not in specific_items:
                # 任务引用可携带已经核实的候选，正文始终取自 Router。
                for entry in matching_candidates(item):
                    link = library_link(entry["candidate"])
                    if link and entry["match"]["status"] == "MATCH":
                        references.append(f"{selection.item_id}:{selection.revision}:{entry['id']}")
                        if link not in links:
                            links.append(link)
        allowed = sources.keys() | set(links)
        mentioned = referenced_links(body, allowed)
        if mentioned - allowed:
            raise ReplyPolicyError("UNVERIFIED_WEB_SOURCE")
        validate_customer_text(body)
        attachments = []
        for i, src in enumerate(sources.values(), 1):
            # 出处及核实等级属于附件，不替 Router 编写答复。
            level = "已读取网页" if src["level"] == "page" else "仅搜索摘要"
            if src["url"] not in mentioned or (
                src["level"] == "snippet" and f"[搜索摘要](<{src['url']}>)" not in body
            ):
                attachments.append(f"- [来源 {i} · {level}](<{src['url']}>)")
        attachments.extend(link for link in links if link not in mentioned)
        text = "\n\n".join(filter(None, (body, "\n".join(attachments))))
        return text, references, images

    async def start(self):
        self.supervisor = asyncio.create_task(self.supervise(), name="agent-supervisor")

    async def close(self):
        self.closed.set()
        self.supervisor.cancel()
        await asyncio.gather(self.supervisor, return_exceptions=True)
        # 停止执行前保留已提交的检查点及收件箱，重启后可接手。
        tasks = [*self.active.values(), *self.active_finders.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # 线程中的外部分享请求不能靠取消 asyncio Task 停止；等待它落盘后再关闭连接池。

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
        while not self.closed.is_set():
            try:
                for row in await asyncio.to_thread(self.repo.runnable):
                    self.wake(row["id"])
                await self.dispatch_finders()
            except Exception as exc:
                self.telemetry.emit("supervisor.failed", level="ERROR", **error_details(exc))
            await asyncio.sleep(0.5)

    async def dispatch_finders(self):
        if not self.lookup_worker or self.closed.is_set():
            return
        try:
            due = self.repo.due_lookups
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
            run = self.run_lookup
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
                        if previous and incoming is None and not snapshot.next:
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
                        inputs = await asyncio.to_thread(self.repo.uncommitted_inputs, cid, seq)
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
                            feedback = _WEB_CORRECTION.format(reason=reason, refs=result_ids)
                            correction = {
                                "messages": [
                                    HumanMessage(
                                        content="[内部回复校验反馈，不发给用户] "
                                        + feedback
                                        + ("完成所需派工后再用 CustomerReply 结束本轮。"),
                                        id="reply-correction-" + run_id,
                                    )
                                ]
                            }
                            continue
                        if await asyncio.to_thread(
                            self.repo.finish,
                            cid,
                            seq,
                            content,
                            candidate_ids,
                            images,
                        ):
                            self.telemetry.emit(
                                "reply.committed" if content else "reply.withheld",
                                conversation_id=cid,
                                run_id=run_id,
                                through_seq=seq,
                                characters=len(content),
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
