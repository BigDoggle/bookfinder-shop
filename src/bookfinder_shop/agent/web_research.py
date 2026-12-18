"""Worker 的公开网页工具。搜索与抓取均在 DeepSeek 端执行，本机不访问模型提供的地址。"""

import asyncio
import hashlib
import ipaddress
import re
from math import ceil
from time import monotonic
from urllib.parse import parse_qsl

import httpx

from ..books.links import public_https_url, withdrawn_host
from ..http_backoff import retry_after_seconds


def source_ref(url):
    return "W" + hashlib.sha256(url.encode()).hexdigest()[:10]


def web_url(value):
    parts = public_https_url(value)
    if not parts or any(ch in value for ch in '<>"\x00'):
        return None
    host = parts.hostname.lower().rstrip(".")
    if withdrawn_host(host):
        return None
    try:
        if not ipaddress.ip_address(host).is_global:
            return None
    except ValueError:
        if "." not in host or host.endswith((".local", ".localhost", ".internal")):
            return None
    if any(
        re.search(r"token|signature|credential|password|api[_-]?key", key, re.I)
        for key, _ in parse_qsl(parts.query)
    ):
        return None
    return value


def grounded_links(text, allowed):
    """只去掉没有本轮依据的链接目标，保留原句、链接文字和同段其他来源。"""
    parts, cited = [], set()
    pattern = re.compile(r"""https?://[^\s<>"'\]】（），。；、！？]+""", re.I)
    pos = saved = 0
    while match := pattern.search(text, pos):
        url = match.group()
        markdown = text[max(0, match.start() - 2) : match.start()] == "]("
        if markdown:
            # Markdown 的配对右括号结束链接，后面的中文说明不属于网址。
            depth = 0
            for i, char in enumerate(url):
                if char == "(":
                    depth += 1
                elif char == ")":
                    if not depth:
                        url = url[:i]
                        break
                    depth -= 1
        elif url not in allowed:
            # 保留 DOI 等地址自带的括号，只移除句末标点和外层括号。
            while url not in allowed and url.endswith((")", ".", ",", ";", "!", "?")):
                if url.endswith(")") and url.count(")") <= url.count("("):
                    break
                url = url[:-1]
        pos = match.start() + len(url)
        if url in allowed:
            cited.add(url)
            continue
        start = match.start()
        if markdown and text[pos : pos + 1] == ")":
            start -= 1
            pos += 1
        parts.append(text[saved:start])
        saved = pos
    parts.append(text[saved:])
    return "".join(parts), cited


class WebResearch:
    def __init__(self, settings, *, transport=None):
        self.base = settings.base_url.rstrip("/").removesuffix("/v1") + "/v1/tools"
        self.key = settings.api_key
        self.transport = transport
        self._retry_at = {}

    @staticmethod
    def _limited(remaining):
        return {
            "error": "web_429",
            "retry_after_seconds": remaining,
            "note": "这项网页工具暂时限流。请先使用已有资料或其他来源。",
        }

    async def _post(self, action, payload):
        # 搜索与读页分别冷却，避免在不同任务间重复消耗同一接口的额度。
        remaining = ceil(self._retry_at.get(action, 0) - monotonic())
        if remaining > 0:
            return self._limited(remaining)
        async with httpx.AsyncClient(
            transport=self.transport, timeout=15, follow_redirects=False
        ) as client:
            for attempt in range(2):
                try:
                    response = await client.post(
                        f"{self.base}/{action}",
                        headers={"Authorization": f"Bearer {self.key}"},
                        json=payload,
                    )
                    code = response.status_code
                    if code == 200:
                        data = response.json()
                        return data if isinstance(data, dict) else {"error": "invalid_response"}
                    if code == 429:
                        delay = retry_after_seconds(response) or 60
                        self._retry_at[action] = max(
                            self._retry_at.get(action, 0), monotonic() + delay
                        )
                        return self._limited(delay)
                    if code != 408 and code < 500:
                        break
                except httpx.RequestError:
                    code = "network"
                except ValueError:
                    return {"error": "invalid_response"}
                if attempt == 0:
                    await asyncio.sleep(0.35)
        # 不把网关返回的原文、令牌或个人信息传给模型或日志。
        return {"error": f"web_{code}", "note": "此渠道未能获取内容，不能算作已核实。"}

    async def search(self, query):
        data = await self._post("search", {"query": query, "count": 5, "need_content": False})
        if "error" in data:
            return data, []
        sources, rows = [], []
        if not isinstance(data.get("results"), list):
            return {"error": "invalid_response"}, []
        for row in data["results"][:5]:
            if not isinstance(row, dict) or not (url := web_url(row.get("url"))):
                continue
            source = {
                "ref": source_ref(url),
                "url": url,
                "title": str(row.get("title") or "")[:180],
                "level": "snippet",
            }
            sources.append(source)
            rows.append(
                {**source, "snippet": str(row.get("snippet") or row.get("summary") or "")[:600]}
            )
        return {"results": rows, "note": "仅搜索摘要。需要核实正文时用 read_page。"}, sources

    async def read(self, url):
        if not web_url(url):
            return {"error": "public_https_url_required"}, []
        data = await self._post("fetch", {"url": url})
        if "error" in data:
            return data, []
        content = data.get("content")
        if not isinstance(content, str) or not content.strip():
            return {"error": "no_readable_content"}, []
        source = {
            "ref": source_ref(url),
            "url": url,
            "title": str(data.get("title") or "")[:180],
            "level": "page",
        }
        return {**source, "content": content[:8000], "truncated": len(content) > 8000}, [source]
