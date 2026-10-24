"""独立来源并行检索；一个来源失败不丢弃其余结果。"""

import asyncio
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


class SearchAdapter(Protocol):
    name: str

    async def search(self, query: SearchQuery) -> Sequence[Candidate]: ...


class SearchService:
    def __init__(
        self,
        adapters: Sequence[SearchAdapter],
        *,
        timeout_seconds: float = 60,
        max_attempts: int = 2,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        if not adapters or len({a.name for a in adapters}) != len(adapters):
            raise ValueError("来源不能为空，且来源名称不能重复")
        if timeout_seconds <= 0 or not 1 <= max_attempts <= 3:
            raise ValueError("超时必须大于 0，尝试次数为 1～3")
        self.adapters = tuple(adapters)
        self.timeout_seconds = timeout_seconds
        self.max_attempts = max_attempts
        self.sleep = sleep

    async def _one(self, adapter: SearchAdapter, query: SearchQuery) -> SourceSearchResult:
        attempt = 0
        current_query = query
        error = ToolError(code=ErrorCode.TIMEOUT, message="书库查询超时", retryable=True)
        try:
            # 总预算包含重试等待，不能每重试一轮就重新获得完整预算。
            async with asyncio.timeout(self.timeout_seconds):
                for attempt in range(1, self.max_attempts + 1):
                    try:
                        candidates = tuple(await adapter.search(current_query))
                        if (
                            not candidates
                            and current_query.isbns
                            and current_query.title
                            and attempt < self.max_attempts
                        ):
                            # ISBN 目录可能不全；用明确提供的书名回退，仍计入同一调用预算。
                            current_query = current_query.model_copy(update={"isbns": ()})
                            continue
                        return SourceSearchResult(
                            source=adapter.name,
                            status="OK" if candidates else "EMPTY",
                            candidates=candidates,
                            attempts=attempt,
                        )
                    except BookfinderError as exc:
                        error = exc.error
                    if not error.retryable or attempt == self.max_attempts:
                        break
                    await self.sleep(max(2 ** (attempt - 1), error.retry_after_seconds or 0))
        except TimeoutError:
            error = ToolError(
                code=ErrorCode.TIMEOUT, message="书库查询超出总时间预算", retryable=True
            )
        except Exception:
            # 外部异常可能含 URL、Cookie 或响应原文，不送入 Agent 上下文。
            error = ToolError(code=ErrorCode.INTERNAL, message="书库适配器执行失败")
        return SourceSearchResult(
            source=adapter.name, status="FAILED", error=error, attempts=attempt
        )

    async def search_books(self, query: SearchQuery) -> SearchResult:
        sources = tuple(await asyncio.gather(*(self._one(a, query) for a in self.adapters)))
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
