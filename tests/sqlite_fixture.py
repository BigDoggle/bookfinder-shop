"""为每个用例分配独立的临时目录，不读取本机或正式数据库配置。"""

import tempfile
from pathlib import Path

from bookfinder_shop.agent.settings import Settings


def sqlite_settings(case):
    root = Path(case.enterContext(tempfile.TemporaryDirectory()))
    return Settings(
        None,
        "fixture-key",
        storage_root=root,
        log_root=root / "logs",
        sqlite_path=root / "web.sqlite3",
    )
