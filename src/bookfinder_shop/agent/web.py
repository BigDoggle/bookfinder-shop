"""同源聊天调试台；默认只监听本机，远程访问必须显式配置访问令牌。"""

import asyncio
import hmac
import os
import sys
from contextlib import asynccontextmanager
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, ConnectionPool
from pydantic import BaseModel, Field, model_validator

from ..books.adapters.zlibrary import ZLibraryDownloadSource
from ..books.bdpan import BdpanClient, DeliveryError
from ..books.delivery import DeliveryService
from ..books.delivery_repository import DeliveryRepository
from ..books.repository import BookRepository
from ..books.storage import FileStore
from ..books.tools import BookTools
from ..books.worker import DownloadWorker
from ..cli import credentials, search_service
from ..runtime import WorkerRuntime
from .auth import COOKIE_NAME, set_session, valid_session
from .finder import build_finder
from .harness import build_harness
from .media import MAX_UPLOAD, MediaError, MediaStore
from .repository import AgentRepository
from .service import AgentService
from .settings import Settings
from .status import selection_status
from .telemetry import Telemetry, error_details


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


class ShareInput(BaseModel):
    period: int = Field(default=7, strict=True)


def create_app(settings=None, *, graph_factory=build_harness, books_override=None):
    @asynccontextmanager
    async def lifespan(app):
        config = settings or Settings.from_env()
        telemetry = Telemetry(config.log_root)
        try:
            # 驱动与 HTTP SDK 不应自行输出请求正文或连接信息；诊断由结构化日志负责。
            import logging

            for name in ("httpx", "httpcore", "openai", "psycopg.pool"):
                logging.getLogger(name).setLevel(logging.CRITICAL)
            with ConnectionPool(config.database_url, min_size=1, max_size=12, timeout=10) as pool:
                await asyncio.to_thread(pool.wait, 10)
                repo = AgentRepository(pool)
                await asyncio.to_thread(repo.initialize)
                book_repo = BookRepository(pool)
                # 用户显式运行控制台即初始化缺少的业务表，不修改已有字段。
                await asyncio.to_thread(book_repo.initialize)
                args = SimpleNamespace(
                    zlibrary_login_file=Path(os.environ["ZLIBRARY_LOGIN_FILE"])
                    if os.getenv("ZLIBRARY_LOGIN_FILE")
                    else None,
                    mcp_executable=None,
                    work_directory=config.storage_root / "mcp-search",
                )
                try:
                    search = search_service(args)
                except ValueError:
                    # 仅未配置任何来源时使用文件库；损坏的账号配置必须显式报错。
                    configured = bool(
                        args.zlibrary_login_file
                        or os.getenv("ZLIBRARY_ORIGIN")
                        or os.getenv("LIBGEN_MCP_EXECUTABLE")
                    )
                    if configured:
                        raise
                    search = None
                books = books_override or BookTools(
                    search, book_repo, FileStore(config.storage_root)
                )
                bdpan = BdpanClient.from_env()
                app.state.delivery = (
                    DeliveryService(books, DeliveryRepository(pool), bdpan) if bdpan else None
                )
                async with AsyncConnectionPool(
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
                ) as checkpoints:
                    await checkpoints.wait(10)
                    saver = AsyncPostgresSaver(checkpoints)
                    await saver.setup()
                    graph = graph_factory(config, repo, books, telemetry, saver)
                    finder = build_finder(config, repo, books, telemetry, saver)
                    service = AgentService(
                        graph,
                        repo,
                        books,
                        telemetry,
                        config,
                        app.state.delivery,
                        finder_graph=finder,
                    )
                    app.state.settings, app.state.repo = config, repo
                    app.state.telemetry, app.state.service = telemetry, service
                    app.state.books = books
                    app.state.media = MediaStore(config.storage_root, repo)
                    telemetry.emit(
                        "server.started", model=config.model, search_configured=search is not None
                    )
                    account = credentials(args) if config.run_worker else None
                    if config.run_worker and account is None:
                        raise ValueError("内置 worker 需要配置下载来源账号")
                    await service.start()
                    runtime = None
                    worker_task = None
                    if config.run_worker:
                        worker = DownloadWorker(
                            book_repo,
                            books.storage,
                            {"zlibrary_eapi": ZLibraryDownloadSource(account)},
                        )

                        class LoggedExecutor:
                            def run_once(self):
                                try:
                                    job = worker.run_once()
                                    if job:
                                        telemetry.emit("download.attempt_finished", job_id=str(job))
                                    return job
                                except Exception as exc:
                                    telemetry.emit(
                                        "download.failed", level="ERROR", **error_details(exc)
                                    )
                                    return None

                        release = os.getenv("BOOKFINDER_RELEASE_FILE")
                        runtime = WorkerRuntime(
                            Path(
                                os.getenv(
                                    "BOOKFINDER_RUNTIME_DIR", config.storage_root.parent / "runtime"
                                )
                            ),
                            Path(release) if release else None,
                        )
                        # 同一进程保留已有 worker 心跳和安全停机协议，发布器可核对 PID、版本。
                        worker_task = asyncio.create_task(
                            asyncio.to_thread(runtime.run, LoggedExecutor()),
                            name="console-download-worker",
                        )
                        telemetry.emit("download.worker_started")
                    try:
                        yield
                    finally:
                        if runtime:
                            runtime.stop_requested.set()
                        await service.close()
                        if worker_task:
                            await worker_task
                        telemetry.emit("server.stopped")
        except Exception as exc:
            telemetry.emit("server.failed", level="ERROR", **error_details(exc))
            raise RuntimeError("控制台启动或运行失败，请检查 events.jsonl") from None
        finally:
            telemetry.close()

    app = FastAPI(
        title="Bookfinder Agent Console",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.middleware("http")
    async def protect(request: Request, call_next):
        # 禁止浏览器跨站写入；无密钥模式同时限制 Host，避免 DNS rebinding。
        host = request.url.hostname
        config = getattr(request.app.state, "settings", None)
        token = config.console_token if config else ""
        local_host = host in {"127.0.0.1", "localhost", "::1", "testserver"}
        local_client = request.client and request.client.host in {"127.0.0.1", "::1", "testclient"}
        if not token and not (local_host and local_client):
            return JSONResponse({"error": "需要配置控制台访问令牌"}, status_code=403)
        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.headers.get('host')}":
            return JSONResponse({"error": "仅允许同源访问"}, status_code=403)
        cookie_authenticated = False
        if request.url.path.startswith("/api/") and token:
            supplied = request.headers.get("authorization", "").removeprefix("Bearer ")
            cookie_authenticated = valid_session(request.cookies.get(COOKIE_NAME), token)
            if not (hmac.compare_digest(supplied.encode(), token.encode()) or cookie_authenticated):
                response = JSONResponse({"error": "请填写控制台访问令牌"}, status_code=401)
                response.delete_cookie(COOKIE_NAME, path="/")
                response.headers["Cache-Control"] = "no-store"
                return response
        response = await call_next(request)
        if (
            cookie_authenticated
            and request.url.path == "/api/status"
            and response.status_code == 200
        ):
            # 每次重新打开页面会读取 status，在认证成功后续期 30 天；后台轮询不续期。
            set_session(response, token, secure=request.url.scheme == "https")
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
        return JSONResponse({"error": "执行失败，请查看调试日志"}, status_code=500)

    static = Path(str(files(__package__).joinpath("static")))
    app.mount("/static", StaticFiles(directory=static), name="static")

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
    async def status(request: Request):
        config = request.app.state.settings
        return {
            "model": config.model,
            "key_configured": bool(config.api_key),
            "active_runs": len(request.app.state.service.active),
            "storage": "PostgreSQL",
            "mode": "真实模型 / 独立聊天入口",
            "bdpan_enabled": request.app.state.delivery is not None,
            "simulated_payment_enabled": config.simulated_payment,
        }

    @app.post("/api/auth/session")
    async def login(request: Request):
        response = JSONResponse({"connected": True})
        secret = request.app.state.settings.console_token
        if secret:
            set_session(response, secret, secure=request.url.scheme == "https")
        return response

    @app.delete("/api/auth/session")
    async def logout():
        response = JSONResponse({"connected": False})
        response.delete_cookie(COOKIE_NAME, path="/")
        return response

    @app.get("/api/conversations")
    async def conversations(request: Request, deleted: bool = False):
        return await asyncio.to_thread(request.app.state.repo.conversations, deleted)

    @app.post("/api/conversations")
    async def create(request: Request):
        return await asyncio.to_thread(request.app.state.repo.create)

    @app.patch("/api/conversations/{cid}")
    async def rename_conversation(cid: UUID, body: RenameInput, request: Request):
        try:
            row = await asyncio.to_thread(request.app.state.repo.rename, cid, body.title)
        except LookupError:
            raise HTTPException(404, "会话不存在") from None
        except ValueError:
            raise HTTPException(400, "标题需为1～80个字符") from None
        request.app.state.telemetry.emit("conversation.renamed", conversation_id=cid)
        return row

    @app.delete("/api/conversations/{cid}")
    async def delete_conversation(cid: UUID, request: Request):
        try:
            await asyncio.to_thread(request.app.state.repo.archive, cid)
        except LookupError:
            raise HTTPException(404, "会话不存在") from None
        task = request.app.state.service.active.get(str(cid))
        if task:
            task.cancel()
        request.app.state.telemetry.emit("conversation.deleted", conversation_id=cid)
        return {"deleted": True, "recoverable": True}

    @app.post("/api/conversations/{cid}/restore")
    async def restore_conversation(cid: UUID, request: Request):
        try:
            row = await asyncio.to_thread(request.app.state.repo.restore, cid)
        except LookupError:
            raise HTTPException(404, "已删除会话不存在") from None
        request.app.state.telemetry.emit("conversation.restored", conversation_id=cid)
        return row

    @app.post("/api/conversations/{cid}/checkouts/{checkout_id}/simulate-payment")
    async def simulate_payment(cid: UUID, checkout_id: UUID, request: Request):
        try:
            await asyncio.to_thread(
                request.app.state.service.shopping.simulate_payment, cid, checkout_id
            )
        except LookupError:
            raise HTTPException(404, "会话或结算不存在") from None
        except ValueError:
            raise HTTPException(
                409, "仅支持已开启的模拟付款；需当前版本已确认、已验收、分享就绪且会话未暂停"
            ) from None
        request.app.state.service.wake(cid)
        return {"payment_kind": "simulated", "real_payment_verified": False}

    @app.post("/api/files/{file_id}/share")
    async def create_share(file_id: UUID, body: ShareInput, request: Request):
        # 仅工作台管理员入口，不加入 Agent 工具、不写聊天历史，不能视为已核验付款。
        delivery = request.app.state.delivery
        if delivery is None:
            return JSONResponse({"error": "尚未启用官方网盘工具"}, status_code=503)
        try:
            return await asyncio.to_thread(delivery.create_share, file_id, period=body.period)
        except DeliveryError as exc:
            code = 409 if exc.code in {"BUSY", "SHARE_UNCERTAIN", "REMOTE_CONFLICT"} else 400
            return JSONResponse({"error": exc.public()}, status_code=code)

    @app.get("/api/conversations/{cid}")
    async def detail(cid: UUID, request: Request, after: int = 0):
        repo = request.app.state.repo
        try:
            conversation = await asyncio.to_thread(repo.conversation, cid)
        except LookupError:
            raise HTTPException(404, "会话不存在") from None
        return {
            "conversation": conversation,
            "messages": await asyncio.to_thread(repo.history, cid),
            "replies": await asyncio.to_thread(repo.replies, cid),
            "items": await asyncio.to_thread(repo.items, cid),
            "debug": request.app.state.telemetry.recent(cid, after),
            "running": str(cid) in request.app.state.service.active,
            "checkouts": await asyncio.to_thread(request.app.state.service.shopping.views, cid),
        }

    @app.post("/api/conversations/{cid}/messages")
    async def receive(cid: UUID, body: MessageInput, request: Request):
        repo = request.app.state.repo
        try:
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
        return {"accepted": True, "duplicate": row is None}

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
        await asyncio.to_thread(request.app.state.repo.pause, cid, body.paused)
        request.app.state.telemetry.emit(
            "conversation.mode_changed", conversation_id=cid, paused=body.paused
        )
        if not body.paused:
            request.app.state.service.wake(cid)
        return {"paused": body.paused}

    @app.get("/api/conversations/{cid}/items/{iid}/status")
    async def item_status(cid: UUID, iid: UUID, request: Request):
        try:
            item = await asyncio.to_thread(request.app.state.repo.item, cid, iid)
        except LookupError:
            raise HTTPException(404, "事项不存在") from None
        return {
            "item_id": iid,
            "revision": item["revision"],
            "downloads": [
                await asyncio.to_thread(selection_status, request.app.state.books, s)
                for s in item["selections"]
            ],
        }

    return app


def main():
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "localhost", "::1"} and not os.getenv(
        "BOOKFINDER_CONSOLE_TOKEN"
    ):
        parser.error("远程监听需要 BOOKFINDER_CONSOLE_TOKEN，并应通过 HTTPS 反向代理访问")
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
