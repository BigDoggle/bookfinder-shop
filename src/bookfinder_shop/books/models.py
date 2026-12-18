"""工具输入与输出；这里不保存用户、会话和确认记录。"""

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,160}$")]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class BookMetadata(Model):
    title: Text | None = None
    authors: tuple[Text, ...] = ()
    institution: Text | None = None
    edition: Text | None = None
    language: Text | None = None
    volumes: tuple[Text, ...] = ()
    isbns: tuple[Text, ...] = ()
    format: Literal["pdf", "epub"] | None = None
    venue: Text | None = None
    year: Text | None = None


class SearchQuery(BookMetadata):
    limit: int = Field(default=25, ge=1, le=100)

    @model_validator(mode="after")
    def require_query(self):
        if not (self.title or self.authors or self.isbns):
            raise ValueError("至少提供书名、作者或 ISBN")
        return self

    @property
    def search_text(self) -> str:
        return self.isbns[0] if self.isbns else self.title or " ".join(self.authors)


class SourceHints(Model):
    size_bytes: int | None = Field(default=None, gt=0)
    md5: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")] | None = None
    format: Literal["pdf", "epub"] | None = None
    # 记录定位用的公开标识，不是账号认证信息或临时下载地址。
    record_hash: Identifier | None = None
    edition_id: Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]*$")] | None = None


class SourceRef(Model):
    provider: Identifier
    adapter: Identifier
    record_id: Identifier
    mode: Identifier = "ordinary"
    hints: SourceHints = Field(default_factory=SourceHints)

    @property
    def resource_key(self) -> str:
        # 与连接方式无关；同一来源同一对象经不同适配器找到也应共用下载。
        return f"{self.provider}:{self.record_id}:{self.hints.format or 'unknown'}"


class Candidate(Model):
    metadata: BookMetadata
    source: SourceRef
    public_links: tuple[Text, ...] = ()


class ErrorCode(StrEnum):
    NETWORK = "NETWORK"
    TIMEOUT = "TIMEOUT"
    RATE_LIMIT = "RATE_LIMIT"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    VERIFICATION_REQUIRED = "VERIFICATION_REQUIRED"
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    INVALID_RESPONSE = "INVALID_RESPONSE"
    INTERNAL = "INTERNAL"
    BUSY = "BUSY"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    UNSUPPORTED_SOURCE = "UNSUPPORTED_SOURCE"


class ToolError(Model):
    code: ErrorCode
    message: str
    retryable: bool = False
    retry_after_seconds: int | None = Field(default=None, ge=0)


class BookfinderError(Exception):
    def __init__(self, error: ToolError):
        self.error = error
        super().__init__(error.message)


class MatchStatus(StrEnum):
    MATCH = "MATCH"
    MISMATCH = "MISMATCH"
    UNKNOWN = "UNKNOWN"


class BookMatch(Model):
    status: MatchStatus
    differences: tuple[str, ...] = ()
    unknown_fields: tuple[str, ...] = ()


class SearchHit(Model):
    candidate: Candidate
    match: BookMatch


class SourceSearchResult(Model):
    source: str
    status: Literal["OK", "EMPTY", "FAILED"]
    candidates: tuple[Candidate, ...] = ()
    error: ToolError | None = None
    attempts: int = 1


class SearchResult(Model):
    candidates: tuple[SearchHit, ...]
    sources: tuple[SourceSearchResult, ...]
