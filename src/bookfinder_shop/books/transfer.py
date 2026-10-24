"""一次 HTTP 传输与持久检查点；重试调度由 worker 统一负责。"""

import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from uuid import UUID

import requests
from pydantic import Field, model_validator

from .models import (
    BookfinderError,
    BookMetadata,
    ErrorCode,
    Model,
    SourceHints,
    SourceRef,
    ToolError,
)

logger = logging.getLogger(__name__)


def fail(code: ErrorCode, message: str, *, retryable: bool = False):
    raise BookfinderError(ToolError(code=code, message=message, retryable=retryable))


def fsync_directory(path: Path) -> None:
    # Windows 不支持以相同方式 fsync 目录；文件本身仍先 flush + fsync。
    if os.name != "nt":
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as output:
        json.dump(value, output, ensure_ascii=False, indent=2)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)
    fsync_directory(path.parent)


class DownloadManifest(Model):
    schema_version: int = 1
    job_id: UUID
    resource_key: str
    confirmed_bytes: int = Field(default=0, ge=0)
    prefix_sha256: str = hashlib.sha256(b"").hexdigest()
    total_bytes: int | None = Field(default=None, gt=0)
    etag: str | None = None
    encoding: str = "identity"
    received_complete: bool = False
    publication: dict | None = None
    hints: SourceHints | None = None

    @model_validator(mode="after")
    def check_publication(self):
        if self.publication:
            value = self.publication
            if (
                not self.received_complete
                or value.get("sha256") != self.prefix_sha256
                or value.get("size_bytes") != self.confirmed_bytes
                or not re.fullmatch(r"[a-f0-9]{64}", str(value.get("sha256", "")))
                or value.get("format") != "pdf"
                or value.get("review_status") != "PENDING"
            ):
                raise ValueError("发布检查点无效")
            UUID(str(value.get("id", "")))
            required = {"book_metadata", "review", "source_provenance"}
            if not required <= value.keys():
                raise ValueError("发布信息不完整")
            BookMetadata.model_validate(value["book_metadata"])
            SourceRef.model_validate(value["source_provenance"])
        return self


class DownloadWorkspace:
    def __init__(self, directory: Path, job_id: UUID, resource_key: str):
        self.directory = directory
        self.partial = directory / "content.partial"
        self.manifest_path = directory / "manifest.json"
        self.job_id, self.resource_key = UUID(str(job_id)), resource_key

    def save(self, manifest: DownloadManifest) -> DownloadManifest:
        atomic_json(self.manifest_path, manifest.model_dump(mode="json"))
        return manifest

    def reset(self) -> DownloadManifest:
        self.directory.mkdir(parents=True, exist_ok=True)
        with self.partial.open("wb") as output:
            output.flush()
            os.fsync(output.fileno())
        return self.save(DownloadManifest(job_id=self.job_id, resource_key=self.resource_key))

    def load(self) -> DownloadManifest:
        if not self.manifest_path.is_file():
            return self.reset()
        try:
            manifest = DownloadManifest.model_validate_json(self.manifest_path.read_text("utf-8"))
            if (
                manifest.schema_version != 1
                or manifest.job_id != self.job_id
                or manifest.resource_key != self.resource_key
            ):
                raise ValueError("清单身份不符")
            # 发布后的片段可能已移入正式目录，由发布恢复流程核对正式文件。
            if not self.partial.exists() and manifest.publication:
                return manifest
            with self.partial.open("r+b") as content:
                if content.seek(0, os.SEEK_END) < manifest.confirmed_bytes:
                    raise ValueError("片段短于检查点")
                content.truncate(manifest.confirmed_bytes)
                content.flush()
                os.fsync(content.fileno())
                content.seek(0)
                if hashlib.file_digest(content, "sha256").hexdigest() != manifest.prefix_sha256:
                    raise ValueError("片段校验失败")
            if manifest.received_complete and manifest.confirmed_bytes == 0:
                raise ValueError("空文件不能完成")
            return manifest
        except (OSError, ValueError):
            return self.reset()


@dataclass(frozen=True)
class ResolvedFile:
    url: str = field(repr=False)
    hints: SourceHints = field(default_factory=SourceHints)


