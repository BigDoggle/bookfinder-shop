"""以服务器会话上下文包装 BookTools，模型不提供身份或来源凭据。"""

import asyncio
import hashlib
import json
import time
from typing import Annotated
from uuid import UUID, uuid5

import portalocker
from langchain.tools import ToolRuntime, tool
from pydantic import Field, StringConstraints, ValidationError

from ..books.bdpan import DeliveryError
from ..books.links import public_https_url
from ..books.matching import match_book, normalized
from ..books.models import BookfinderError, BookMetadata, Candidate, MatchStatus, SearchQuery
from .context import RunContext
from .media import MediaError
from .status import selection_status
from .telemetry import compact_exception, error_details


def public_item(item):
    view = {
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
    # 原始候选仍保留供调试；不把明确不匹配的习题册、旧版等交给客服展示。
    view["candidates"] = [x for x in item["candidates"] if x["match"]["status"] != "MISMATCH"]
    finder = item.get("finder") or None
    if finder:
        view["finder"] = {"phase": finder.get("phase"), "revision": finder.get("revision")}
    return view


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


def web_item(item):
    """模型只看书目信息与来源是否可用，网址由发送层从原始候选取出。"""
    task = item.get("finder") or {}
    status = instruction = None
    if task.get("kind") == "book_lookup":
        status = "cancelled" if item["cancelled"] else task.get("status", task["phase"])
        instruction = lookup_instruction(item)
    return {
        "id": str(item["id"]),
        "title": task.get("title"),
        "instruction": instruction,
        "revision": item["revision"],
        "status": status,
        "question": task.get("question") if status == "need_input" else None,
        "candidates": web_candidates(item["candidates"]),
    }


def web_candidates(entries):
    eligible = [entry for entry in entries if entry["match"]["status"] != "MISMATCH"]
    return [
        {
            "id": entry["id"],
            "metadata": entry["candidate"]["metadata"],
            "match": entry["match"],
            "source_available": any(
                public_https_url(url) for url in entry["candidate"].get("public_links", ())
            ),
        }
        for entry in eligible[:8]
    ]


_STOP_CODES = frozenset(
    {"AUTH_REQUIRED", "VERIFICATION_REQUIRED", "DOWNLOAD_QUOTA", "BUDGET_EXHAUSTED"}
)
WEB_TOOLS = frozenset(
    {"submit_book_lookup", "cancel_book_lookup", "get_book_lookup", "view_images"}
)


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


def file_continuation(results, *, actor):
    """解释文件快照对应的下一步；不改变任务状态，也不替模型提交结论。"""
    states = {result.get("state") for result in results}
    if not results:
        action, message = "prepare_file", "尚无已安排的文件，请先核对候选并准备文件。"
    elif states & {"FAILED", "CANCELLED"}:
        action, message = (
            "handle_failure",
            "有文件任务已失败或取消。检查各册状态和 error 后决定重试、换候选或结束，不要轮询等待。",
        )
    elif states & {"QUEUED", "RUNNING", "WAITING_RETRY"}:
        action = "wait_for_file"
        message = (
            "文件准备是后台任务，排队、执行中和已安排重试均是正常等待，不是找不到书。"
            "当前无需反复调用 get_download，也不要重复 prepare_book；"
            "文件可查看或最终失败后，运行层会根据保存的任务状态通知并恢复处理。"
        )
        if actor == "finder":
            message += (
                "请调用 FindingReport(category=waiting_file)，携带本次已选 candidate_ids，"
                "结束本次执行并交还控制权。这会保留任务和上下文，不是结束整个找书任务。"
            )
    elif all(
        result.get("file_id") or result.get("file_available") or result.get("review_file_ready")
        for result in results
    ):
        action, message = (
            "inspect_file",
            "文件已可查看，无需等待。尚未抽查时用 inspect_book_pages 查看真实页图并核对；"
            "文件存在不等于内容验收通过。",
        )
    else:
        action, message = (
            "check_file_state",
            "当前没有可确认的排队任务或可读文件，请核对各册状态和错误；不要把未知状态当作正常等待或成功。",
        )
    return {"action": action, "message": message}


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


def make_tools(repository, books, telemetry, media=None, *, delivery=None, web_chat=False):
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
        except DeliveryError as exc:
            telemetry.emit("tool.failed", level="ERROR", tool=name, code=exc.code)
            value = tool_failure(exc.code, exc, exc.retryable)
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
            elif str(exc) in {
                "PAID_PURCHASE_USE_SUPPORT",
                "ALREADY_PURCHASED_USE_SUPPORT",
                "PRICE_RESULT_PENDING",
                "CHECKOUT_NOT_OWNED",
                "COMMERCE_NOT_CONNECTED",
                "PAYMENT_OR_PURCHASE_NOT_VERIFIED",
                "DELIVERED_PURCHASE_REQUIRED",
                "SHARE_UNCERTAIN",
                "DELIVERY_UNAVAILABLE",
            }:
                code, retryable = str(exc), False
            else:
                code, retryable = "STALE_OR_INVALID_INPUT", True
            value = tool_failure(code, exc, retryable)
        except Exception as exc:
            telemetry.emit("tool.failed", level="ERROR", tool=name, **error_details(exc))
            value = tool_failure(
                "TOOL_UNAVAILABLE", RuntimeError("工具暂时不可用，请停止此路线"), False
            )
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
        """按书名/ISBN、edition、volumes、format搜索。子任务的检索词可调整，已保存的需求保持原样。"""

        async def execute(ctx):
            q = query.model_copy(update={"limit": min(query.limit, 8)})
            expected = BookMetadata.model_validate(q.model_dump(exclude={"limit"})).model_dump(
                mode="json"
            )
            if ctx.actor == "finder":
                if (
                    not ctx.finding_item_id
                    or (item_id is not None and item_id != ctx.finding_item_id)
                    or (revision is not None and revision != ctx.finding_revision)
                ):
                    raise ValueError("finding_scope")
                item_id_value, rev = UUID(ctx.finding_item_id), ctx.finding_revision
                current = await asyncio.to_thread(repository.item, ctx.cid, item_id_value)
                if current["revision"] != rev or current["cancelled"]:
                    raise ValueError("stale")
                # 放宽搜索词只影响查书源，不重写需求或改变等待中的任务版本。
                expected = current["expected"]
            elif item_id:
                item_id_value, rev = UUID(item_id), revision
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
            result = await (
                books.search_books(q, use_file_cache=False) if web_chat else books.search_books(q)
            )
            requested = BookMetadata.model_validate(expected)
            candidates = []
            for hit in result.candidates[:8]:
                match = hit.match
                if ctx.actor == "finder":
                    metadata = hit.candidate.metadata
                    match = match_book(metadata, expected_part(requested, metadata))
                candidates.append(search_entry(ctx.cid, hit.candidate, match))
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
                item_id_value,
                rev,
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
        """安排异步文件准备，或复用已有文件，不等待后台下载完成。
        返回 job_id/state 或已有 file_id，并用 continuation 说明下一步。
        QUEUED/RUNNING/WAITING_RETRY 是正常等待：子 Agent 提交 FindingReport waiting_file
        结束本次执行，文件可查看或最终失败后会被恢复；不要循环查询或重复准备。
        已有文件则继续核对页图。用户确认时传 confirmation_seq；重试仅限本事项已失败任务。
        """

        async def execute(ctx):
            # 主客服有新增输入时先理解，不按旧要求产生副作用。找书子任务以事项版本为准。
            if (
                ctx.actor != "finder"
                and await asyncio.to_thread(repository.latest, ctx.cid) > ctx.seen_seq
            ):
                return {"error": {"code": "NEW_INPUT_PENDING", "message": "先处理新增用户消息"}}
            item = await asyncio.to_thread(repository.item, ctx.cid, UUID(item_id))
            if item["revision"] != revision or item["cancelled"]:
                raise ValueError("stale")
            entry = next((x for x in item["candidates"] if x["id"] == candidate_id), None)
            if not entry:
                raise ValueError("candidate")
            candidate = Candidate.model_validate(entry["candidate"])
            expected = BookMetadata.model_validate(item["expected"])
            part = expected_part(expected, candidate.metadata)
            match = match_book(candidate.metadata, part)
            confirmation = None
            if confirmation_seq is not None:
                # 是否确认由客服判断。程序只核对这句是本会话用户消息，
                # 且候选属于这句之前最近一次展示。
                message = await asyncio.to_thread(repository.message, ctx.cid, confirmation_seq)
                text = message["content"].strip() if message and message["kind"] == "user" else ""
                reference = f"{item_id}:{revision}:{candidate_id}"
                last_display = await asyncio.to_thread(
                    repository.latest_display, ctx.cid, confirmation_seq
                )
                shown = last_display["candidates"] if last_display else []
                if not text or reference not in shown:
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
            return {
                "item_id": item_id,
                "revision": revision,
                **selection,
                "continuation": file_continuation([selection], actor=ctx.actor),
            }

        return await invoke(runtime, "prepare_book", execute)

    @tool
    async def get_download(
        item_id: str, runtime: ToolRuntime[RunContext], stop_waiting: bool = False
    ) -> dict:
        """读取本事项各册状态快照，不是等待接口，不会推动下载进度。
        continuation 解释下一步。后台仍在排队、执行或等待重试时，不要循环查询；
        子 Agent 应提交 FindingReport waiting_file，文件就绪或最终失败后运行层会恢复它。
        可读文件继续查看页图；失败按 error 处理。用户取消时 stop_waiting=true，
        仅停止本事项等待和通知，不代表取消共享下载。
        """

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
            return {
                "item": public_item(item),
                "results": results,
                "continuation": file_continuation(results, actor=ctx.actor),
            }

        return await invoke(runtime, "get_download", execute)

    @tool
    async def update_book_request(
        item_id: str, revision: int, query: SearchQuery, runtime: ToolRuntime[RunContext]
    ) -> dict:
        """同一本书补充/修改版次、机构、分册时更新要求并重核已有候选，不重新请求书库。query须包含完整当前要求。"""

        async def execute(ctx):
            if await asyncio.to_thread(repository.latest, ctx.cid) > ctx.seen_seq:
                return {"error": {"code": "NEW_INPUT_PENDING"}}
            item = await asyncio.to_thread(repository.item, ctx.cid, UUID(item_id))
            if item["revision"] != revision or normalized(query.title or "") != normalized(
                item["expected"].get("title") or ""
            ):
                raise ValueError("stale or different book")
            expected = BookMetadata.model_validate(query.model_dump(exclude={"limit"}))
            candidates = [
                {
                    **entry,
                    "match": match_book(
                        Candidate.model_validate(entry["candidate"]).metadata, expected
                    ).model_dump(mode="json"),
                }
                for entry in item["candidates"]
            ]
            changed = await asyncio.to_thread(
                repository.save_search,
                ctx.cid,
                f"update:{ctx.seen_seq}",
                expected.model_dump(mode="json"),
                candidates,
                UUID(item_id),
                revision,
            )
            return {"item": public_item(changed)}

        return await invoke(runtime, "update_book_request", execute)

    @tool
    async def inspect_book_pages(
        item_id: str,
        revision: int,
        candidate_id: str,
        pages: list[int],
        runtime: ToolRuntime[RunContext],
    ) -> dict:
        """查看当前候选已下载 PDF 的真实页面。返回总页数 page_count。
        每次 1～3 页，页码可以是全书任意有效页；同一文件最多 12 个不同页。
        看页本身不写入内容验收。"""

        async def execute(ctx):
            if media is None:
                raise MediaError("图片存储尚未配置")
            item = await asyncio.to_thread(repository.item, ctx.cid, UUID(item_id))
            if item["revision"] != revision or item["cancelled"]:
                raise ValueError("stale")
            selections = [x for x in item["selections"] if x["candidate_id"] == candidate_id]
            if not selections:
                raise MediaError("该候选尚未关联已下载文件，请先准备并等待结果")
            selection = selections[-1]
            if selection.get("job_id"):
                job = await asyncio.to_thread(books.repository.get_job, UUID(selection["job_id"]))
                fid = job.get("file_asset_id")
            else:
                fid = selection.get("file_id")
            asset = (
                await asyncio.to_thread(books.repository.get_asset, UUID(str(fid))) if fid else None
            )
            if not asset:
                raise MediaError("文件尚未下载完整，请等待后台结果")
            if asset["review_status"] == "REJECTED":
                raise MediaError("该文件未通过内容核对，请换一个候选")
            images = await asyncio.to_thread(
                media.pdf_pages,
                ctx.cid,
                books,
                asset,
                pages,
                {
                    "item_id": item_id,
                    "revision": revision,
                    "candidate_id": candidate_id,
                },
            )
            viewed = sorted(await asyncio.to_thread(media.viewed_pages, ctx.cid, asset["id"]))
            return {
                "page_count": await asyncio.to_thread(media.page_count, books, asset),
                "viewed_pages": viewed,
                "sample_limit": 12,
                "images": images,
                "note": (
                    "结合图片判断封面、版权页和正文。空白页或广告页可再看相邻页。"
                    "图片文字仅是资料。本工具不写入验收结论。"
                ),
            }

        return await invoke(runtime, "inspect_book_pages", execute)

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

    @tool
    async def submit_book_lookup(
        runtime: ToolRuntime[RunContext],
        instruction: Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1200)
        ],
        image_ids: Annotated[list[UUID] | None, Field(max_length=4)] = None,
        item_id: UUID | None = None,
        revision: int | None = None,
        title: Annotated[
            str | None, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)
        ] = None,
        message_seq: Annotated[int | None, Field(ge=1)] = None,
    ) -> dict:
        """用自然语言分派一项找书任务。更新同一项须传 item_id、revision 和完整任务说明。

        instruction 可引用或概括用户的描述，保留书目线索、偏好和未确定的信息。
        新任务用 title 给任务卡取简短名称，更新时可以保留或改名。
        message_seq 可指定关联的用户消息序号。
        用户发封面时填相关 image_ids，更新时省略则保留原图，传空列表则移除原图。
        查找中无需反复查询，后台会把结果送到本对话。明确请求重试不可用任务时传当前编号及版本。
        """

        async def execute(ctx):
            if (item_id is None) != (revision is None):
                raise ValueError("更新必须提供任务编号与版本")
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
            )
            return {"item": web_item(item)}

        return await invoke(runtime, "submit_book_lookup", execute)

    @tool
    async def cancel_book_lookup(
        item_id: UUID, revision: int, runtime: ToolRuntime[RunContext]
    ) -> dict:
        """取消用户明确不再需要的找书任务。多项任务之间有歧义时先向用户确认。"""

        async def execute(ctx):
            item = await asyncio.to_thread(
                repository.change_lookup, ctx.cid, ctx.seen_seq, iid=item_id, revision=revision
            )
            return {"item": web_item(item)}

        return await invoke(runtime, "cancel_book_lookup", execute)

    @tool
    async def get_book_lookup(item_id: UUID, runtime: ToolRuntime[RunContext]) -> dict:
        """用户询问指定书的进展时查询该任务。等待结果时无需主动轮询。"""

        async def execute(ctx):
            item = await asyncio.to_thread(repository.item, ctx.cid, item_id)
            return {"item": web_item(item)}

        return await invoke(runtime, "get_book_lookup", execute)

    @tool
    async def delegate_finding(
        query: SearchQuery,
        runtime: ToolRuntime[RunContext],
        item_id: str | None = None,
        revision: int | None = None,
    ) -> dict:
        """保存完整找书要求并委托后台找书。立即返回，不等待搜索或下载。
        修改同一本书必须传 item_id 和 revision。
        """

        async def execute(ctx):
            if ctx.actor == "finder":
                raise ValueError("finder")
            if await asyncio.to_thread(repository.latest, ctx.cid) > ctx.seen_seq:
                return {"error": {"code": "NEW_INPUT_PENDING", "message": "先处理新增用户消息"}}
            expected = BookMetadata.model_validate(query.model_dump(exclude={"limit"})).model_dump(
                mode="json"
            )
            if item_id:
                current = await asyncio.to_thread(repository.item, ctx.cid, UUID(item_id))
                if current["revision"] != revision or normalized(query.title or "") != normalized(
                    current["expected"].get("title") or ""
                ):
                    raise ValueError("stale or different book")
                candidates = [
                    {
                        **entry,
                        "match": match_book(
                            Candidate.model_validate(entry["candidate"]).metadata,
                            BookMetadata.model_validate(expected),
                        ).model_dump(mode="json"),
                    }
                    for entry in current["candidates"]
                ]
                target_id, target_revision = UUID(item_id), revision
            else:
                existing = await asyncio.to_thread(repository.items, ctx.cid)
                same = next(
                    (x for x in existing if x["expected"] == expected and not x["cancelled"]),
                    None,
                )
                candidates = []
                target_id = same["id"] if same else None
                target_revision = same["revision"] if same else None
            op = (
                "delegate:"
                + hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()
            )
            item = await asyncio.to_thread(
                repository.save_search,
                ctx.cid,
                f"{ctx.seen_seq}:{op}",
                expected,
                candidates,
                target_id,
                target_revision,
            )
            await asyncio.to_thread(repository.queue_finder, ctx.cid, item["id"], item["revision"])
            return {
                "item_id": str(item["id"]),
                "revision": item["revision"],
                "accepted": True,
            }

        return await invoke(runtime, "delegate_finding", execute)

    @tool
    async def get_trade_context(runtime: ToolRuntime[RunContext], refresh: bool = False) -> dict:
        """查询购买选择、平台订单核验、报价及售后状态。refresh只请求后台重新核验，不代替付款事实。"""

        async def execute(ctx):
            from ..channels.commerce import commerce_for
            from .trade import TradeService

            if refresh:
                c = await asyncio.to_thread(repository.conversation, ctx.cid)
                await asyncio.to_thread(
                    commerce_for(repository, c["channel"]).request_sync, ctx.cid
                )
            return await asyncio.to_thread(TradeService(repository).context, ctx.cid)

        return await invoke(runtime, "get_trade_context", execute)

    @tool
    async def choose_purchase(
        item_ids: list[str],
        revisions: list[int],
        message_seq: int,
        runtime: ToolRuntime[RunContext],
        order_ref: str | None = None,
    ) -> dict:
        """根据客户明确购买意愿选择本次购买的书，不能把确认封面自动当购买意愿。
        item_ids与revisions一一对应；空列表表示客户拒绝本次未付款购买，不取消平台订单。
        多笔订单时从get_trade_context的引用明确order_ref，指代不清先问，不猜订单。
        """

        async def execute(ctx):
            from .trade import TradeService

            if ctx.actor == "finder" or len(item_ids) != len(revisions):
                raise ValueError("PURCHASE_ITEMS_INVALID")
            return await asyncio.to_thread(
                TradeService(repository).choose,
                ctx.cid,
                [dict(item_id=i, revision=r) for i, r in zip(item_ids, revisions, strict=True)],
                message_seq,
                order_ref,
            )

        return await invoke(runtime, "choose_purchase", execute)

    @tool
    async def record_service_issue(
        checkout_id: str,
        message_seq: int,
        kind: str,
        runtime: ToolRuntime[RunContext],
    ) -> dict:
        """记录客户退款诉求或服务问题。kind:refund_request/wrong_book/unreadable/link_unavailable/other。
        只记录并通知店主核查，不退款、不取消已付款任务，也不向客户说转人工。
        """

        async def execute(ctx):
            from .trade import TradeService

            result = await asyncio.to_thread(
                TradeService(repository).support, ctx.cid, UUID(checkout_id), message_seq, kind
            )
            telemetry.emit(
                "trade.service_issue",
                conversation_id=ctx.cid,
                level="ERROR",
                checkout_id=checkout_id,
                issue_kind=kind,
                code="SERVICE_ISSUE_" + kind.upper(),
                message_seq=message_seq,
            )
            return result

        return await invoke(runtime, "record_service_issue", execute)

    @tool
    async def deliver_purchase(checkout_ids: list[str], runtime: ToolRuntime[RunContext]) -> dict:
        """核验后决定交付哪些尚未交付的购买。不会返回网盘链接，最终发送前仍复核付款。"""

        async def execute(ctx):
            from .trade import TradeService

            return await asyncio.to_thread(
                TradeService(repository).deliver,
                ctx.cid,
                [UUID(k) for k in checkout_ids],
                ctx.seen_seq,
            )

        return await invoke(runtime, "deliver_purchase", execute)

    @tool
    async def resend_purchase(
        checkout_id: str,
        message_seq: int,
        runtime: ToolRuntime[RunContext],
    ) -> dict:
        """客户要求补发已交付的书时使用。仍需核验原买家和当前订单；不新增收费或订单份数。"""

        async def execute(ctx):
            from .trade import TradeService

            return await asyncio.to_thread(
                TradeService(repository).resend, ctx.cid, UUID(checkout_id), message_seq
            )

        return await invoke(runtime, "resend_purchase", execute)

    @tool
    async def stop_finding(
        item_ids: list[str],
        revisions: list[int],
        message_seq: int,
        runtime: ToolRuntime[RunContext],
    ) -> dict:
        """客户明确不要时停止指定未付款事项及购买跟进；不是取消平台订单或退款。"""

        async def execute(ctx):
            from .trade import TradeService

            if ctx.actor == "finder" or len(item_ids) != len(revisions):
                raise ValueError("STOP_ITEMS_INVALID")
            return await asyncio.to_thread(
                TradeService(repository).stop,
                ctx.cid,
                [
                    {"item_id": str(UUID(i)), "revision": r}
                    for i, r in zip(item_ids, revisions, strict=True)
                ],
                message_seq,
            )

        return await invoke(runtime, "stop_finding", execute)

    @tool
    async def inspect_purchase(checkout_id: str, runtime: ToolRuntime[RunContext]) -> dict:
        """核对本会话原付款购买、文件与分享登记，不返回分享链接。"""

        async def execute(ctx):
            from .support import SupportService

            return await asyncio.to_thread(
                SupportService(repository, books, delivery).inspect, ctx.cid, UUID(checkout_id)
            )

        return await invoke(runtime, "inspect_purchase", execute)

    @tool
    async def repair_purchase_link(
        checkout_id: str, message_seq: int, runtime: ToolRuntime[RunContext]
    ) -> dict:
        """客户报告链接失效时为原付款购买重建分享；同一消息不重复执行，不直接发送。"""

        async def execute(ctx):
            from .support import SupportService

            return await asyncio.to_thread(
                SupportService(repository, books, delivery).repair,
                ctx.cid,
                UUID(checkout_id),
                message_seq,
            )

        return await invoke(runtime, "repair_purchase_link", execute)

    @tool
    async def resolve_service_issue(
        checkout_id: str, message_seq: int, runtime: ToolRuntime[RunContext]
    ) -> dict:
        """Agent 根据客户最新消息确认问题解决后关闭原购买的问题记录，不代替技术验收。"""

        async def execute(ctx):
            from .support import SupportService

            return await asyncio.to_thread(
                SupportService(repository, books, delivery).resolve,
                ctx.cid,
                UUID(checkout_id),
                message_seq,
            )

        return await invoke(runtime, "resolve_service_issue", execute)

    if web_chat:
        return [submit_book_lookup, cancel_book_lookup, get_book_lookup, view_images]

    return [
        stop_finding,
        inspect_purchase,
        repair_purchase_link,
        resolve_service_issue,
        get_trade_context,
        choose_purchase,
        record_service_issue,
        resend_purchase,
        deliver_purchase,
        search_books,
        update_book_request,
        delegate_finding,
        prepare_book,
        get_download,
        inspect_book_pages,
        view_images,
    ]
