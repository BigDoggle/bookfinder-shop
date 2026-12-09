"""供 Agent 直接调用的应用入口；expected_book 不进入共享任务表。"""

import asyncio
from uuid import UUID

from .matching import match_book
from .models import (
    BookfinderError,
    BookMetadata,
    Candidate,
    DownloadResult,
    ErrorCode,
    JobState,
    MatchStatus,
    PrepareResult,
    SearchHit,
    SearchQuery,
    SearchResult,
    SourceHints,
    SourceRef,
    SourceSearchResult,
    ToolError,
)
from .repository import BookRepository
from .search import SearchService
from .storage import FileStore


class BookTools:
    def __init__(
        self, search: SearchService | None, repository: BookRepository | None, storage: FileStore
    ):
        self.search = search
        self.repository = repository
        self.storage = storage

    async def search_books(self, query: SearchQuery, *, use_file_cache=True) -> SearchResult:
        # 磁盘哈希和同步数据库查询放在线程中，避免阻塞其他异步工具调用。
        cached = (
            await asyncio.to_thread(self._search_cached, query)
            if use_file_cache and self.repository is not None
            else ()
        )
        if cached:
            return SearchResult(
                candidates=tuple(
                    SearchHit(candidate=c, match=match_book(c.metadata, query)) for c in cached
                ),
                sources=(
                    SourceSearchResult(
                        source="file_cache", status="OK", candidates=cached, attempts=0
                    ),
                ),
            )
        if self.search is None:
            raise BookfinderError(
                ToolError(code=ErrorCode.UNSUPPORTED_SOURCE, message="未配置外部搜索来源")
            )
        return await self.search.search_books(query)

    def _search_cached(self, query: SearchQuery) -> tuple[Candidate, ...]:
        candidates = []
        for asset in self.repository.accepted_assets(query.format):
            metadata = BookMetadata.model_validate(asset["book_metadata"])
            if match_book(metadata, query).status == MatchStatus.MATCH and self.storage.available(
                asset
            ):
                candidates.append(
                    Candidate(
                        metadata=metadata,
                        source=SourceRef(
                            provider="local",
                            adapter="file_cache",
                            record_id=str(asset["id"]),
                            hints=SourceHints(
                                size_bytes=asset["size_bytes"], format=metadata.format
                            ),
                        ),
                    )
                )
                if len(candidates) >= query.limit:
                    break
        return tuple(candidates)

    def prepare_book(
        self,
        candidate: Candidate,
        expected_book: BookMetadata,
        *,
        retry_of_job_id: UUID | None = None,
    ) -> PrepareResult:
        for asset in self.repository.accepted_assets(expected_book.format):
            match = match_book(BookMetadata.model_validate(asset["book_metadata"]), expected_book)
            if match.status == MatchStatus.MATCH and self.storage.available(asset):
                self.repository.touch_asset(asset["id"])
                return PrepareResult(file_id=asset["id"], match=match)
        if match_book(candidate.metadata, expected_book).status == MatchStatus.MISMATCH:
            raise BookfinderError(
                ToolError(
                    code=ErrorCode.CANDIDATE_MISMATCH, message="候选与本次要求冲突，请重新确认候选"
                )
            )
        if candidate.source.adapter == "file_cache":
            raise BookfinderError(
                ToolError(
                    code=ErrorCode.SOURCE_UNAVAILABLE,
                    message="原有文件当前不可用，请重新查询其他来源",
                )
            )
        job = self.repository.create_or_join(candidate.source, retry_of_job_id=retry_of_job_id)
        return PrepareResult(job_id=job["id"], state=JobState(job["state"]))

    def get_download(self, job_id: UUID, expected_book: BookMetadata) -> DownloadResult:
        job = self.repository.get_job(job_id)
        received, total = self.storage.progress(job_id, job["resource_key"])
        asset = self.repository.get_asset(job["file_asset_id"]) if job["file_asset_id"] else None
        match = (
            match_book(BookMetadata.model_validate(asset["book_metadata"]), expected_book)
            if asset
            else None
        )
        available = bool(
            asset and asset["review_status"] == "ACCEPTED" and self.storage.available(asset)
        )
        file_id = (
            asset["id"]
            if (
                available
                and job["state"] == "SUCCEEDED"
                and match
                and match.status == MatchStatus.MATCH
            )
            else None
        )
        error = None
        if job["last_error"]:
            # 表中只保存安全错误；仍不回传来自人工 SQL 修改的任意文本。
            raw = job["last_error"]
            try:
                code = ErrorCode(raw.get("code"))
            except (ValueError, TypeError):
                code = ErrorCode.INTERNAL
            error = ToolError(code=code, message="下载任务未完成，需按错误类型处理")
        return DownloadResult(
            job_id=job["id"],
            state=JobState(job["state"]),
            attempt_count=job["attempt_count"],
            received_bytes=asset["size_bytes"] if asset else received,
            total_bytes=asset["size_bytes"] if asset else total,
            file_id=file_id,
            file_available=available,
            match=match,
            error=error,
        )
