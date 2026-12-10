"""本地开发入口；凭据只从环境或本机加密配置读取。"""

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from uuid import UUID

from psycopg_pool import ConnectionPool

from .books.adapters.libgen_mcp import LibgenMCPAdapter, StdioMCPCaller
from .books.adapters.zlibrary import ZLibraryAdapter, ZLibraryCredentials, ZLibraryDownloadSource
from .books.bdpan import BdpanClient, DeliveryError
from .books.delivery import DeliveryService
from .books.delivery_repository import DeliveryRepository
from .books.models import BookfinderError, BookMetadata, Candidate, SearchQuery
from .books.repository import BookRepository
from .books.review import ReviewService
from .books.search import SearchService
from .books.storage import FileStore
from .books.tools import BookTools
from .books.worker import DownloadWorker
from .credentials import load_zlibrary_credentials
from .runtime import WorkerRuntime


def credentials(args):
    if args.zlibrary_login_file:
        return load_zlibrary_credentials(args.zlibrary_login_file)
    if all(
        os.environ.get(key) for key in ("ZLIBRARY_ORIGIN", "ZLIBRARY_EMAIL", "ZLIBRARY_PASSWORD")
    ):
        return ZLibraryCredentials(
            origin=os.environ["ZLIBRARY_ORIGIN"],
            email=os.environ["ZLIBRARY_EMAIL"],
            password=os.environ["ZLIBRARY_PASSWORD"],
        )
    return None


