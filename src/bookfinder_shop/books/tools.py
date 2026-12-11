"""网页 Worker 的书源检索入口。"""

from .models import (
    BookfinderError,
    ErrorCode,
    SearchQuery,
    SourceSearchResult,
    ToolError,
)
from .search import SearchService


class BookTools:
    def __init__(self, search: SearchService | None):
        self.search = search

    async def search_books(self, query: SearchQuery) -> tuple[SourceSearchResult, ...]:
        if self.search is None:
            raise BookfinderError(
                ToolError(code=ErrorCode.UNSUPPORTED_SOURCE, message="未配置外部搜索来源")
            )
        return await self.search.search_sources(query)
