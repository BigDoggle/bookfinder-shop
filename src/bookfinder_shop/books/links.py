"""仅把可直接交给读者打开的 HTTPS 来源地址交给网页。"""

import re
from urllib.parse import parse_qs, urlsplit, urlunsplit

ANNAS_CATALOG = "https://annas-archive.gl"
_ANNA_HOSTS = {"annas-archive.gl", "annas-archive.pk", "annas-archive.gd", "annas-archive.org"}


def public_https_url(value):
    if not isinstance(value, str) or len(value) > 1000 or re.search(r"[\s\\]", value):
        return None
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme == "https"
            and parsed.hostname
            and not parsed.username
            and not parsed.password
            and parsed.port in (None, 443)
        ):
            return parsed
    except ValueError:
        pass
    return None


def anna_link(value, digest):
    page = public_https_url(value)
    return bool(
        page
        and page.hostname in _ANNA_HOSTS
        and not page.query
        and not page.fragment
        and isinstance(digest, str)
        and re.fullmatch(r"[0-9a-f]{32}", digest)
        and page.path.rstrip("/") == "/md5/" + digest
    )


def library_link(candidate):
    """网页只交付适配器实际识别的两种书库记录。普通书目、商城和文件镜像不算。"""
    source = candidate.get("source", {})
    for value in candidate.get("public_links", ()):
        page = public_https_url(value)
        if not page or page.query or page.fragment:
            continue
        # Z-Library 适配器在读取记录时已经核对 href 与登录来源同站。
        if (source.get("adapter"), source.get("provider")) == ("zlibrary_eapi", "zlibrary"):
            if re.fullmatch(r"/book/[^/]+(?:/[^/]+)*/?", page.path):
                return value
        if source.get("adapter") == "libgen_mcp" and source.get("provider") == "annas":
            if anna_link(value, source.get("record_id")):
                return value
    return None


def indexed_book_links(downloads, md5):
    if not isinstance(downloads, list) or not re.fullmatch(r"[a-f0-9]{32}", md5):
        return ()
    links = []
    for row in downloads:
        parsed = public_https_url(row.get("url")) if isinstance(row, dict) else None
        if parsed is None:
            continue
        if parsed.path.rstrip("/").rsplit("/", 1)[-1].lower() == md5:
            query = ""
        elif parse_qs(parsed.query).get("md5") == [md5] and parsed.path.endswith("/ads.php"):
            query = "md5=" + md5
        else:
            continue
        link = urlunsplit(("https", parsed.netloc, parsed.path, query, ""))
        if link not in links:
            links.append(link)
        if len(links) == 3:
            break
    return tuple(links)