def search_service(args, *, web_libraries=False):
    adapters = []
    account = credentials(args)
    if account:
        adapters.append(ZLibraryAdapter(account))
    executable = args.mcp_executable or (
        Path(os.environ["LIBGEN_MCP_EXECUTABLE"])
        if os.environ.get("LIBGEN_MCP_EXECUTABLE")
        else None
    )
    if executable:
        adapters.append(
            LibgenMCPAdapter(
                StdioMCPCaller(executable, args.work_directory), annas_only=web_libraries
            )
        )
    return SearchService(adapters)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def main() -> int:
    parser = argparse.ArgumentParser(description="找书模块开发入口")
    commands = parser.add_subparsers(dest="command", required=True)
    source_options = argparse.ArgumentParser(add_help=False)
    source_options.add_argument("--zlibrary-login-file", type=Path)
    source_options.add_argument("--mcp-executable", type=Path)
    source_options.add_argument("--work-directory", type=Path, default=Path("var/tmp/mcp-search"))
    storage_options = argparse.ArgumentParser(add_help=False)
    storage_options.add_argument("--storage-root", type=Path, default=Path("var/bookfinder"))
    search = commands.add_parser("search", parents=[source_options], help="只检索候选")
    search.add_argument("title", nargs="?")
    for field in ("isbn", "author", "edition"):
        search.add_argument("--" + field)
    search.add_argument("--format", choices=("pdf", "epub"))
    search.add_argument("--limit", type=int, default=25)
    commands.add_parser("init-db", help="在专用数据库建立初始表")
    prepare = commands.add_parser(
        "prepare", parents=[storage_options], help="读取候选和明确要求，准备文件"
    )
    prepare.add_argument("request", type=Path)
    status = commands.add_parser("status", parents=[storage_options], help="按本次要求查看下载结果")
    status.add_argument("job_id", type=UUID)
    status.add_argument("expected_book", type=Path)
    inspect = commands.add_parser("inspect-job", help="本机管理员检查任务和待验收文件编号")
    inspect.add_argument("job_id", type=UUID)
    worker = commands.add_parser(
        "worker", parents=[source_options, storage_options], help="执行下载任务"
    )
    worker.add_argument("--once", action="store_true")
    worker.add_argument("--runtime-dir", type=Path)
    worker.add_argument("--release-file", type=Path)
    review = commands.add_parser("review", parents=[storage_options], help="提交内容验收结论")
    review.add_argument("file_id", type=UUID)
    review.add_argument("review_json", type=Path)
    export = commands.add_parser("export", parents=[storage_options], help="导出已验收文件")
    export.add_argument("file_id", type=UUID)
    export.add_argument("output", type=Path)
    share = commands.add_parser(
        "share", parents=[storage_options], help="店主创建网盘分享，不发送客户"
    )
    share.add_argument("file_id", type=UUID)
    share.add_argument("--period", type=int, choices=(1, 7, 30), default=7)
    reset = commands.add_parser(
        "share-reset", parents=[storage_options], help="人工检查远端后清除失效或未确认的分享缓存"
    )
    reset.add_argument("file_id", type=UUID)
    reset.add_argument("--checked-remote", action="store_true", required=True)
    args = parser.parse_args()
    try:
        if args.command == "search":
            query = SearchQuery(
                title=args.title,
                authors=(args.author,) if args.author else (),
                isbns=(args.isbn,) if args.isbn else (),
                edition=args.edition,
                format=args.format,
                limit=args.limit,
            )
            result = asyncio.run(search_service(args).search_books(query))
            print(result.model_dump_json(indent=2))
            return int(all(source.status == "FAILED" for source in result.sources))
        dsn = os.environ.get("BOOKFINDER_DATABASE_URL")
        if not dsn:
            raise ValueError("未设置专用数据库配置")
        with ConnectionPool(dsn, min_size=1, max_size=6, timeout=10, open=True) as pool:
            pool.wait(timeout=10)
            repository = BookRepository(pool)
            if args.command == "init-db":
                repository.initialize()
                output = {"status": "initialized"}
            elif args.command == "inspect-job":
                job = repository.get_job(args.job_id)
                asset = repository.get_asset(job["file_asset_id"]) if job["file_asset_id"] else None
                output = {
                    "job": {key: value for key, value in job.items() if key != "lease_token"},
                    "asset": asset,
                }
            else:
                store = FileStore(args.storage_root)
                if args.command in {"share", "share-reset"}:
                    from .agent.alerts import FeishuAlerter
                    from .agent.telemetry import Telemetry, error_details

                    try:
                        alerter = FeishuAlerter.from_env()
                    except ValueError:
                        alerter = None
                    logs = Telemetry(
                        Path(os.getenv("BOOKFINDER_LOG_ROOT", "var/logs/agent")), alerter
                    )
                    try:
                        client = BdpanClient.from_env()
                        if client is None:
                            raise DeliveryError("NOT_CONFIGURED", "尚未启用官方网盘工具")
                        delivery = DeliveryService(
                            BookTools(None, repository, store), DeliveryRepository(pool), client
                        )
                        if args.command == "share":
                            output = delivery.create_share(args.file_id, period=args.period)
                        else:
                            delivery.reset_share(args.file_id)
                            output = {"reset": True, "remote_shares_cancelled": False}
                    except Exception as exc:
                        logs.emit("delivery.command_failed", level="ERROR", **error_details(exc))
                        raise
                    finally:
                        logs.close()
                elif args.command == "worker":
                    account = credentials(args)
                    if account is None:
                        raise ValueError("未配置下载来源账号")
                    sources = {"zlibrary_eapi": ZLibraryDownloadSource(account)} if account else {}
                    executor = DownloadWorker(repository, store, sources)
                    runtime = WorkerRuntime(
                        args.runtime_dir or args.storage_root / "runtime", args.release_file
                    )
                    job_id = runtime.run(executor, once=args.once)
                    output = {"job_id": job_id}
                elif args.command in {"prepare", "status"}:
                    # 这两个入口不执行搜索，不需要来源账号。
                    tools = BookTools(None, repository, store)
                    if args.command == "prepare":
                        request = read_json(args.request)
                        result = tools.prepare_book(
                            Candidate.model_validate(request["candidate"]),
                            BookMetadata.model_validate(request["expected_book"]),
                            retry_of_job_id=UUID(request["retry_of_job_id"])
                            if request.get("retry_of_job_id")
                            else None,
                        )
                    else:
                        result = tools.get_download(
                            args.job_id, BookMetadata.model_validate(read_json(args.expected_book))
                        )
                    output = result.model_dump(mode="json")
                elif args.command == "review":
                    data = read_json(args.review_json)
                    if type(data.get("accepted")) is not bool:
                        raise ValueError("验收结论必须明确为 true 或 false")
                    output = ReviewService(repository, store).review_file(
                        args.file_id,
                        expected_updated_at=datetime.fromisoformat(data["expected_updated_at"]),
                        verified_metadata=BookMetadata.model_validate(data["verified_metadata"]),
                        accepted=data["accepted"],
                        summary=data["summary"],
                        evidence=tuple(data["evidence"]),
                    )
                else:
                    asset = repository.get_asset(args.file_id)
                    if not asset:
                        raise ValueError("文件记录不存在")
                    path = store.export(asset, args.output)
                    repository.touch_asset(asset["id"])
                    output = {"file_id": asset["id"], "path": str(path)}
            print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
        return 0
    except KeyboardInterrupt:
        return 130
    except BookfinderError as exc:
        print(exc.error.model_dump_json(), file=sys.stderr)
    except DeliveryError as exc:
        print(json.dumps({"error": exc.public()}, ensure_ascii=False), file=sys.stderr)
    except Exception as exc:
        # 库异常可能包含连接串、账号或临时下载地址，不回显异常原文。
        print(
            json.dumps(
                {
                    "error": "配置或执行失败，请检查配置和输入参数",
                    "error_type": type(exc).__name__,
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
