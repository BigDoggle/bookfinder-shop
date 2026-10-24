"""完整文件的只读入口；锁文件与内容文件分开，读取期间禁止清理。"""

import hashlib
import os
import re
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO
from uuid import UUID, uuid4

import portalocker


class FileStore:
    def __init__(self, root: Path):
        self.root = root.resolve()

    def asset_path(self, sha256: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{64}", sha256):
            raise ValueError("文件内容指纹格式错误")
        return self.root / "assets" / sha256[:2] / sha256

    def workspace(self, job_id: UUID, resource_key: str):
        from .transfer import DownloadWorkspace

        return DownloadWorkspace(self.root / "jobs" / str(UUID(str(job_id))), job_id, resource_key)

    def progress(self, job_id: UUID, resource_key: str) -> tuple[int, int | None]:
        from .transfer import DownloadManifest

        path = self.workspace(job_id, resource_key).manifest_path
        try:
            # 观察者只读原子清单，不能调用 load() 去截断正在写入的文件。
            value = DownloadManifest.model_validate_json(path.read_text("utf-8"))
            if value.job_id == UUID(str(job_id)) and value.resource_key == resource_key:
                return value.confirmed_bytes, value.total_bytes
        except (OSError, ValueError):
            pass
        return 0, None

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

    def verify(self, asset: dict, path: Path | None = None) -> bool:
        try:
            with (path or self.asset_path(asset["sha256"])).open("rb") as content:
                return content.seek(0, 2) == asset["size_bytes"] and self._hash_matches(
                    content, asset["sha256"]
                )
        except OSError:
            return False

    @staticmethod
    def _hash_matches(content: BinaryIO, sha256: str) -> bool:
        content.seek(0)
        return hashlib.file_digest(content, "sha256").hexdigest() == sha256

    @contextmanager
    def open_asset(self, asset: dict) -> Iterator[BinaryIO]:
        path = self.asset_path(asset["sha256"])
        with self.lock("assets", asset["sha256"], shared=True, timeout=1):
            with path.open("rb") as source:
                if path.stat().st_size != asset["size_bytes"]:
                    raise OSError("文件大小与登记结果不符")
                if hashlib.file_digest(source, "sha256").hexdigest() != asset["sha256"]:
                    raise OSError("文件内容已变化")
                source.seek(0)
                yield source

    def available(self, asset: dict) -> bool:
        if asset["storage_status"] != "AVAILABLE":
            return False
        try:
            with self.open_asset(asset):
                return True
        except (OSError, ValueError, portalocker.exceptions.LockException):
            return False

    def export(self, asset: dict, destination: Path) -> Path:
        """在读取锁内导出可阅读文件名；原子发布，已有不同文件绝不覆盖。"""
        if asset["review_status"] != "ACCEPTED" or asset["storage_status"] != "AVAILABLE":
            raise ValueError("只能导出已通过验收且可读取的文件")
        from .transfer import fsync_directory

        destination = destination.resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            if self.verify(asset, destination):
                return destination
            raise FileExistsError("导出位置已有不同文件")
        temporary = destination.with_name(destination.name + "." + uuid4().hex + ".partial")
        try:
            with self.open_asset(asset) as source, temporary.open("xb") as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
            # 本地 NTFS/ext4 的硬链接创建不覆盖已有目标，避免先检查再改名的竞争。
            os.link(temporary, destination)
            fsync_directory(destination.parent)
            return destination
        finally:
            temporary.unlink(missing_ok=True)
