"""持久收件箱驱动 Agent；任务结果和用户消息使用同一会话执行权。"""

import asyncio
import time
from uuid import uuid4

from langchain_core.messages import HumanMessage

from ..books.links import contains_withdrawn_link
from .harness import RunContext
from .lookup import WebTaskWorker
from .replies import WebReply
from .reply_policy import ReplyPolicyError, validate_customer_text
from .repository import TASK_RESULT_REF, has_task_result
from .telemetry import TRACE, error_details

_WEB_RECOVERY = (
    "[恢复未发布的回复] 上次草稿没有发给用户。请按最新要求处理待回复的输入。"
    "如需发送，请写出完整正文。转达已回报的任务结果时填写对应引用。不要把草稿当成已发消息。"
)
_WEB_CORRECTION = (
    "本次草稿未发送，原因 {reason}。待处理任务及版本为 {refs}。"
    "如决定回复，在 text 写完整正文。"
    "转达已回报的任务结果时，才在 task_results 填 item_id、revision。"
    "交付入口时请直接在正文使用候选的 url 或已核验网页的网址写 Markdown 链接。不要猜网址。"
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
        """按任务版本关联 Router 的正文，供任务卡定位到对应回复。"""
        reply = WebReply.model_validate(result.get("structured_response"))
        if not reply.send:
            # 不发送也正常提交 consumed_seq，避免致谢或表情被反复处理。
            return "", [], []
        body = reply.text
        if contains_withdrawn_link(body):
            raise ReplyPolicyError("WITHDRAWN_SOURCE_LINK")
        validate_customer_text(body)
        task_versions = {(ref.item_id, ref.revision) for ref in reply.task_results}
        # 旧检查点可能只保存了逐本引用，恢复时沿用它对应的任务与版本。
        task_versions.update((ref.item_id, ref.revision) for ref in reply.presentations)
        references = []
        for item_id, revision in sorted(task_versions):
            item = self.repo.item(cid, item_id)
            if item["cancelled"] or item["revision"] != revision:
                raise ReplyPolicyError("STALE_TASK_RESULT")
            if (item["finder"] or {}).get("phase") in {"pending", "running"}:
                # 模型偶尔在进度确认里带上当前任务编号，发正文时不把它标记成结果。
                continue
            if not has_task_result(item, TASK_RESULT_REF):
                raise ReplyPolicyError("STALE_TASK_RESULT")
            references.append(f"{item_id}:{revision}:{TASK_RESULT_REF}")
        if batch_kinds and batch_kinds[-1] == "result" and not references:
            # 结果事件必须和已回报的当前版本关联，保留并发更新时的原有保护。
            raise ReplyPolicyError("TASK_RESULT_REFERENCE_REQUIRED")
        return body, references, []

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
