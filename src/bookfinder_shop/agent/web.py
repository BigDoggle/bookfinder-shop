"""网页找书助手；公网经 HTTPS 反向代理，网页访客共用对话工作区。"""

import asyncio
import os
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, ConnectionPool
from pydantic import BaseModel, Field, model_validator

from ..books.sources import search_service
from ..books.tools import BookTools
from .alerts import FeishuAlerter
from .harness import build_harness
from .lookup import build_worker
from .media import MAX_UPLOAD, MediaError, MediaStore
from .repository import AgentRepository
from .service import AgentService
from .settings import Settings
from .sqlite_repository import SQLiteWebRepository
from .telemetry import Telemetry, error_details
from .titles import ConversationTitleGenerator, build_title_model

CONVERSATION_UNDO_WINDOW = timedelta(seconds=5)
WEB_WORKSPACE_ID = "shared-web-workspace"
TASK_ACTIONS = frozenset(
    {
        "queued",
        "updated",
        "preparing",
        "searching",
        "checking",
        "working",
        "web_search",
        "reading",
        "found",
        "completed",
        "need_input",
        "not_found",
        "unavailable",
        "cancelled",
        "paused",
    }
)


class MessageInput(BaseModel):
    external_id: UUID
    content: str = Field(default="", max_length=8000)
    media_ids: list[UUID] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def not_blank(self):
        self.content = self.content.strip()
        if not self.content and not self.media_ids:
            raise ValueError("消息不能为空")
        return self


class ModeInput(BaseModel):
    paused: bool


class RenameInput(BaseModel):
    title: str = Field(min_length=1, max_length=80)


def conversation_card(row):
    return {key: row[key] for key in ("id", "title", "paused", "channel")}


def task_cards(rows, messages, replies, *, paused):
    """投影访客可见的动作、执行步骤、短标题和消息定位点。"""
    user_seqs = {row["seq"] for row in messages}
    reply_seqs = {
        ref.rpartition(":")[0]: reply["input_seq"]
        for reply in replies
        for ref in reply["candidates"]
    }
    cards = []
    for row in rows:
        iid, revision = str(row["id"]), row["revision"]
        if row["cancelled"]:
            state, action = "closed", "cancelled"
        elif row["phase"] == "pending":
            state, action = "active", "updated" if revision > 1 else "queued"
        elif row["phase"] == "running":
            state, action = "active", row["activity"] or "preparing"
        else:
            action = row["result"] or "unavailable"
            state = {"found": "done", "completed": "done", "need_input": "waiting"}.get(
                action, "closed"
            )
        if paused and state == "active":
            state, action = "waiting", "paused"

        # 历史动作码继续用于调度展示，只有模型明确给出的公开说明才进入执行路径。
        steps, path = [], []
        current_caption = ""
        for step in row.get("steps") or []:
            code = step.get("action") if isinstance(step, dict) else step
            if not isinstance(code, str) or code not in TASK_ACTIONS:
                continue
            steps.append(code)
            if code in {"queued", "updated"}:
                current_caption = ""
            if isinstance(step, dict) and isinstance(step.get("text"), str) and step["text"]:
                current_caption = step["text"]
                if not path or path[-1] != current_caption:
                    path.append(current_caption)
            elif code in {
                "cancelled",
                "found",
                "completed",
                "unavailable",
                "not_found",
                "need_input",
            }:
                current_caption = ""
        if action in TASK_ACTIONS and (not steps or steps[-1] != action):
            steps.append(action)
        target = reply_seqs.get(f"{iid}:{revision}")
        anchor = {"role": "assistant", "seq": target} if target is not None else None
        if anchor is None and row["request_seq"] in user_seqs:
            anchor = {"role": "user", "seq": row["request_seq"]}
        cards.append(
            {
                "id": iid,
                "title": " ".join((row["title"] or "找书").split())[:32] or "找书",
                "revision": revision,
                "state": state,
                "action": action,
                "steps": steps,
                "path": path,
                "caption": "" if action == "paused" else current_caption,
                "anchor": anchor,
            }
        )
    return cards


def web_reply(row):
    return {key: row[key] for key in ("input_seq", "content", "images", "created_at")}


