"""以服务器会话上下文包装 BookTools，模型不提供身份或来源凭据。"""

import asyncio
import json
import time
from typing import Annotated
from uuid import UUID, uuid5

import portalocker
from langchain.tools import ToolRuntime, tool
from pydantic import Field, StringConstraints, ValidationError

from ..books.links import library_link
from ..books.models import BookfinderError
from .context import RunContext
from .media import MediaError
from .repository import BOOK_LOOKUP, GENERAL_TASK, WEB_TASK_KINDS
from .telemetry import compact_exception, error_details


def matching_candidates(item):
    """展示前排除与用户要求明确冲突的候选。"""
    return [entry for entry in item["candidates"] if entry["match"]["status"] != "MISMATCH"]


def lookup_instruction(item):
    task = item["finder"]
    if "instruction" in task:
        return task["instruction"]
    # 旧网页任务仍可恢复；历史字段只作为线索交给 Worker 重新理解。
    labels = {
        "title": "书名",
        "authors": "作者线索",
        "institution": "机构线索",
        "edition": "版次",
        "language": "语言",
        "volumes": "分册",
        "isbns": "ISBN",
        "format": "格式",
    }
    lines = []
    for field, label in labels.items():
        value = item["expected"].get(field)
        if value:
            lines.append(f"{label} {'、'.join(value) if isinstance(value, list) else value}")
    if task.get("hint"):
        lines.append(task["hint"])
    return "请按旧任务线索找书。" + "；".join(lines)


def web_item(item, *, include_answer=False):
    """日常路由只看任务概览；主动查详情时才带完整答案和来源。"""
    task = item.get("finder") or {}
    status = instruction = None
    kind = task.get("kind")
    if kind in WEB_TASK_KINDS:
        status = "cancelled" if item["cancelled"] else task.get("status", task["phase"])
        instruction = lookup_instruction(item)
    view = {
        "id": str(item["id"]),
        "kind": kind,
        "title": task.get("title"),
        "instruction": instruction,
        "book_link_only": task.get("book_link_only", kind == BOOK_LOOKUP),
        "revision": item["revision"],
        "status": status,
        "candidates": web_candidates(item["candidates"]),
    }
    if view["book_link_only"] and not include_answer:
        # Worker 已用完整元数据核对。日常对话只需区分书名、版次和分册，详情可按需回读。
        for candidate in view["candidates"]:
            candidate["metadata"] = {
                k: v
                for k, v in candidate["metadata"].items()
                if k in {"title", "edition", "volumes"}
            }
    if include_answer:
        # 历史待补充任务可能只保存了 question。
        view["answer"] = task.get("answer") or task.get("question") or ""
    if include_answer and task.get("sources"):
        view["sources"] = task["sources"]
    return view


def web_candidates(entries):
    eligible = [entry for entry in entries if entry["match"]["status"] != "MISMATCH"]
    return [
        {
            "id": entry["id"],
            "metadata": entry["candidate"]["metadata"],
            "match": entry["match"],
            "source_available": bool(library_link(entry["candidate"])),
        }
        for entry in eligible[:8]
    ]


_STOP_CODES = frozenset({"AUTH_REQUIRED", "VERIFICATION_REQUIRED", "BUDGET_EXHAUSTED"})
WEB_TOOLS = frozenset(
    {
        "submit_task",
        "cancel_task",
        "get_task",
        "view_images",
    }
)
TaskInstruction = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2400)
]
TaskTitle = Annotated[
    str | None, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)
]
TaskImages = Annotated[list[UUID] | None, Field(max_length=4)]
TaskMessage = Annotated[int | None, Field(ge=1)]


def tool_failure(code, exc, retryable):
    """把真实错误交回模型。授权和额度不可当参数重试；长文本已压缩。"""
    stop = code in _STOP_CODES or not retryable
    hint = "不要重复调用。" if stop else "可以按上述原因改正或稍后重试。"
    message = compact_exception(exc, limit=640)
    if hint not in message:
        room = 700 - len(hint) - 1
        if len(message) > room:
            message = message[:room] + "…"
        message = f"{message} {hint}"
    return {
        "error": {
            "code": code,
            "retryable": not stop,
            "action": "stop" if stop else "retry",
            "message": message,
        }
    }


