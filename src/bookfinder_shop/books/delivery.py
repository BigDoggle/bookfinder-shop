"""已验收文件的网盘发布；只供店主调用，不代表付款或客户交付。"""

import hashlib
import logging
import re
import tempfile
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import portalocker

from .bdpan import BdpanClient, DeliveryError

logger = logging.getLogger(__name__)


def book_filename(asset):
    """对外使用直观书名；内部内容指纹仍用于校验和复用，不作为新文件的名称。"""
    metadata = asset["book_metadata"]

    def clean(value, limit):
        value = str(value or "")
        value = "".join(" " if unicodedata.category(c).startswith("C") else c for c in value)
        value = re.sub(r'[\\/:*?"<>|\[\]]', "-", value)
        value = " ".join(value.split()).strip(" .-")
        return value.encode("utf-8")[:limit].decode("utf-8", errors="ignore").rstrip(" .-")

    title = clean(metadata.get("title"), 120)
    if not title:
        raise DeliveryError("BOOK_TITLE_REQUIRED", "缺少有效书名，请先补齐已验收文件的书目信息")
    if title.lower().endswith((".pdf", ".epub")):
        title = title.rsplit(".", 1)[0].rstrip(" .-")
    parts = [clean(metadata.get("edition"), 24)]
    parts.extend(clean(volume, 16) for volume in metadata.get("volumes", ())[:3])
    details = "，".join(dict.fromkeys(part for part in parts if part and part not in title))
    suffix = f"（{details}）" if details else ""
    return title + suffix + "." + asset["format"]


