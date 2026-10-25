"""持久收件箱驱动 Agent；下载结果和用户消息使用同一会话执行权。"""

import asyncio
import hashlib
import json
import time
from uuid import UUID, uuid4

from langchain_core.messages import AIMessage
from psycopg.types.json import Jsonb

from .harness import RunContext
from .status import selection_status
from .telemetry import TRACE, error_details


class AgentService:
    def __init__(self, graph, repository, books, telemetry, settings):
        self.graph, self.repo, self.books = graph, repository, books
        self.telemetry, self.settings = telemetry, settings
        self.active = {}
        self.limit = asyncio.Semaphore(settings.concurrency)
        self.closed = asyncio.Event()

    async def start(self):
        self.supervisor = asyncio.create_task(self.supervise(), name="agent-supervisor")

    async def close(self):
        self.closed.set()
        self.supervisor.cancel()
        await asyncio.gather(self.supervisor, return_exceptions=True)
        # 停止执行前保留已提交的检查点及收件箱，重启后可接手。
        tasks = list(self.active.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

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
                if time.monotonic() >= next_check:
                    await self.check_results()
                    next_check = time.monotonic() + 5
            except Exception as exc:
                self.telemetry.emit("supervisor.failed", level="ERROR", **error_details(exc))
            await asyncio.sleep(0.5)

    async def check_results(self):
        cursor = UUID(int=0)
        while not self.closed.is_set():
            rows = await asyncio.to_thread(
                self.repo.query,
                "SELECT * FROM agent.items WHERE NOT cancelled AND waiting "
                "AND selections<>'[]'::jsonb "
                "AND id>%s ORDER BY id LIMIT 100",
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
            "note": "核对所需分册是否齐全；NEEDS_REVIEW只提醒后台验收，不向用户报下载进度",
        }
        # 仅有部分成功不必打扰用户；失败需要决策，全部成功才评估完整分册。
        has_failure = any(x.get("state") in {"FAILED", "CANCELLED"} for x in outcomes)
        all_done = len(outcomes) == len(item["selections"]) and all(
            x.get("file_id") for x in outcomes
        )
        wanted = set(item["expected"].get("volumes", []))
        selected = {v for s in item["selections"] for v in s.get("expected", {}).get("volumes", [])}
        all_done = all_done and wanted <= selected
        if not has_failure and not all_done:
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
                    while True:
                        snapshot = await self.graph.aget_state(config)
                        ctx.seen_seq = snapshot.values.get("consumed_seq", 0)
                        result = await self.graph.ainvoke(
                            None if snapshot.next else {"messages": []},
                            config,
                            context=ctx,
                            durability="sync",
                        )
                        seq = result.get("consumed_seq", 0)
                        messages = result.get("messages", [])
                        last = messages[-1] if messages else None
                        content = (
                            last.text if isinstance(last, AIMessage) and not last.tool_calls else ""
                        )
                        items = await asyncio.to_thread(self.repo.items, cid)
                        candidate_ids = [
                            f"{x['id']}:{x['revision']}:{c['id']}"
                            for x in items
                            if not x["cancelled"]
                            for c in x["candidates"]
                        ]
                        if await asyncio.to_thread(
                            self.repo.finish, cid, seq, content, candidate_ids
                        ):
                            self.telemetry.emit(
                                "reply.committed",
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
