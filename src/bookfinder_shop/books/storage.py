"""保护访客密钥和会话的跨进程文件锁。"""

import re
from pathlib import Path

import portalocker


class FileStore:
    def __init__(self, root: Path):
        self.root = root.resolve()

    def lock(self, category: str, key: str, *, shared=False, timeout=0):
        if category not in {"jobs", "accounts", "assets"} or not re.fullmatch(
            r"[A-Za-z0-9-]{1,160}", key
        ):
            raise ValueError("锁名称无效")
        path = self.root / "locks" / category / (key + ".lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        return portalocker.Lock(
            path,
            mode="a+b",
            timeout=timeout,
            flags=(portalocker.LOCK_SH if shared else portalocker.LOCK_EX) | portalocker.LOCK_NB,
        )
