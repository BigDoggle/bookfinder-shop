"""现有 EAPI 检索的独立适配器；账号会话不进入候选、任务或日志。"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from math import ceil
from time import monotonic
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from ...http_backoff import retry_after_seconds
from ..links import public_https_url, reference_id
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
DEFAULT_SEARCH_COOLDOWN_SECONDS = 60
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
                retry_after_seconds=retry_after_seconds(response),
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
        self._search_retry_at = 0.0
        self._search_delay = DEFAULT_SEARCH_COOLDOWN_SECONDS

    async def _login(self, client: httpx.AsyncClient):
        remaining = ceil(self._login_retry_at - monotonic())
        if remaining > 0:
            logger.info("书库登录冷却 source=%s skipped=true seconds=%s", self.name, remaining)
            raise BookfinderError(
                ToolError(
                    code=ErrorCode.RATE_LIMIT,
                    message="书库登录次数受限",
                    retry_after_seconds=remaining,
                )
            )
        logger.info("书库接口请求 source=%s action=login", self.name)
        async with client.stream(
            "POST",
            self.credentials.origin + "/eapi/user/login",
            data={"email": self.credentials.email, "password": self.credentials.password},
        ) as response:
            if response.status_code != 429:
                await response.aread()
            if response.status_code == 429 or _too_many_logins(response):
                delay = retry_after_seconds(response) or self.login_cooldown_seconds
                self._login_retry_at = monotonic() + delay
                # 不等待错误响应体，不让其他查询重复击中登录端点。
                raise BookfinderError(
                    ToolError(
                        code=ErrorCode.RATE_LIMIT,
                        message="书库登录次数受限",
                        retry_after_seconds=delay,
                    )
                )
            login = read_api_response(response)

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
                # 工具调用和真实请求不一定一一对应，分开记录且不写入检索词。
                logger.info("书库接口请求 source=%s action=search", self.name)
                async with client.stream(
                    "POST",
                    self.credentials.origin + "/eapi/book/search",
                    data={**data, "message": term},
                ) as response:
                    # 429 已足够判定限流，不因读取完整错误页超时而误重试。
                    if response.status_code == 429:
                        delay = retry_after_seconds(response) or self._search_delay
                        self._search_retry_at = monotonic() + delay
                        self._search_delay = min(300, self._search_delay * 2)
                        raise self._search_limited(delay)
                    await response.aread()
                    payload = read_api_response(response)
            except _SessionExpired:
                self._session_cookies = None
                raise
            self._search_delay = DEFAULT_SEARCH_COOLDOWN_SECONDS
            self._session_cookies = httpx.Cookies(client.cookies)
            if payload.get("success") != 1 or payload.get("books") != []:
                break
        return payload

    @staticmethod
    def _search_limited(seconds):
        return BookfinderError(
            ToolError(
                code=ErrorCode.RATE_LIMIT,
                message="书库检索暂时限流，其他来源仍可用",
                retry_after_seconds=seconds,
            )
        )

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
        async with self._lock:
            # 所有 Worker 共享同一账号。排队的请求也必须在拿到锁后检查冷却。
            remaining = ceil(self._search_retry_at - monotonic())
            if remaining > 0:
                logger.info("书库检索冷却 source=%s skipped=true seconds=%s", self.name, remaining)
                raise self._search_limited(remaining)
            try:
                async with self.client_factory() as client:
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
        host = urlsplit(self.credentials.origin).hostname
        candidates = []
        invalid = 0
        for row in payload["books"][: query.limit]:
            try:
                if not isinstance(row, dict):
                    raise ValueError("无效记录")
                if row.get("deleted") or row.get("active") == 0:
                    continue
                metadata = catalog_metadata(row)
                size = row.get("filesize")
                # 只交付书目页，无须依赖下载用的 hash。没有 ID 时按同站入口去重。
                href = row.get("href")
                if isinstance(href, str) and href.startswith("/book/"):
                    href = self.credentials.origin + href
                page = public_https_url(href)
                links = ()
                if page and page.hostname == host and page.path.startswith("/book/"):
                    links = (page._replace(query="", fragment="").geturl(),)
                record_id = str(row.get("id") or "")
                if not record_id and links:
                    record_id = reference_id(links[0])
                if not record_id:
                    raise ValueError("缺少书目定位信息")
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
                                size_bytes=int(size)
                                if str(size).isdigit() and int(size) > 0
                                else None,
                            ),
                        ),
                    )
                )
            except (ValueError, TypeError, ValidationError):
                # 上游偶发坏记录，只跳过坏行，不让同批其他版本一起丢失。
                invalid += 1
        if invalid:
            logger.warning("来源记录无效 source=%s skipped=%s", self.name, invalid)
        if invalid and not candidates:
            raise BookfinderError(
                ToolError(code=ErrorCode.INVALID_RESPONSE, message="书库记录缺少可靠的书目定位信息")
            )
        return tuple(candidates)
