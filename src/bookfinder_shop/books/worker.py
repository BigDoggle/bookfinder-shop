"""单节点多进程下载执行器：租约、文件锁、有限重试与发布恢复。"""

import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

import portalocker

from .inspection import inspect_pdf
from .models import BookfinderError, ErrorCode, JobState, SourceRef, ToolError
from .repository import BookRepository
from .storage import FileStore
from .transfer import HTTPDownloader, ResolvedFile, fail, fsync_directory

logger = logging.getLogger(__name__)


class DownloadSource(Protocol):
    account_key: str

    def resolve(self, source: SourceRef) -> ResolvedFile: ...


class LeaseGuard:
    def __init__(self, repository, job, lease_seconds):
        self.repository, self.job, self.lease_seconds = repository, job, lease_seconds
        self.stopped, self.lost = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._heartbeat, daemon=True)

    def _heartbeat(self):
        while not self.stopped.wait(max(0.1, self.lease_seconds / 3)):
            try:
                if not self.repository.renew(
                    self.job["id"], self.job["lease_token"], lease_seconds=self.lease_seconds
                ):
                    self.lost.set()
                    return
            except Exception as exc:
                logger.warning(
                    "下载租约续期失败 job_id=%s type=%s", self.job["id"], type(exc).__name__
                )
                self.lost.set()
                return

    def check(self):
        if self.lost.is_set():
            fail(ErrorCode.LEASE_LOST, "执行凭证已失效，停止修改共享任务")

    def check_network(self):
        self.check()
        if datetime.now(UTC) >= self.job["deadline_at"]:
            fail(ErrorCode.BUDGET_EXHAUSTED, "下载任务已超过截止时间")

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stopped.set()
        self.thread.join(timeout=5)


