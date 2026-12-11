"""现有 EAPI 检索的独立适配器；账号会话不进入候选、任务或日志。"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from math import ceil
from time import monotonic
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from ..links import public_https_url
from ..models import (
    BookfinderError,
    Candidate,
    ErrorCode,
    SearchQuery,
    SourceHints,
    SourceRef,
    ToolError,
)
from .metadata import catalog_metadata

DEFAULT_LOGIN_COOLDOWN_SECONDS = 300
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ZLibraryCredentials:
    origin: str
    email: str = field(repr=False)
    password: str = field(repr=False)

    def __post_init__(self):
        url = urlsplit(self.origin)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
        ):
            raise ValueError("Z-Library 入口必须是没有路径或凭据的 HTTPS 站点地址")
        if not self.email or not self.password:
            raise ValueError("书库账号配置不完整")
        object.__setattr__(self, "origin", self.origin.rstrip("/"))


class _SessionExpired(BookfinderError):
    """检索接口明确拒绝当前登录会话。"""


def _retry_after_seconds(response: httpx.Response) -> int | None:
    value = response.headers.get("retry-after", "").strip()
    if value.isascii() and value.isdecimal():
        return int(value)
    if value:
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            return max(0, ceil((when - datetime.now(UTC)).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            pass
    return None


def _too_many_logins(response: httpx.Response) -> bool:
    if response.status_code != 400:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    message = payload.get("error") if isinstance(payload, dict) else None
    return isinstance(message, str) and message.strip().lower().startswith("too many logins")


def read_api_response(response: httpx.Response) -> dict:
    if 300 <= response.status_code < 400:
        raise BookfinderError(
            ToolError(code=ErrorCode.AUTH_REQUIRED, message="书库接口要求跳转，需检查登录入口")
        )
    text = response.content[:100_000].lower()
    if (
        response.status_code >= 400
        or "html" in response.headers.get("Content-Type", "")
        or text.lstrip().startswith(b"<")
    ) and any(
        marker in text for marker in (b"captcha", b"checking your browser", b"diamwall", b"cf-chl-")
    ):
        raise BookfinderError(
            ToolError(code=ErrorCode.VERIFICATION_REQUIRED, message="书库要求浏览器验证")
        )
    if response.status_code == 429:
        raise BookfinderError(
            ToolError(
                code=ErrorCode.RATE_LIMIT,
                message="书库请求频率受限",
                retryable=True,
                retry_after_seconds=_retry_after_seconds(response),
            )
        )
    if response.status_code == 401:
        raise _SessionExpired(ToolError(code=ErrorCode.AUTH_REQUIRED, message="书库登录会话已失效"))
    if response.status_code == 403:
        raise BookfinderError(ToolError(code=ErrorCode.AUTH_REQUIRED, message="书库拒绝访问"))
    if response.status_code >= 500:
        raise BookfinderError(
            ToolError(
                code=ErrorCode.SOURCE_UNAVAILABLE, message="书库服务暂时不可用", retryable=True
            )
        )
    if response.status_code != 200:
        raise BookfinderError(
            ToolError(code=ErrorCode.INVALID_RESPONSE, message="书库接口返回异常状态")
        )
    try:
        result = response.json()
    except ValueError:
        result = None
    if not isinstance(result, dict):
        raise BookfinderError(
            ToolError(code=ErrorCode.INVALID_RESPONSE, message="书库未返回预期的 JSON 数据")
        )
    return result


class ZLibraryAdapter:
    name = "zlibrary"

    def __init__(
        self,
        credentials: ZLibraryCredentials,
        *,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
        login_cooldown_seconds: int = DEFAULT_LOGIN_COOLDOWN_SECONDS,
    ):
        if login_cooldown_seconds <= 0:
            raise ValueError("书库登录冷却时间必须大于 0 秒")
        self.credentials = credentials
        self.login_cooldown_seconds = login_cooldown_seconds
        self.client_factory = client_factory or (
            lambda: httpx.AsyncClient(
                timeout=httpx.Timeout(20, connect=10),
                follow_redirects=False,
                trust_env=False,
            )
        )
        self._lock = asyncio.Lock()
        self._session_cookies: httpx.Cookies | None = None
        self._login_retry_at = 0.0

    async def _login(self, client: httpx.AsyncClient):
        remaining = ceil(self._login_retry_at - monotonic())
        if remaining > 0:
            raise BookfinderError(
                ToolError(
                    code=ErrorCode.RATE_LIMIT,
                    message="书库登录次数受限",
                    retry_after_seconds=remaining,
                )
            )
        response = await client.post(
            self.credentials.origin + "/eapi/user/login",
            data={"email": self.credentials.email, "password": self.credentials.password},
        )
        try:
            login = read_api_response(response)
        except BookfinderError as exc:
            if exc.error.code != ErrorCode.RATE_LIMIT and not (
                exc.error.code == ErrorCode.INVALID_RESPONSE and _too_many_logins(response)
            ):
                raise
            delay = _retry_after_seconds(response)
            if delay is None:
                delay = self.login_cooldown_seconds
            self._login_retry_at = monotonic() + delay
            # 其他查询仍可使用备用书源。重试同一任务不会再击中登录端点。
            raise BookfinderError(
                ToolError(
                    code=ErrorCode.RATE_LIMIT,
                    message="书库登录次数受限",
                    retry_after_seconds=delay,
                )
            ) from None

        user = login.get("user")
        if login.get("success") != 1 or not isinstance(user, dict):
            raise BookfinderError(ToolError(code=ErrorCode.AUTH_REQUIRED, message="书库登录未成功"))
        if not user.get("id") or not user.get("remix_userkey"):
            raise BookfinderError(
                ToolError(code=ErrorCode.INVALID_RESPONSE, message="书库未提供预期的会话字段")
            )
        host = urlsplit(self.credentials.origin).hostname
        client.cookies.set("remix_userid", str(user["id"]), domain=host, path="/")
        client.cookies.set("remix_userkey", str(user["remix_userkey"]), domain=host, path="/")
        self._session_cookies = httpx.Cookies(client.cookies)
        logger.info("书库登录成功 source=%s", self.name)

    async def _search_payload(self, client: httpx.AsyncClient, query: SearchQuery) -> dict:
        terms = [query.search_text]
        if query.title and not query.isbns and len(query.volumes) == 1:
            part = query.volumes[0]
            if part.casefold() not in query.title.casefold():
                terms.insert(0, f"{query.title} {part}")
        data = {"limit": str(query.limit), "page": "1"}
        if query.format:
            data["extensions[]"] = query.format
        if query.isbns:
            data["e"] = "1"
        # 只有明确返回空列表才移除搜索词中的分册，匹配条件仍由上层核对。
        for term in terms:
            try:
                payload = read_api_response(
                    await client.post(
                        self.credentials.origin + "/eapi/book/search",
                        data={**data, "message": term},
                    )
                )
            except _SessionExpired:
                self._session_cookies = None
                raise
            self._session_cookies = httpx.Cookies(client.cookies)
            if payload.get("success") != 1 or payload.get("books") != []:
                break
        return payload

    async def _search_with_session(self, client: httpx.AsyncClient, query: SearchQuery) -> dict:
        if self._session_cookies is not None:
            client.cookies.update(self._session_cookies)
            try:
                return await self._search_payload(client, query)
            except _SessionExpired:
                # 只有现有会话被明确拒绝才重新登录并重放一次。
                client.cookies.clear()
        await self._login(client)
        return await self._search_payload(client, query)

    async def search(self, query: SearchQuery) -> tuple[Candidate, ...]:
        # 多个 Worker 共用同一份内存会话。沿用已有的锁协调登录和 Cookie 更新。
        async with self._lock, self.client_factory() as client:
            try:
                payload = await self._search_with_session(client, query)
            except httpx.TimeoutException:
                raise BookfinderError(
                    ToolError(code=ErrorCode.TIMEOUT, message="书库接口连接超时", retryable=True)
                ) from None
            except httpx.TransportError:
                raise BookfinderError(
                    ToolError(
                        code=ErrorCode.NETWORK, message="书库接口网络连接失败", retryable=True
                    )
                ) from None
        if payload.get("success") != 1 or not isinstance(payload.get("books"), list):
            raise BookfinderError(
                ToolError(code=ErrorCode.INVALID_RESPONSE, message="书库查询数据结构已变化")
            )
        try:
            host = urlsplit(self.credentials.origin).hostname
            candidates = []
            for row in payload["books"][: query.limit]:
                if not isinstance(row, dict) or not row.get("id") or not row.get("hash"):
                    raise ValueError("缺少书库文件标识")
                if row.get("deleted") or row.get("active") == 0:
                    continue
                metadata = catalog_metadata(row)
                size = row.get("filesize")
                record_id, record_hash = str(row["id"]), str(row["hash"])
                # 详情页标识与下载用 id/hash 不同，仅采用书源返回的同站 href。
                href = row.get("href")
                if isinstance(href, str) and href.startswith("/book/"):
                    href = self.credentials.origin + href
                page = public_https_url(href)
                links = ()
                if page and page.hostname == host and page.path.startswith("/book/"):
                    links = (page._replace(query="", fragment="").geturl(),)
                candidates.append(
                    Candidate(
                        metadata=metadata,
                        public_links=links,
                        source=SourceRef(
                            provider="zlibrary",
                            adapter="zlibrary_eapi",
                            record_id=record_id,
                            hints=SourceHints(
                                format=metadata.format,
                                record_hash=record_hash,
                                size_bytes=int(size)
                                if str(size).isdigit() and int(size) > 0
                                else None,
                            ),
                        ),
                    )
                )
            return tuple(candidates)
        except (ValueError, TypeError, ValidationError):
            raise BookfinderError(
                ToolError(code=ErrorCode.INVALID_RESPONSE, message="书库记录缺少可靠的文件定位信息")
            ) from None
