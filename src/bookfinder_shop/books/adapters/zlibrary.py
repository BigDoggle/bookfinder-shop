"""现有 EAPI 检索的独立适配器；账号会话不进入候选、任务或日志。"""

import asyncio
import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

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
from ..transfer import ResolvedFile, fail
from .metadata import catalog_metadata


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
        retry = response.headers.get("retry-after", "")
        raise BookfinderError(
            ToolError(
                code=ErrorCode.RATE_LIMIT,
                message="书库请求频率受限",
                retryable=True,
                retry_after_seconds=int(retry) if retry.isdigit() else None,
            )
        )
    if response.status_code in {401, 403}:
        raise BookfinderError(
            ToolError(code=ErrorCode.AUTH_REQUIRED, message="书库登录失效或权限不足")
        )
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
    ):
        self.credentials = credentials
        self.client_factory = client_factory or (
            lambda: httpx.AsyncClient(
                timeout=httpx.Timeout(20, connect=10),
                follow_redirects=False,
                trust_env=False,
            )
        )
        self._lock = asyncio.Lock()

    async def search(self, query: SearchQuery) -> tuple[Candidate, ...]:
        # 每次检索使用自己的会话，避免并发调用相互覆盖 Cookie。
        async with self._lock, self.client_factory() as client:
            try:
                login = read_api_response(
                    await client.post(
                        self.credentials.origin + "/eapi/user/login",
                        data={
                            "email": self.credentials.email,
                            "password": self.credentials.password,
                        },
                    )
                )
                user = login.get("user")
                if login.get("success") != 1 or not isinstance(user, dict):
                    raise BookfinderError(
                        ToolError(code=ErrorCode.AUTH_REQUIRED, message="书库登录未成功")
                    )
                if not user.get("id") or not user.get("remix_userkey"):
                    raise BookfinderError(
                        ToolError(
                            code=ErrorCode.INVALID_RESPONSE, message="书库未提供预期的会话字段"
                        )
                    )
                host = urlsplit(self.credentials.origin).hostname
                for name, value in (
                    ("remix_userid", user["id"]),
                    ("remix_userkey", user["remix_userkey"]),
                ):
                    client.cookies.set(name, str(value), domain=host, path="/")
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
                # 精确分册先参与排序。只有明确返回空列表才查裸书名，复用同一登录会话。
                for term in terms:
                    payload = read_api_response(
                        await client.post(
                            self.credentials.origin + "/eapi/book/search",
                            data={**data, "message": term},
                        )
                    )
                    if payload.get("success") != 1 or payload.get("books") != []:
                        break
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


class ZLibraryDownloadSource:
    """账号锁由 worker 跨进程持有，覆盖额度核对、取址和整次文件传输。"""

    def __init__(self, credentials: ZLibraryCredentials, *, client_factory=None):
        self.credentials = credentials
        self.account_key = hashlib.sha256(
            ("zlibrary\0" + credentials.email.casefold()).encode()
        ).hexdigest()
        self.client_factory = client_factory or (
            lambda: httpx.Client(
                timeout=httpx.Timeout(20, connect=10), follow_redirects=False, trust_env=False
            )
        )

    def resolve(self, source: SourceRef) -> ResolvedFile:
        if (
            source.provider != "zlibrary"
            or not source.record_id.isdigit()
            or not source.hints.record_hash
        ):
            fail(ErrorCode.INVALID_RESPONSE, "来源缺少有效的书库文件编号")
        origin = self.credentials.origin
        try:
            with self.client_factory() as client:
                login = read_api_response(
                    client.post(
                        origin + "/eapi/user/login",
                        data={
                            "email": self.credentials.email,
                            "password": self.credentials.password,
                        },
                    )
                )
                user = login.get("user", {})
                if (
                    login.get("success") != 1
                    or not isinstance(user, dict)
                    or not user.get("id")
                    or not user.get("remix_userkey")
                ):
                    fail(ErrorCode.AUTH_REQUIRED, "书库接口登录未成功")
                for name, value in (
                    ("remix_userid", user["id"]),
                    ("remix_userkey", user["remix_userkey"]),
                ):
                    client.cookies.set(name, str(value), domain=urlsplit(origin).hostname, path="/")
                profile = read_api_response(client.get(origin + "/eapi/user/profile"))
                account = profile.get("user", {})
                if profile.get("success") != 1 or str(account.get("id")) != str(user["id"]):
                    fail(ErrorCode.AUTH_REQUIRED, "书库未能确认当前账号会话")
                limit = account.get("downloads_limit", account.get("dailyDownloadLimit"))
                used = account.get("downloads_today", account.get("dailyDownloadsCount"))
                if type(limit) is int and type(used) is int and used >= limit:
                    fail(ErrorCode.DOWNLOAD_QUOTA, "书库账号当前没有下载额度")
                base = origin + f"/eapi/book/{source.record_id}/{source.hints.record_hash}"
                detail = read_api_response(client.get(base))
                book = detail.get("book", {})
                if detail.get("success") != 1 or str(book.get("id")) != source.record_id:
                    fail(ErrorCode.INVALID_RESPONSE, "书库详情与下载任务不是同一文件")
                if book.get("deleted") or book.get("active") == 0:
                    fail(ErrorCode.SOURCE_UNAVAILABLE, "书库记录已不可用")
                metadata = catalog_metadata(book)
                if metadata.format != "pdf":
                    fail(ErrorCode.UNSUPPORTED_SOURCE, "当前下载 worker 仅验收 PDF 文件")
                payload = read_api_response(client.get(base + "/file"))
                nested = payload.get("file") or {}
                link = (
                    nested.get("downloadLink")
                    or payload.get("downloadLink")
                    or payload.get("url")
                    or payload.get("link")
                )
                if not isinstance(link, str) or not link:
                    fail(ErrorCode.INVALID_RESPONSE, "书库没有提供文件地址")
                size = book.get("filesize")
                hints = source.hints.model_copy(
                    update={
                        "format": "pdf",
                        "size_bytes": int(size)
                        if str(size).isdigit() and int(size) > 0
                        else source.hints.size_bytes,
                    }
                )
                # 临时地址只交给内存中的传输对象；不落库、清单或日志。
                return ResolvedFile(url=urljoin(origin + "/", link), hints=hints)
        except httpx.TimeoutException:
            fail(ErrorCode.TIMEOUT, "书库取址超时", retryable=True)
        except httpx.TransportError:
            fail(ErrorCode.NETWORK, "书库取址网络故障", retryable=True)
