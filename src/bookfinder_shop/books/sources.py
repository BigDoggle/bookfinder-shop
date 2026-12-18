"""命令行和网页 Worker 共用的书源配置。"""

import os
import shutil
from pathlib import Path

from ..credentials import load_zlibrary_credentials
from .adapters.libgen_mcp import LibgenMCPAdapter, StdioMCPCaller
from .adapters.zlibrary import DEFAULT_LOGIN_COOLDOWN_SECONDS, ZLibraryAdapter, ZLibraryCredentials
from .search import SearchService


def credentials(login_file):
    if login_file:
        return load_zlibrary_credentials(login_file)
    if all(
        os.environ.get(key) for key in ("ZLIBRARY_ORIGIN", "ZLIBRARY_EMAIL", "ZLIBRARY_PASSWORD")
    ):
        return ZLibraryCredentials(
            origin=os.environ["ZLIBRARY_ORIGIN"],
            email=os.environ["ZLIBRARY_EMAIL"],
            password=os.environ["ZLIBRARY_PASSWORD"],
        )
    return None


def search_service(*, login_file=None, executable=None, work_directory):
    adapters = []
    account = credentials(login_file)
    if account:
        cooldown = int(
            os.getenv("ZLIBRARY_LOGIN_COOLDOWN_SECONDS", str(DEFAULT_LOGIN_COOLDOWN_SECONDS))
        )
        adapters.append(ZLibraryAdapter(account, login_cooldown_seconds=cooldown))
    # 本地、命令行和 systemd 都从同一个入口发现已安装的 MCP，显式配置优先。
    executable = executable or os.getenv("LIBGEN_MCP_EXECUTABLE") or shutil.which("libgen-mcp")
    if executable:
        adapters.append(LibgenMCPAdapter(StdioMCPCaller(Path(executable), work_directory)))
    return SearchService(adapters)
