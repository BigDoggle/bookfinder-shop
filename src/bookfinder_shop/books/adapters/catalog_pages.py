"""核验 MCP 返回的公开书目页，不跟随站外跳转，也不下载图书文件。"""

import asyncio
import re
from urllib.parse import urljoin

import httpx

from ..links import anna_catalog_link


async def _check(client, url, digest):
    for _ in range(4):
        # 每一跳都在发请求前核对域名及文件指纹。
        async with client.stream("GET", url) as response:
            if response.is_redirect:
                target = response.headers.get("location")
                url = anna_catalog_link(urljoin(url, target), digest) if target else None
                if not url:
                    return None
                continue
            if (
                response.status_code != 200
                or "text/html" not in response.headers.get("content-type", "").lower()
            ):
                return None
            body = bytearray()
            async for chunk in response.aiter_bytes(8192):
                body.extend(chunk)
                if len(body) >= 131072:
                    break
            # 通用首页、验证页以及 HTML 自动跳转页不作为书目入口。
            html = body.decode("utf-8", errors="replace").lower()
            title = re.search(r"<title\b[^>]*>(.*?)</title>", html, re.S)
            if (
                title
                and ("anna" in title[1] or "安娜" in title[1])
                and digest in html
                and not re.search(r"<meta\b[^>]*http-equiv\s*=\s*[\"']?refresh\b", html)
            ):
                return url
            return None
    return None


async def verify_catalog_links(pairs, *, transport=None):
    """同一次检索内合并相同入口，超时只影响链接，已经取得的书目仍可返回。"""
    checked = {}
    if not pairs:
        return checked
    slots = asyncio.Semaphore(5)
    async with httpx.AsyncClient(
        transport=transport, timeout=4, follow_redirects=False, trust_env=False
    ) as client:

        async def one(pair):
            url, digest = pair
            try:
                async with slots:
                    if target := await _check(client, url, digest):
                        checked[pair] = target
            except (httpx.HTTPError, ValueError):
                pass

        try:
            async with asyncio.timeout(8):
                await asyncio.gather(*(one(pair) for pair in dict.fromkeys(pairs)))
        except TimeoutError:
            pass
    return checked