def expected_part(expected, metadata):
    # 多册需求可分别准备，每个候选只覆盖自己的分册。
    volumes = metadata.volumes
    if volumes and (not expected.volumes or set(volumes) <= set(expected.volumes)):
        return expected.model_copy(update={"volumes": volumes})
    return expected


def search_entry(cid, candidate, match):
    raw = candidate.model_dump(mode="json")
    return {
        "id": str(uuid5(UUID(str(cid)), json.dumps(raw, sort_keys=True))),
        "candidate": raw,
        "match": match.model_dump(mode="json"),
    }


def make_tools(repository, books, telemetry, media=None):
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
            await asyncio.to_thread(repository.conversation, ctx.cid)
            value = await action(ctx)
        except BookfinderError as exc:
            value = tool_failure(exc.error.code.value, exc, exc.error.retryable)
        except (ValueError, LookupError, TimeoutError, portalocker.exceptions.LockException) as exc:
            telemetry.emit(
                "tool.rejected",
                conversation_id=ctx.cid,
                run_id=ctx.run_id,
                level="WARNING",
                tool=name,
                **error_details(exc),
            )
            if isinstance(exc, MediaError):
                code, retryable = "MEDIA_UNAVAILABLE", True
            elif isinstance(exc, portalocker.exceptions.LockException):
                code, retryable = "BUSY", True
            elif isinstance(exc, ValidationError):
                code, retryable = "INVALID_QUERY", True
            elif isinstance(exc, TimeoutError):
                code, retryable = "TIMEOUT", True
            else:
                code, retryable = "STALE_OR_INVALID_INPUT", True
            value = tool_failure(code, exc, retryable)
        except Exception as exc:
            telemetry.emit("tool.failed", level="ERROR", tool=name, **error_details(exc))
            value = tool_failure(
                "TOOL_UNAVAILABLE", RuntimeError("工具暂时不可用，请停止此路线"), False
            )
        logged = value
        if name in WEB_TOOLS and isinstance(value, dict) and "item" in value:
            # 网页任务可包含用户原文和 Worker 成品，日志只需要任务标识及进度。
            item = value["item"]
            logged = {"item": {key: item[key] for key in ("id", "kind", "revision", "status")}}
        telemetry.emit(
            "tool.completed",
            conversation_id=ctx.cid,
            run_id=ctx.run_id,
            tool=name,
            call_id=runtime.tool_call_id,
            elapsed_ms=round((time.monotonic() - started) * 1000),
            result=logged,
        )
        return value

    @tool
    async def view_images(image_ids: list[str], runtime: ToolRuntime[RunContext]) -> dict:
        """回看当前会话中的历史图片引用，最多3张；不能读取其他会话。"""

        async def execute(ctx):
            if media is None or not image_ids or len(image_ids) > 3:
                raise MediaError("每次回看1～3张图片")
            images = []
            for mid in image_ids:
                row, _ = await asyncio.to_thread(media.get, ctx.cid, mid)
                images.append(media.describe(row))
            return {"images": images}

        return await invoke(runtime, "view_images", execute)

    async def submit_web_task(
        runtime,
        name,
        kind,
        instruction,
        image_ids,
        item_id,
        revision,
        title,
        message_seq,
        message_seqs=None,
        book_link_only=None,
    ):
        async def execute(ctx):
            if (item_id is None) != (revision is None):
                raise ValueError("更新必须提供任务编号与版本")
            selected = message_seqs
            if book_link_only and item_id is None and selected is None and message_seq is None:
                # 单条用户输入触发的找书可直接绑定原话；混合批次由 Router 明确挑选。
                batch = await asyncio.to_thread(
                    repository.uncommitted_inputs, ctx.cid, ctx.seen_seq
                )
                if len(batch) == 1 and batch[0]["kind"] == "user":
                    selected = [batch[0]["seq"]]
            item = await asyncio.to_thread(
                repository.change_lookup,
                ctx.cid,
                ctx.seen_seq,
                instruction=instruction,
                image_ids=image_ids,
                iid=item_id,
                revision=revision,
                title=" ".join(title.split()) if title else None,
                message_seq=message_seq,
                message_seqs=selected,
                kind=kind,
                book_link_only=book_link_only,
            )
            return {"item": web_item(item)}

        return await invoke(runtime, name, execute)

    @tool
    async def submit_book_lookup(
        runtime: ToolRuntime[RunContext],
        instruction: TaskInstruction,
        image_ids: TaskImages = None,
        item_id: UUID | None = None,
        revision: int | None = None,
        title: TaskTitle = None,
        message_seq: TaskMessage = None,
    ) -> dict:
        """分派找书、核对书目或版次的任务。说明保留用户原有线索和不确定项。

        title 是简短任务名，message_seq 关联用户消息，image_ids 引用相关封面。
        更新同一项时传 item_id、revision 和完整说明。省略图片保留原图，传空列表移除。
        """
        return await submit_web_task(
            runtime,
            "submit_book_lookup",
            BOOK_LOOKUP,
            instruction,
            image_ids,
            item_id,
            revision,
            title,
            message_seq,
        )

    @tool
    async def submit_task(
        runtime: ToolRuntime[RunContext],
        instruction: TaskInstruction,
        image_ids: TaskImages = None,
        item_id: UUID | None = None,
        revision: int | None = None,
        title: TaskTitle = None,
        message_seqs: Annotated[list[int] | None, Field(max_length=8)] = None,
        book_link_only: bool | None = None,
    ) -> dict:
        """将一个独立目标交给后台 Worker。只取图书来源链接时设 book_link_only=true。
        instruction 是完整自然语言委托。只传需要的用户消息序号 message_seqs 和图片 image_ids。
        同一目标的补充传原 item_id、revision，省略材料和书源限制表示沿用。
        交付内容改为撰写或分析时可将 book_link_only 改为 false。
        后台会主动回报。等待期间不用轮询或代写成品。
        """
        result = await submit_web_task(
            runtime,
            "submit_task",
            GENERAL_TASK,
            instruction,
            image_ids,
            item_id,
            revision,
            title,
            None,
            message_seqs,
            book_link_only,
        )
        if result.get("item", {}).get("status") in {"pending", "running"}:
            result["next_action"] = (
                "任务已安排，Worker 会自动回报。若本轮只有这项安排，"
                "用 CustomerReply(send=false) 结束。等 Worker 回报 need_input 后再追问。"
            )
        return result

    @tool
    async def cancel_task(item_id: UUID, revision: int, runtime: ToolRuntime[RunContext]) -> dict:
        """取消用户明确不再需要的任务。多项任务之间有歧义时先向用户确认。"""

        async def execute(ctx):
            item = await asyncio.to_thread(
                repository.change_lookup, ctx.cid, ctx.seen_seq, iid=item_id, revision=revision
            )
            return {"item": web_item(item)}

        return await invoke(runtime, "cancel_task", execute)

    @tool
    async def get_task(item_id: UUID, runtime: ToolRuntime[RunContext]) -> dict:
        """查询指定任务的进展或已完成的结果。等待后台回传时无需主动轮询。"""

        async def execute(ctx):
            item = await asyncio.to_thread(repository.item, ctx.cid, item_id)
            return {"item": web_item(item, include_answer=True)}

        return await invoke(runtime, "get_task", execute)

    return [
        submit_book_lookup,
        submit_task,
        cancel_task,
        get_task,
        view_images,
        # 保留旧检查点中已经发出、尚未执行的工具调用。
        cancel_task.model_copy(update={"name": "cancel_book_lookup"}),
        get_task.model_copy(update={"name": "get_book_lookup"}),
    ]