class HTTPDownloader:
    def __init__(
        self,
        *,
        session_factory: Callable = requests.Session,
        checkpoint_bytes: int = 4 * 1024 * 1024,
        max_bytes: int = 512 * 1024 * 1024,
        read_timeout: float = 30,
        allow_local_http: bool = False,
    ):
        if checkpoint_bytes <= 0 or max_bytes <= 0 or read_timeout <= 0:
            raise ValueError("传输配置必须大于 0")
        self.session_factory = session_factory
        self.checkpoint_bytes, self.max_bytes = checkpoint_bytes, max_bytes
        self.read_timeout, self.allow_local_http = read_timeout, allow_local_http

    def _valid_url(self, value: str) -> None:
        url = urlsplit(value)
        local_test = (
            self.allow_local_http
            and url.scheme == "http"
            and url.hostname in {"127.0.0.1", "localhost"}
        )
        if (
            (url.scheme != "https" and not local_test)
            or not url.hostname
            or url.username
            or url.password
        ):
            fail(ErrorCode.INVALID_RESPONSE, "文件地址不是允许的 HTTPS 地址")

    def download(
        self,
        resolved: ResolvedFile,
        workspace: DownloadWorkspace,
        manifest: DownloadManifest,
        *,
        check: Callable[[], None] = lambda: None,
    ) -> DownloadManifest:
        offset = manifest.confirmed_bytes
        # 首版只接受强 ETag；没有强校验标识时从头取得，绝不盲目拼接。
        if offset and not (manifest.etag and re.fullmatch(r'"[^"\r\n]*"', manifest.etag)):
            manifest = workspace.reset()
            offset = 0
        headers = {"Accept-Encoding": "identity", "User-Agent": "BookfinderShop/0.1"}
        if offset:
            headers.update(Range=f"bytes={offset}-", **{"If-Range": manifest.etag})
        check()
        try:
            with self.session_factory() as client:
                client.trust_env = False
                url = resolved.url
                for _ in range(6):
                    self._valid_url(url)
                    response = client.get(
                        url,
                        headers=headers,
                        stream=True,
                        allow_redirects=False,
                        timeout=(10, self.read_timeout),
                    )
                    if response.status_code not in {301, 302, 303, 307, 308}:
                        break
                    location = response.headers.get("Location")
                    response.close()
                    if not location:
                        fail(ErrorCode.INVALID_RESPONSE, "文件跳转缺少目标地址")
                    url = urljoin(url, location)
                    check()
                else:
                    fail(ErrorCode.INVALID_RESPONSE, "文件跳转次数过多")
                with response:
                    return self._receive(response, resolved, workspace, manifest, offset, check)
        except requests.Timeout:
            fail(ErrorCode.TIMEOUT, "文件传输超时，保留有效检查点", retryable=True)
        except requests.RequestException:
            fail(ErrorCode.NETWORK, "文件连接中断，保留有效检查点", retryable=True)

    def _receive(self, response, resolved, workspace, manifest, offset, check):
        status = response.status_code
        if status >= 400:
            head = next(response.iter_content(chunk_size=4096), b"").lower()
            if any(
                marker in head
                for marker in (b"checking your browser", b"captcha", b"cf-chl-", b"diamwall")
            ):
                fail(ErrorCode.VERIFICATION_REQUIRED, "文件服务器要求浏览器验证，停止自动重试")
        if status in {401, 403}:
            fail(ErrorCode.AUTH_REQUIRED, "文件服务器拒绝访问，需重新确认来源")
        if status == 429:
            retry = response.headers.get("Retry-After", "")
            raise BookfinderError(
                ToolError(
                    code=ErrorCode.RATE_LIMIT,
                    message="文件服务器限流",
                    retryable=True,
                    retry_after_seconds=int(retry) if retry.isdigit() else None,
                )
            )
        if status == 416:
            workspace.reset()
            fail(ErrorCode.RANGE_MISMATCH, "文件服务器拒绝续传，下一次从头取得", retryable=True)
        if status >= 500 or status in {404, 410}:
            fail(ErrorCode.SOURCE_UNAVAILABLE, "文件地址暂时不可用，需重新取址", retryable=True)
        logger.info(
            "文件响应 job_id=%s http_status=%s requested_from=%s", workspace.job_id, status, offset
        )
        encoding = response.headers.get("Content-Encoding", "identity").lower()
        if encoding not in {"identity", ""}:
            fail(ErrorCode.INVALID_RESPONSE, "文件传输使用了不支持的内容编码")
        length = response.headers.get("Content-Length", "")
        length = int(length) if length.isdigit() else None
        etag = response.headers.get("ETag")
        if etag and (len(etag) > 500 or "\r" in etag or "\n" in etag):
            fail(ErrorCode.INVALID_RESPONSE, "文件版本标识无效")
        if status == 206:
            match = re.fullmatch(
                r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", "")
            )
            if (
                not offset
                or not match
                or int(match[1]) != offset
                or int(match[2]) != int(match[3]) - 1
                or int(match[3]) != manifest.total_bytes
                or etag != manifest.etag
                or (length is not None and length != int(match[3]) - offset)
            ):
                workspace.reset()
                fail(
                    ErrorCode.RANGE_MISMATCH,
                    "续传范围或文件版本不一致，已放弃旧片段",
                    retryable=True,
                )
            total = int(match[3])
        elif status == 200:
            # Range 被忽略时只能从头写；禁止把整个文件追加到旧片段。
            manifest = workspace.reset()
            offset, total = 0, length
        else:
            fail(ErrorCode.INVALID_RESPONSE, "文件服务器未返回完整文件或有效范围")
        if (total is not None and total > self.max_bytes) or (
            resolved.hints.size_bytes and resolved.hints.size_bytes > self.max_bytes
        ):
            fail(ErrorCode.INVALID_FILE, "文件超过配置的体积上限")
        if resolved.hints.size_bytes and total and resolved.hints.size_bytes != total:
            workspace.reset()
            fail(ErrorCode.INTEGRITY_ERROR, "文件长度与来源声明不符", retryable=True)
        manifest = manifest.model_copy(
            update={
                "total_bytes": total,
                "etag": etag,
                "encoding": "identity",
                "publication": None,
                "hints": resolved.hints,
            }
        )
        digest = hashlib.sha256()
        with workspace.partial.open("rb") as prefix:
            for block in iter(lambda: prefix.read(1024 * 1024), b""):
                digest.update(block)
        received, checkpoint, last_save = offset, offset, time.monotonic()
        workspace.save(manifest)
        # requests 的 urllib3 长度检查会吞掉最后一个短块；自己核对长度并保留实际落盘的数据。
        response.raw.enforce_content_length = False
        with workspace.partial.open("ab") as output:

            def save(complete=False):
                nonlocal manifest, checkpoint, last_save
                output.flush()
                os.fsync(output.fileno())
                manifest = workspace.save(
                    manifest.model_copy(
                        update={
                            "confirmed_bytes": received,
                            "prefix_sha256": digest.hexdigest(),
                            "received_complete": complete,
                        }
                    )
                )
                checkpoint, last_save = received, time.monotonic()

            try:
                for chunk in response.iter_content(chunk_size=256 * 1024):
                    check()
                    if not chunk:
                        continue
                    if (
                        not received
                        and resolved.hints.format == "pdf"
                        and not chunk[:1024].lstrip().startswith(b"%PDF-")
                    ):
                        fail(ErrorCode.INVALID_FILE, "下载响应不是 PDF，可能为登录或验证网页")
                    if received + len(chunk) > self.max_bytes or (
                        total and received + len(chunk) > total
                    ):
                        fail(ErrorCode.INTEGRITY_ERROR, "文件实际长度超出声明或配置上限")
                    output.write(chunk)
                    received += len(chunk)
                    digest.update(chunk)
                    if (
                        received - checkpoint >= self.checkpoint_bytes
                        or time.monotonic() - last_save >= 2
                    ):
                        save()
            finally:
                save()
            expected = resolved.hints.size_bytes or total
            if (
                not received
                or (total is not None and received != total)
                or (expected and received != expected)
            ):
                fail(ErrorCode.INTEGRITY_ERROR, "文件尚未收齐，保留检查点等待重试", retryable=True)
            check()
            save(complete=True)
        return manifest