class DeliveryService:
    def __init__(self, books, repository, client: BdpanClient):
        self.books, self.repository, self.client = books, repository, client

    def create_share(self, file_id: UUID, *, period: int = 7, force: bool = False) -> dict:
        if type(period) is not int or period not in {1, 7, 30}:
            raise DeliveryError("INVALID_INPUT", "分享有效期只能为 1、7 或 30 天")
        logger.info("delivery.started file_id=%s period=%s", file_id, period)
        try:
            # 单节点所有 CLI 调用共用账号锁，避免重复上传及刷新 CLI 授权状态的竞争。
            with self.books.storage.lock("accounts", "bdpan", timeout=1):
                return self._create_share(file_id, period, force=force)
        except portalocker.exceptions.LockException:
            raise DeliveryError(
                "BUSY", "网盘正在处理其他文件，请稍后重试", retryable=True
            ) from None
        except DeliveryError as exc:
            logger.warning("delivery.failed file_id=%s code=%s", file_id, exc.code)
            raise

    def _create_share(self, file_id, period, *, force=False):
        asset = self.books.repository.get_asset(file_id)
        if not asset or asset["review_status"] != "ACCEPTED":
            raise DeliveryError("FILE_NOT_ACCEPTED", "文件不存在或尚未通过验收")
        if asset["storage_status"] != "AVAILABLE":
            raise DeliveryError("FILE_UNAVAILABLE", "本地文件当前不可用")
        if not self.books.storage.available(asset):
            raise DeliveryError("FILE_UNAVAILABLE", "本地文件缺失、损坏或正在被处理")
        self.client.ensure_login()
        previous = self.repository.get(file_id)
        if previous and previous["share_state"] in {"CREATING", "UNKNOWN"}:
            raise DeliveryError("SHARE_UNCERTAIN", "上次分享结果未确认，请先在网盘检查，勿重复创建")
        scope = getattr(self.client, "publication_scope", "bdpan")
        if previous and previous["remote_identity"].get("backend", "bdpan") != scope:
            previous = None
        # 已发布文件沿用登记位置，修改书目不会令原链接失效；新资产才按书名命名。
        remote = (
            previous["remote_identity"].get("path", asset["sha256"] + "." + asset["format"])
            if previous
            else book_filename(asset)
        )
        metadata = self.client.stat(remote)
        identity = self._identity(metadata) if metadata else None
        uploaded = False
        if (
            identity is None
            or not previous
            or any(previous["remote_identity"].get(key) != value for key, value in identity.items())
        ):
            staging = self.books.storage.root / "delivery-staging"
            staging.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=staging) as directory:
                if metadata is None:
                    # 只导出已验收资产；导出时持读取锁并检查 SHA-256，不接收任意本机路径。
                    local = self.books.storage.export(asset, Path(directory) / remote)
                    self.client.upload(local, remote)
                    uploaded = True
                    metadata = self.client.stat(remote)
                else:
                    # 崩溃可能发生在上传成功、落库之前；核对远端内容后补登记，绝不覆盖。
                    local = Path(directory) / "remote-check"
                    self.client.download(remote, local)
                    if (
                        local.stat().st_size != asset["size_bytes"]
                        or self._hash(local) != asset["sha256"]
                    ):
                        raise DeliveryError("REMOTE_CONFLICT", "目标位置已有不同内容，未覆盖")
                identity = self._identity(metadata)
                if identity["size"] != asset["size_bytes"]:
                    raise DeliveryError("REMOTE_CONFLICT", "网盘文件大小与资产不一致")
                self.repository.save_upload(file_id, {**identity, "path": remote, "backend": scope})
                previous = self.repository.get(file_id)
            logger.info("delivery.upload_verified file_id=%s uploaded=%s", file_id, uploaded)

        now = datetime.now(UTC)
        if (
            previous["share_state"] == "READY"
            and previous["share_period"] == period
            and previous["share_expires_at"] > now + timedelta(minutes=5)
            and not force
        ):
            logger.info("delivery.reused file_id=%s", file_id)
            return self._result(file_id, previous, reused=True)

        # 必须先持久化再调用有副作用的接口；宕机后 CREATING 同样视为结果未知。
        self.repository.begin_share(file_id, period)
        started = datetime.now(UTC)
        try:
            share = self.client.share(remote, period)
            self.repository.complete_share(file_id, share, started + timedelta(days=period))
        except Exception:
            # 失败响应、超时、响应损坏或数据库提交失败均不自动重建分享。
            self.repository.uncertain(file_id)
            raise
        logger.info("delivery.share_created file_id=%s period=%s", file_id, period)
        return self._result(file_id, self.repository.get(file_id), reused=False)

    def reset_share(self, file_id: UUID):
        """仅管理员确认已检查远端后清除缓存；不取消或删除任何远端分享。"""
        try:
            with self.books.storage.lock("accounts", "bdpan", timeout=1):
                if not self.repository.reset_share(file_id):
                    raise DeliveryError("INVALID_STATE", "不存在可清除的分享记录")
                logger.info("delivery.uncertain_reset file_id=%s", file_id)
        except portalocker.exceptions.LockException:
            raise DeliveryError("BUSY", "网盘任务执行中，请稍后再处理", retryable=True) from None

    @staticmethod
    def _hash(path):
        with path.open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest()

    @staticmethod
    def _identity(metadata):
        if not isinstance(metadata, dict) or metadata.get("isdir"):
            raise DeliveryError("INVALID_RESPONSE", "未取得网盘文件信息")
        try:
            return {
                "fsid": str(metadata["fsid"]),
                "size": int(metadata["size"]),
                "mtime": str(metadata["server_mtime"]),
            }
        except (KeyError, ValueError, TypeError):
            raise DeliveryError("INVALID_RESPONSE", "网盘文件信息缺少必要字段") from None

    @staticmethod
    def _result(file_id, row, *, reused):
        return {
            "file_id": str(file_id),
            "file_name": row["remote_identity"].get("path"),
            "share_url": row["share"]["link"],
            "extraction_code": row["share"].get("pwd", ""),
            "period_days": row["share_period"],
            "expires_at": row["share_expires_at"].isoformat(),
            "reused": reused,
            "customer_delivered": False,
        }
