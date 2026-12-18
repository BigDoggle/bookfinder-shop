"""通过官方 MCP Client 调用本机进程；目前只接入检索。"""

import asyncio
import os
import sys
from datetime import timedelta
from pathlib import Path
from typing import Protocol

from pydantic import ValidationError

from ..links import listed_anna_links, reference_id, reference_page
from ..models import (
    BookfinderError,
    Candidate,
    ErrorCode,
    SearchQuery,
    SourceHints,
    SourceRef,
    ToolError,
)
from .catalog_pages import verify_catalog_links
from .metadata import catalog_metadata


class MCPCaller(Protocol):
    async def call(self, name: str, arguments: dict) -> dict: ...


class StdioMCPCaller:
    def __init__(self, executable: Path, working_directory: Path, *, timeout_seconds: float = 50):
        self.executable = executable.resolve()
        self.working_directory = working_directory.resolve()
        self.timeout_seconds = timeout_seconds

    async def call(self, name: str, arguments: dict) -> dict:
        if sys.platform == "win32" and not isinstance(
            asyncio.get_running_loop(), asyncio.ProactorEventLoop
        ):
            # Web 的异步 PostgreSQL 使用 Selector，MCP 子进程在独立 Proactor 中执行。
            return await asyncio.to_thread(self._windows_call, name, arguments)
        return await self._call(name, arguments)

    def _windows_call(self, name, arguments):
        with asyncio.Runner(loop_factory=asyncio.ProactorEventLoop) as runner:
            return runner.run(self._call(name, arguments))

    async def _call(self, name: str, arguments: dict) -> dict:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        if not self.executable.is_file():
            raise BookfinderError(
                ToolError(code=ErrorCode.SOURCE_UNAVAILABLE, message="本机未配置 libgen-mcp 程序")
            )
        self.working_directory.mkdir(parents=True, exist_ok=True)
        # 不继承应用账号或观测系统密钥；只传运行进程需要的系统环境。
        environment = {
            key: value
            for key, value in os.environ.items()
            if key.upper()
            in {
                "PATH",
                "SYSTEMROOT",
                "WINDIR",
                "TEMP",
                "TMP",
                "HOME",
                "USERPROFILE",
                "APPDATA",
                "LOCALAPPDATA",
                "COMSPEC",
                "PATHEXT",
            }
        }
        environment.update(
            {
                "LIBGEN_MCP_RETRY_ATTEMPTS": "1",
                "LIBGEN_MCP_TIMEOUT": "5s",
                "LIBGEN_MCP_ACTION_TIMEOUT": f"{int(self.timeout_seconds)}s",
                "LIBGEN_MCP_LOG_LEVEL": "error",
            }
        )
        parameters = StdioServerParameters(
            command=str(self.executable),
            args=["--transport", "stdio", "--download-dir", str(self.working_directory)],
            cwd=str(self.working_directory),
            env=environment,
        )
        # 外部进程 stderr 可能包含链接和响应，禁止直接打印到客服日志。
        with open(os.devnull, "w") as errors:
            async with asyncio.timeout(self.timeout_seconds):
                async with stdio_client(parameters, errlog=errors) as (read, write):
                    async with ClientSession(
                        read, write, read_timeout_seconds=timedelta(seconds=self.timeout_seconds)
                    ) as session:
                        await session.initialize()
                        result = await session.call_tool(name, arguments)
        if result.isError:
            raise BookfinderError(
                ToolError(code=ErrorCode.SOURCE_UNAVAILABLE, message="MCP 查询失败")
            )
        if not isinstance(result.structuredContent, dict):
            raise BookfinderError(
                ToolError(code=ErrorCode.INVALID_RESPONSE, message="MCP 未返回结构化结果")
            )
        return result.structuredContent


def _references(rows, limit):
    """补充目录和论文线索。保留来源与出版信息，由 Worker 分辨书、书评和同名作品。"""
    if not isinstance(rows, list):
        return ()
    records = {}
    # 主目录可能不可达，或占满一页。单独给补充来源留出位置，书目优先。
    for provider in ("openlibrary", "openalex", "crossref"):
        for row in rows:
            if not isinstance(row, dict) or row.get("origin") != provider:
                continue
            try:
                metadata = catalog_metadata(row)
                identifier = (
                    next(iter(metadata.isbns), None)
                    if provider == "openlibrary"
                    else row.get("doi")
                )
                url = reference_page(provider, identifier)
                if not url or not metadata.title or url in records:
                    continue
                records[url] = Candidate(
                    metadata=metadata,
                    public_links=(url,),
                    source=SourceRef(
                        provider=provider,
                        adapter="libgen_mcp",
                        mode="bibliographic",
                        record_id=reference_id(url),
                    ),
                )
                if len(records) >= limit:
                    return tuple(records.values())
            except (ValueError, TypeError):
                continue
    return tuple(records.values())


class LibgenMCPAdapter:
    name = "libgen_mcp"

    def __init__(self, caller: MCPCaller, *, transport=None):
        self.caller = caller
        self.transport = transport

    async def search(self, query: SearchQuery) -> tuple[Candidate, ...]:
        payload = await self.caller.call(
            "search",
            {
                "query": query.search_text,
                "results_per_page": 25 if query.limit <= 25 else 50 if query.limit <= 50 else 100,
                "extra_sources": "always",
                "search_in": ["isbn" if query.isbns else "title" if query.title else "author"],
            },
        )
        references = _references(payload.get("open_access"), min(query.limit, 16))
        rows = payload.get("results")
        if not isinstance(rows, list):
            if references:
                return references
            raise BookfinderError(
                ToolError(code=ErrorCode.INVALID_RESPONSE, message="MCP 查询结果缺少文件列表")
            )
        if not rows and payload.get("reachable") is False and not references:
            raise BookfinderError(
                ToolError(
                    code=ErrorCode.SOURCE_UNAVAILABLE, message="MCP 未能连接书库", retryable=True
                )
            )
        eligible = [
            row
            for row in rows
            if isinstance(row, dict) and row.get("origin") in ("annas", "libgen")
        ]
        candidates = []
        for row in eligible:
            try:
                if not isinstance(row, dict) or not row.get("md5"):
                    raise ValueError("缺少文件指纹")
                metadata = catalog_metadata(row)
                md5 = str(row["md5"]).lower()
                links = listed_anna_links(row, md5)
                candidates.append(
                    Candidate(
                        metadata=metadata,
                        public_links=links,
                        source=SourceRef(
                            provider=row["origin"],
                            adapter="libgen_mcp",
                            mode="checked_catalog",
                            record_id=md5,
                            hints=SourceHints(md5=md5, format=metadata.format),
                        ),
                    )
                )
            except (ValueError, TypeError, ValidationError):
                # 单条记录缺少有效指纹或元数据，不能使同批其他来源全部失效。
                continue
        if eligible and not candidates and not references:
            raise BookfinderError(
                ToolError(code=ErrorCode.INVALID_RESPONSE, message="MCP 文件记录结构与预期不一致")
            )
        candidates = candidates[: query.limit]
        checked = await verify_catalog_links(
            [(url, c.source.record_id) for c in candidates for url in c.public_links],
            transport=self.transport,
        )
        verified = tuple(
            c.model_copy(
                update={
                    "public_links": tuple(
                        dict.fromkeys(
                            checked[key]
                            for url in c.public_links
                            if (key := (url, c.source.record_id)) in checked
                        )
                    )
                }
            )
            for c in candidates
        )
        return verified + references