@asynccontextmanager
async def open_databases(config):
    if config.sqlite_path is not None:
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        repo = SQLiteWebRepository(config.sqlite_path)
        await asyncio.to_thread(repo.initialize)
        checkpoint_path = repo.path.with_name(repo.path.name + ".checkpoints")
        async with AsyncSqliteSaver.from_conn_string(str(checkpoint_path)) as saver:
            await saver.setup()
            await saver.conn.execute("PRAGMA busy_timeout=10000")
            yield repo, saver
        return

    # 每个 Router 和 Worker 可持有一个连接级锁，业务短事务使用其余连接。
    pool_size = max(12, config.concurrency * 2 + 4)
    async with AsyncExitStack() as stack:
        pool = stack.enter_context(
            ConnectionPool(
                config.database_url,
                min_size=1,
                max_size=pool_size,
                timeout=10,
            )
        )
        await asyncio.to_thread(pool.wait, 10)
        repo = AgentRepository(pool, channel="web")
        await asyncio.to_thread(repo.initialize)
        checkpoints = await stack.enter_async_context(
            AsyncConnectionPool(
                config.database_url,
                min_size=1,
                max_size=6,
                open=False,
                kwargs={
                    "autocommit": True,
                    "prepare_threshold": 0,
                    "row_factory": dict_row,
                    "options": "-c search_path=agent_checkpoints,public",
                },
            )
        )
        await checkpoints.wait(10)
        saver = AsyncPostgresSaver(checkpoints)
        await saver.setup()
        yield repo, saver


