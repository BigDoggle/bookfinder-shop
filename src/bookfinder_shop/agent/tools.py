"""以服务器会话上下文包装 BookTools，模型不提供身份或来源凭据。"""

import asyncio
import hashlib
import json
import re
import time
from uuid import UUID, uuid5

from langchain.tools import ToolRuntime, tool
from pydantic import ValidationError

from ..books.matching import match_book
from ..books.models import BookfinderError, BookMetadata, Candidate, MatchStatus, SearchQuery
from .context import RunContext
from .status import selection_status
from .telemetry import error_details


def public_item(item):
    return {
        k: str(item[k]) if k == "id" else item[k]
        for k in (
            "id",
            "expected",
            "revision",
            "candidates",
            "selections",
            "confirmed",
            "cancelled",
        )
    }


def make_tools(repository, books, telemetry):
    async def invoke(runtime, name, action):
        ctx = runtime.context
        started = time.monotonic()
        telemetry.emit(
            "tool.started",
            conversation_id=ctx.cid,
            run_id=ctx.run_id,
            tool=name,
            call_id=runtime.tool_call_id,
        )
        try:
            value = await action(ctx)
        except BookfinderError as exc:
            value = {"error": exc.error.model_dump(mode="json")}
        except (ValueError, LookupError) as exc:
            telemetry.emit(
                "tool.rejected",
                conversation_id=ctx.cid,
                run_id=ctx.run_id,
                level="WARNING",
                tool=name,
                **error_details(exc),
            )
            value = {
                "error": {
                    "code": "INVALID_QUERY"
                    if isinstance(exc, ValidationError)
                    else "STALE_OR_INVALID_INPUT",
                    "message": "输入、归属或版本无效，请重新核对当前事项和确认消息",
                }
            }
        telemetry.emit(
            "tool.completed",
            conversation_id=ctx.cid,
            run_id=ctx.run_id,
            tool=name,
            call_id=runtime.tool_call_id,
            elapsed_ms=round((time.monotonic() - started) * 1000),
            result=value,
        )
        return value

    @tool
    async def search_books(
        query: SearchQuery,
        runtime: ToolRuntime[RunContext],
        item_id: str | None = None,
        revision: int | None = None,
    ) -> dict:
        """按书名/ISBN、edition、volumes、format搜索。修改已有事项必须传其item_id和revision。"""

        async def execute(ctx):
            q = query.model_copy(update={"limit": min(query.limit, 8)})
            expected = BookMetadata.model_validate(q.model_dump(exclude={"limit"})).model_dump(
                mode="json"
            )
            if item_id:
                current = await asyncio.to_thread(repository.item, ctx.cid, UUID(item_id))
                if current["revision"] != revision:
                    raise ValueError("stale")
            else:
                # 相同要求的重复搜索复用事项；不同书仍可在不同工具调用中并行查询。
                existing = await asyncio.to_thread(repository.items, ctx.cid)
                same = next(
                    (x for x in existing if x["expected"] == expected and not x["cancelled"]), None
                )
                if same:
                    item_id_value, rev = same["id"], same["revision"]
                else:
                    item_id_value, rev = None, None
            result = await books.search_books(q)
            candidates = []
            for hit in result.candidates[:8]:
                raw = hit.candidate.model_dump(mode="json")
                candidates.append(
                    {
                        "id": str(uuid5(UUID(str(ctx.cid)), json.dumps(raw, sort_keys=True))),
                        "candidate": raw,
                        "match": hit.match.model_dump(mode="json"),
                    }
                )
            op = (
                f"{ctx.seen_seq}:"
                + hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()
            )
            item = await asyncio.to_thread(
                repository.save_search,
                ctx.cid,
                op,
                expected,
                candidates,
                UUID(item_id) if item_id else item_id_value,
                revision if item_id else rev,
            )
            return {
                "item": public_item(item),
                "sources": [
                    {
                        "source": s.source,
                        "status": s.status,
                        "error": s.error.model_dump(mode="json") if s.error else None,
                    }
                    for s in result.sources
                ],
            }

        return await invoke(runtime, "search_books", execute)

    @tool
    async def prepare_book(
        item_id: str,
        candidate_id: str,
        revision: int,
        runtime: ToolRuntime[RunContext],
        confirmation_seq: int | None = None,
        retry_of_job_id: str | None = None,
    ) -> dict:
        """准备候选文件。未知匹配须用实际用户确认消息序号；重试仅限本事项已失败任务。"""

        async def execute(ctx):
            # 有新增输入时先让模型理解，不按旧要求产生副作用。
            if await asyncio.to_thread(repository.latest, ctx.cid) > ctx.seen_seq:
                return {"error": {"code": "NEW_INPUT_PENDING", "message": "先处理新增用户消息"}}
            item = await asyncio.to_thread(repository.item, ctx.cid, UUID(item_id))
            if item["revision"] != revision or item["cancelled"]:
                raise ValueError("stale")
            entry = next((x for x in item["candidates"] if x["id"] == candidate_id), None)
            if not entry:
                raise ValueError("candidate")
            candidate = Candidate.model_validate(entry["candidate"])
            expected = BookMetadata.model_validate(item["expected"])
            # 上下册候选逐册核对，不要求单个 PDF 同时包含全部分册。
            requested = set(expected.volumes)
            actual = set(candidate.metadata.volumes)
            part = expected.model_copy(
                update={
                    "volumes": candidate.metadata.volumes
                    if actual and (not requested or actual <= requested)
                    else expected.volumes
                }
            )
            match = match_book(candidate.metadata, part)
            confirmation = None
            if confirmation_seq is not None:
                message = await asyncio.to_thread(repository.message, ctx.cid, confirmation_seq)
                displayed = await asyncio.to_thread(
                    repository.displayed,
                    ctx.cid,
                    f"{item_id}:{revision}:{candidate_id}",
                    confirmation_seq,
                )
                text = message["content"].strip() if message and message["kind"] == "user" else ""
                explicit = text == f"确认候选 {candidate_id}"
                unambiguous = len(item["candidates"]) == 1 and bool(
                    re.fullmatch(r"(对|是的?|没错|就是这[本版个]|可以|确认)[，。！!~～ ]*", text)
                )
                if not displayed or not (explicit or unambiguous):
                    raise ValueError("confirmation")
                confirmation = {
                    "revision": revision,
                    "message_seq": confirmation_seq,
                    "candidate_id": candidate_id,
                }
            if match.status == MatchStatus.MISMATCH or (
                match.status != MatchStatus.MATCH and not confirmation
            ):
                return {
                    "error": {
                        "code": "CONFIRMATION_REQUIRED",
                        "message": "候选不明确，请先展示并确认",
                    }
                }
            if retry_of_job_id:
                if retry_of_job_id not in [s.get("job_id") for s in item["selections"]]:
                    raise ValueError("retry")
            result = await asyncio.to_thread(
                books.prepare_book,
                candidate,
                part,
                retry_of_job_id=UUID(retry_of_job_id) if retry_of_job_id else None,
            )
            selection = {
                "candidate_id": candidate_id,
                "expected": part.model_dump(mode="json"),
                **result.model_dump(mode="json"),
            }
            await asyncio.to_thread(
                repository.select, ctx.cid, UUID(item_id), revision, selection, confirmation
            )
            return {"item_id": item_id, "revision": revision, **selection}

        return await invoke(runtime, "prepare_book", execute)

    @tool
    async def get_download(
        item_id: str, runtime: ToolRuntime[RunContext], stop_waiting: bool = False
    ) -> dict:
        """查询本事项各册状态；用户取消时 stop_waiting=true，仅停止本事项等待和通知。"""

        async def execute(ctx):
            item = await asyncio.to_thread(repository.item, ctx.cid, UUID(item_id))
            if stop_waiting:
                if await asyncio.to_thread(repository.latest, ctx.cid) > ctx.seen_seq:
                    return {"error": {"code": "NEW_INPUT_PENDING"}}
                await asyncio.to_thread(repository.cancel, ctx.cid, item["id"], item["revision"])
                return {"item_id": item_id, "cancelled": True}
            results = []
            for s in item["selections"]:
                results.append(await asyncio.to_thread(selection_status, books, s))
            return {"item": public_item(item), "results": results}

        return await invoke(runtime, "get_download", execute)

    return [search_books, prepare_book, get_download]
