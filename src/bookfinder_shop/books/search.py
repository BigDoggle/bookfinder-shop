"""独立来源并行检索；一个来源失败不丢弃其余结果。"""

import asyncio
import logging
import traceback
from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

from .matching import match_book
from .models import (
    BookfinderError,
    Candidate,
    ErrorCode,
    SearchHit,
    SearchQuery,
    SearchResult,
    SourceSearchResult,
    ToolError,
)

logger = logging.getLogger(__name__)


class SearchAdapter(Protocol):
    name: str

    async def search(self, query: SearchQuery) -> Sequence[Candidate]: ...


class SearchService:
    def __init__(
        self,
        adapters: Sequence[SearchAdapter],
        *,
        timeout_seconds: float = 60,
        max_attempts: int | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        if not adapters or len({a.name for a in adapters}) != len(adapters):
            raise ValueError("来源不能为空，且来源名称不能重复")
        if timeout_seconds <= 0 or (max_attempts is not None and not 1 <= max_attempts <= 5):
            raise ValueError("超时必须大于 0，尝试次数为 1～5")
        self.adapters = tuple(adapters)
        self.timeout_seconds = timeout_seconds
        self.max_attempts = max_attempts
        self.sleep = sleep

    async def _one(self, adapter: SearchAdapter, query: SearchQuery) -> SourceSearchResult:
        attempt = 0
        # Z-Library 的短时断连较多，仅对这个来源提高默认上限；显式配置仍然优先。
        limit = self.max_attempts or (5 if adapter.name == "zlibrary" else 2)
        current_query = query
        error = ToolError(code=ErrorCode.TIMEOUT, message="书库查询超时", retryable=True)
        try:
            # 总预算包含重试等待，不能每重试一轮就重新获得完整预算。
            async with asyncio.timeout(self.timeout_seconds):
                for attempt in range(1, limit + 1):
                    logger.info("来源检索开始 source=%s attempt=%s", adapter.name, attempt)
                    try:
                        candidates = tuple(await adapter.search(current_query))
                        if (
                            not candidates
                            and current_query.isbns
                            and current_query.title
                            and attempt < limit
                        ):
                            # ISBN 目录可能不全；用明确提供的书名回退，仍计入同一调用预算。
                            current_query = current_query.model_copy(update={"isbns": ()})
                            continue
                        logger.info(
                            "来源检索返回 source=%s count=%s", adapter.name, len(candidates)
                        )
                        return SourceSearchResult(
                            source=adapter.name,
                            status="OK" if candidates else "EMPTY",
                            candidates=candidates,
                            attempts=attempt,
                        )
                    except BookfinderError as exc:
                        error = exc.error
                        logger.warning(
                            "来源检索失败 source=%s attempt=%s code=%s retryable=%s",
                            adapter.name,
                            attempt,
                            error.code,
                            error.retryable,
                        )
                    if not error.retryable or attempt == limit:
                        break
                    await self.sleep(max(2 ** (attempt - 1), error.retry_after_seconds or 0))
        except TimeoutError:
            error = ToolError(
                code=ErrorCode.TIMEOUT, message="书库查询超出总时间预算", retryable=True
            )
        except Exception as exc:
            # 外部异常可能含 URL、Cookie 或响应原文，不送入 Agent 上下文。
            frames = [(x.name, x.lineno) for x in traceback.extract_tb(exc.__traceback__)[-8:]]
            logger.error(
                "来源内部异常 source=%s type=%s frames=%s", adapter.name, type(exc).__name__, frames
            )
            error = ToolError(code=ErrorCode.INTERNAL, message="书库适配器执行失败")
            return SourceSearchResult(
                source=adapter.name, status="FAILED", error=error, attempts=attempt
            )
        logger.error(
            "来源检索结束 source=%s code=%s attempts=%s retryable=%s",
            adapter.name,
            error.code,
            attempt,
            error.retryable,
        )
        return SourceSearchResult(
            source=adapter.name, status="FAILED", error=error, attempts=attempt
        )

    async def search_sources(self, query: SearchQuery) -> tuple[SourceSearchResult, ...]:
        """保留每个书源返回的记录和状态，供 Worker 自行核对。"""
        return tuple(await asyncio.gather(*(self._one(a, query) for a in self.adapters)))

    async def search_books(self, query: SearchQuery) -> SearchResult:
        sources = await self.search_sources(query)
        candidates: dict[str, Candidate] = {}
        for source in sources:
            for candidate in source.candidates:
                candidates.setdefault(candidate.source.resource_key, candidate)
        hits = [
            SearchHit(candidate=c, match=match_book(c.metadata, query)) for c in candidates.values()
        ]
        order = {"MATCH": 0, "UNKNOWN": 1, "MISMATCH": 2}
        hits.sort(key=lambda hit: order[hit.match.status])
        return SearchResult(candidates=tuple(hits[: query.limit]), sources=sources)