def create_app(
    settings=None,
    *,
    graph_factory=build_harness,
    books_override=None,
    worker_factory=build_worker,
    title_model_factory=build_title_model,
):
    @asynccontextmanager
    async def lifespan(app):
        config = settings or Settings.from_env()
        try:
            alerter = FeishuAlerter.from_env(directory=config.log_root / "alert-outbox")
            alert_state = "ready" if alerter else "disabled"
        except ValueError:
            alerter = None
            alert_state = "misconfigured"
        telemetry = Telemetry(config.log_root, alerter)
        try:
            # 驱动与 HTTP SDK 不应自行输出请求正文或连接信息；诊断由结构化日志负责。
            import logging

            for name in ("httpx", "httpcore", "openai", "psycopg.pool"):
                logging.getLogger(name).setLevel(logging.CRITICAL)
            async with open_databases(config) as (repo, saver):
                # 网页读写和后台任务都使用固定范围，原访客的记录保留在各自范围。
                repo = repo.for_visitor(WEB_WORKSPACE_ID)
                login_file = os.getenv("ZLIBRARY_LOGIN_FILE")
                try:
                    search = search_service(
                        login_file=Path(login_file) if login_file else None,
                        work_directory=config.storage_root / "mcp-search",
                    )
                except ValueError:
                    # 未配置书源时仍允许通用任务运行；损坏的账号配置必须显式报错。
                    configured = bool(
                        login_file
                        or os.getenv("ZLIBRARY_ORIGIN")
                        or os.getenv("LIBGEN_MCP_EXECUTABLE")
                    )
                    if configured:
                        raise
                    search = None
                books = books_override or BookTools(search)
                graph = graph_factory(
                    config,
                    repo,
                    books,
                    telemetry,
                    saver,
                )
                service = AgentService(
                    graph,
                    repo,
                    telemetry,
                    config,
                    worker_graph=worker_factory(config, repo, books, telemetry, saver),
                )
                app.state.settings, app.state.repo = config, repo
                app.state.telemetry, app.state.service = telemetry, service
                telemetry.emit(
                    "alerts." + alert_state,
                    level="ERROR" if alert_state == "misconfigured" else "INFO",
                )
                app.state.books = books
                app.state.media = MediaStore(config.storage_root, repo)
                app.state.titles = None
                if title_model_factory is not None:
                    app.state.titles = ConversationTitleGenerator(
                        repo, title_model_factory(config), app.state.media, telemetry
                    )
                telemetry.emit(
                    "server.started",
                    model=config.model,
                    search_configured=search is not None,
                    book_sources=[s.name for s in search.adapters] if search else [],
                )
                await service.start()
                titles = app.state.titles
                naming = (
                    asyncio.create_task(titles.run(), name="conversation-titles")
                    if titles
                    else None
                )
                try:
                    yield
                finally:
                    if naming:
                        naming.cancel()
                        await asyncio.gather(naming, return_exceptions=True)
                    await service.close()
                    telemetry.emit("server.stopped")
        except Exception as exc:
            telemetry.emit("server.failed", level="ERROR", **error_details(exc))
            raise RuntimeError("控制台启动或运行失败，请检查 events.jsonl") from None
        finally:
            telemetry.close()

    app = FastAPI(
        title="找书助手",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.middleware("http")
    async def protect(request: Request, call_next):
        # 远程访问由反向代理提供 HTTPS。本机明文仅限回环地址。
        host = request.url.hostname
        local_host = host in {"127.0.0.1", "localhost", "::1", "testserver"}
        local_client = request.client and request.client.host in {"127.0.0.1", "::1", "testclient"}
        secure = request.url.scheme == "https"
        if not (secure or (local_host and local_client)):
            return JSONResponse({"error": "请使用 HTTPS 访问"}, status_code=403)
        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.headers.get('host')}":
            return JSONResponse({"error": "仅允许同源访问"}, status_code=403)
        response = await call_next(request)
        if (
            request.url.path.startswith("/static/fonts/")
            and request.url.path.endswith(".woff2")
            and response.status_code in {200, 206, 304}
        ):
            # Windows 的 MIME 表可能把 WOFF2 当作通用二进制文件。
            response.headers["Content-Type"] = "font/woff2"
            response.headers["Cache-Control"] = "public, max-age=86400"
        else:
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'none'"
        )
        return response

    @app.exception_handler(Exception)
    async def exception_handler(request, exc):
        request.app.state.telemetry.emit(
            "http.failed", level="ERROR", route=request.url.path, **error_details(exc)
        )
        return JSONResponse({"error": "这次请求没有完成，请稍后再试"}, status_code=500)

    static = Path(str(files(__package__).joinpath("static")))
    app.mount("/static/fonts", StaticFiles(directory=static / "fonts"), name="fonts")

    @app.get("/static/{name}")
    async def assets(name: str):
        if name not in {
            "app.js",
            "mascot.js",
            "style.css",
            "markdown-it.min.js",
            "message-markdown.js",
        }:
            raise HTTPException(404)
        return FileResponse(static / name)

    @app.get("/")
    async def index():
        return FileResponse(static / "index.html")

    @app.get("/healthz")
    async def health(request: Request):
        # 仅本机发布探针可读取身份信息，不暴露会话、密钥或运行配置。
        if not request.client or request.client.host not in {"127.0.0.1", "::1", "testclient"}:
            raise HTTPException(403, "仅允许本机健康检查")
        import json

        release = os.getenv("BOOKFINDER_RELEASE_FILE")
        return {
            "status": "ok",
            "pid": os.getpid(),
            "release_id": json.loads(Path(release).read_text())["release_id"]
            if release
            else "development",
        }

    @app.get("/api/status")
    async def status():
        return {"connected": True}

    @app.get("/api/conversations")
    async def conversations(request: Request, deleted: bool = False):
        rows = await asyncio.to_thread(request.app.state.repo.conversations, deleted)
        return [
            {
                **conversation_card(row),
                "title_pending": bool(request.app.state.titles and row["title_pending"]),
            }
            for row in rows
        ]

    @app.post("/api/conversations")
    async def create(request: Request):
        return conversation_card(await asyncio.to_thread(request.app.state.repo.create))

    @app.patch("/api/conversations/{cid}")
    async def rename_conversation(cid: UUID, body: RenameInput, request: Request):
        try:
            row = await asyncio.to_thread(request.app.state.repo.rename, cid, body.title)
        except LookupError:
            raise HTTPException(404, "会话不存在") from None
        except ValueError:
            raise HTTPException(400, "标题需为1～80个字符") from None
        request.app.state.telemetry.emit("conversation.renamed", conversation_id=cid)
        return conversation_card(row)

    @app.delete("/api/conversations/{cid}")
    async def delete_conversation(cid: UUID, request: Request):
        try:
            deleted_at = await asyncio.to_thread(request.app.state.repo.archive, cid)
        except LookupError:
            raise HTTPException(404, "会话不存在") from None
        task = request.app.state.service.active.get(str(cid))
        if task:
            task.cancel()
        request.app.state.telemetry.emit("conversation.deleted", conversation_id=cid)
        remaining = deleted_at + CONVERSATION_UNDO_WINDOW - datetime.now(UTC)
        undo_ms = max(0, int(min(CONVERSATION_UNDO_WINDOW, remaining).total_seconds() * 1000))
        return {"deleted": True, "recoverable": undo_ms > 0, "undo_ms": undo_ms}

    @app.post("/api/conversations/{cid}/restore")
    async def restore_conversation(cid: UUID, request: Request):
        try:
            row = await asyncio.to_thread(
                request.app.state.repo.restore, cid, window=CONVERSATION_UNDO_WINDOW
            )
        except LookupError:
            raise HTTPException(404, "对话不存在或撤销时间已结束") from None
        request.app.state.telemetry.emit("conversation.restored", conversation_id=cid)
        return conversation_card(row)

    @app.get("/api/conversations/{cid}")
    async def detail(cid: UUID, request: Request):
        repo = request.app.state.repo
        try:
            conversation = await asyncio.to_thread(repo.conversation, cid)
        except LookupError:
            raise HTTPException(404, "会话不存在") from None
        messages, replies, rows = await asyncio.gather(
            asyncio.to_thread(repo.history, cid),
            asyncio.to_thread(repo.replies, cid),
            asyncio.to_thread(repo.lookup_cards, cid),
        )
        # 缩略图解码前就按原比例占位，仅暴露当前会话中已经发出的附件尺寸。
        visible_images = {str(mid) for msg in messages for mid in msg["media_ids"]}
        visible_images.update(
            str(image["id"]) for reply in replies for image in reply["images"] if "id" in image
        )
        dimensions = (
            await asyncio.to_thread(
                repo.query,
                "SELECT id,width,height FROM agent.media WHERE conversation_id=%s",
                (cid,),
            )
            if visible_images
            else []
        )
        tasks = task_cards(rows, messages, replies, paused=conversation["paused"])
        return {
            "conversation": {
                "title": conversation["title"],
                "paused": conversation["paused"],
                "has_error": bool(conversation["last_error"]),
            },
            "messages": [
                {key: msg[key] for key in ("seq", "content", "media_ids", "created_at")}
                for msg in messages
            ],
            "replies": [web_reply(reply) for reply in replies],
            "tasks": tasks,
            "image_sizes": {
                str(r["id"]): [r["width"], r["height"]]
                for r in dimensions
                if str(r["id"]) in visible_images
            },
            "running": str(cid) in request.app.state.service.active
            or any(task["state"] == "active" for task in tasks),
        }

    @app.post("/api/conversations/{cid}/messages")
    async def receive(cid: UUID, body: MessageInput, request: Request):
        repo = request.app.state.repo
        try:
            conversation = await asyncio.to_thread(repo.conversation, cid)
            row = await asyncio.to_thread(
                repo.receive, cid, str(body.external_id), body.content, media_ids=body.media_ids
            )
        except LookupError:
            raise HTTPException(404, "会话不存在") from None
        except ValueError:
            raise HTTPException(400, "图片引用无效或不属于当前会话") from None
        if row:
            request.app.state.telemetry.emit(
                "input.received",
                conversation_id=cid,
                input_seq=row["seq"],
                characters=len(body.content),
                image_count=len(body.media_ids),
            )
            request.app.state.service.wake(cid)
            if conversation["title_after"] is not None and request.app.state.titles:
                request.app.state.titles.changed.set()
        return {"accepted": True, "duplicate": row is None, "seq": row["seq"] if row else None}

    @app.post("/api/conversations/{cid}/images")
    async def upload_image(cid: UUID, request: Request):
        try:
            await asyncio.to_thread(request.app.state.repo.conversation, cid)
            data = bytearray()
            async for chunk in request.stream():
                data.extend(chunk)
                if len(data) > MAX_UPLOAD:
                    raise HTTPException(413, "图片不能超过10MB")
            image = await asyncio.to_thread(request.app.state.media.save, cid, bytes(data))
            request.app.state.telemetry.emit(
                "media.uploaded",
                conversation_id=cid,
                media_id=image["id"],
                size_bytes=image["size_bytes"],
            )
            return image
        except LookupError:
            raise HTTPException(404, "会话不存在") from None
        except MediaError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/conversations/{cid}/images/{mid}")
    async def image_content(cid: UUID, mid: UUID, request: Request):
        try:
            await asyncio.to_thread(request.app.state.repo.conversation, cid)
            row, path = await asyncio.to_thread(request.app.state.media.get, cid, mid)
            return FileResponse(
                path,
                media_type="image/jpeg",
                headers={
                    "Cache-Control": "private, max-age=3600",
                    "X-Content-Type-Options": "nosniff",
                    "ETag": '"' + row["sha256"] + '"',
                },
            )
        except (MediaError, LookupError):
            raise HTTPException(404, "图片不可用") from None

    @app.post("/api/conversations/{cid}/mode")
    async def mode(cid: UUID, body: ModeInput, request: Request):
        try:
            await asyncio.to_thread(request.app.state.repo.pause, cid, body.paused)
        except LookupError:
            raise HTTPException(404, "会话不存在") from None
        request.app.state.telemetry.emit(
            "conversation.mode_changed", conversation_id=cid, paused=body.paused
        )
        if not body.paused:
            request.app.state.service.wake(cid)
            if request.app.state.titles:
                request.app.state.titles.changed.set()
        return {"paused": body.paused}

    return app


def main():
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    uvicorn.run(
        create_app(),
        host=args.host,
        port=args.port,
        loop="bookfinder_shop.agent.web:database_loop",
        access_log=False,
    )


def database_loop():
    # Uvicorn 新版在 Windows 默认选 Proactor；psycopg 异步连接要求 Selector。
    return asyncio.SelectorEventLoop()


if __name__ == "__main__":
    main()