class DownloadWorker:
    def __init__(
        self,
        repository: BookRepository,
        storage: FileStore,
        sources: Mapping[str, DownloadSource],
        *,
        downloader: HTTPDownloader | None = None,
        max_attempts: int = 3,
        lease_seconds: int = 60,
        before_commit: Callable[[], None] = lambda: None,
    ):
        if not 1 <= max_attempts <= 10 or not 1 <= lease_seconds <= 3600:
            raise ValueError("无效的执行器预算")
        self.repository, self.storage, self.sources = repository, storage, dict(sources)
        self.downloader = downloader or HTTPDownloader()
        self.max_attempts, self.lease_seconds = max_attempts, lease_seconds
        # 故障注入点位于原子移动之后、数据库登记之前，用于验证宕机恢复。
        self.before_commit = before_commit

    @contextmanager
    def _wait_lock(self, category, key, guard):
        while True:
            guard.check_network()
            lock = self.storage.lock(category, key)
            try:
                lock.acquire()
                break
            except portalocker.exceptions.LockException:
                time.sleep(0.1)
        try:
            yield
        finally:
            lock.release()

    def run_once(self) -> UUID | None:
        job = self.repository.claim(lease_seconds=self.lease_seconds)
        if not job:
            return None
        with LeaseGuard(self.repository, job, self.lease_seconds) as guard:
            try:
                with self.storage.lock("jobs", str(job["id"])):
                    guard.check()
                    self._execute(job, guard)
            except portalocker.exceptions.LockException:
                self.repository.defer_claim(job["id"], job["lease_token"])
            except BookfinderError as exc:
                if exc.error.code != ErrorCode.LEASE_LOST:
                    self._failure(job, exc.error)
            except OSError:
                self._failure(
                    job,
                    ToolError(code=ErrorCode.IO_ERROR, message="本机文件读写失败", retryable=True),
                )
            except Exception as exc:
                # 不输出异常正文；连接串、临时下载地址可能出现在库异常中。
                self._failure(
                    job,
                    ToolError(code=ErrorCode.INTERNAL, message="下载执行临时失败", retryable=True),
                    error_type=type(exc).__name__,
                )
        return job["id"]

    def _failure(self, job: dict, error: ToolError, error_type=None):
        current = self.repository.get_job(job["id"])
        retry = (
            error.retryable
            and current["attempt_count"] < self.max_attempts
            and datetime.now(UTC) < current["deadline_at"]
        )
        # 未预期异常和最终失败记错误，才会进入告警；预算内的自动重试仍只记警告。
        log = logger.warning if retry and error.code != ErrorCode.INTERNAL else logger.error
        log(
            "下载执行未完成 job_id=%s code=%s retry=%s attempt=%s error_type=%s",
            job["id"],
            error.code,
            retry,
            current["attempt_count"],
            error_type or error.code,
        )
        self.repository.finish_attempt(
            job["id"],
            job["lease_token"],
            state=JobState.WAITING_RETRY if retry else JobState.FAILED,
            error=error,
            retry_after_seconds=max(
                2 ** max(0, current["attempt_count"] - 1), error.retry_after_seconds or 0
            )
            if retry
            else None,
        )

    def _execute(self, job, guard):
        source = SourceRef.model_validate(job["source"])
        workspace = self.storage.workspace(job["id"], job["resource_key"])
        manifest = workspace.load()
        if manifest.hints:
            source = source.model_copy(update={"hints": manifest.hints})
        if manifest.publication:
            result = manifest.publication
            final = self.storage.asset_path(result["sha256"])
            if self.storage.verify(result, final) or self.storage.verify(result, workspace.partial):
                self._publish(job, workspace, manifest, guard)
                return
            manifest = workspace.reset()
        if manifest.confirmed_bytes and manifest.confirmed_bytes == manifest.total_bytes:
            # 字节已收齐但完成标记未保存时，先本地核验，不重新联网。
            manifest = workspace.save(manifest.model_copy(update={"received_complete": True}))
        if not manifest.received_complete:
            # 处理查缓存与另一个任务刚好完成之间的竞争。
            for asset in self.repository.resource_assets(job["resource_key"]):
                try:
                    with self.storage.open_asset(asset):
                        if self.repository.attach_asset(job["id"], job["lease_token"], asset["id"]):
                            return
                except OSError as exc:
                    logger.info(
                        "已有文件暂不可复用 job_id=%s type=%s errno=%s",
                        job["id"],
                        type(exc).__name__,
                        getattr(exc, "errno", None),
                    )
                    continue
            adapter = self.sources.get(source.adapter)
            if not adapter:
                fail(ErrorCode.UNSUPPORTED_SOURCE, "当前执行器未配置此来源的下载适配器")
            with self._wait_lock("accounts", adapter.account_key, guard):
                guard.check_network()
                if not self.repository.begin_attempt(
                    job["id"], job["lease_token"], max_attempts=self.max_attempts
                ):
                    fail(ErrorCode.BUDGET_EXHAUSTED, "下载次数或截止时间预算已用完")
                resolved = adapter.resolve(source)
                manifest = self.downloader.download(
                    resolved, workspace, manifest, check=guard.check_network
                )
                source = source.model_copy(update={"hints": resolved.hints})
        guard.check()
        if source.hints.format not in {None, "pdf"}:
            fail(ErrorCode.UNSUPPORTED_SOURCE, "当前执行器仅支持 PDF 文件检查")
        result = inspect_pdf(workspace.partial, source.hints, source)
        # 先持久化发布信息，再进行改名；进程崩溃后可直接补登记而不重新联网。
        manifest = workspace.save(manifest.model_copy(update={"publication": result}))
        self._publish(job, workspace, manifest, guard)

    def _publish(self, job, workspace, manifest, guard):
        result = manifest.publication
        destination = self.storage.asset_path(result["sha256"])
        # 完整文件锁只保护本地检查和发布，不占用网络下载时段。
        with self.storage.lock("assets", result["sha256"], timeout=5):
            guard.check()
            if destination.exists():
                if not self.storage.verify(result, destination):
                    fail(ErrorCode.INTEGRITY_ERROR, "正式文件与内容指纹不符，未覆盖原文件")
            elif not self.storage.verify(result, workspace.partial):
                fail(ErrorCode.INTEGRITY_ERROR, "待发布文件与检查结果不一致")
            destination.parent.mkdir(parents=True, exist_ok=True)

            def move():
                if not destination.exists():
                    os.replace(workspace.partial, destination)
                    fsync_directory(destination.parent)
                    fsync_directory(workspace.directory)
                self.before_commit()

            self.repository.publish_file(job["id"], job["lease_token"], result, move)
            # 同哈希已有有效副本时，清理本任务多余的完整片段。
            workspace.partial.unlink(missing_ok=True)
            fsync_directory(workspace.directory)
