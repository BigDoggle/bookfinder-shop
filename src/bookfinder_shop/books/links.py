"""仅把可直接交给读者打开的 HTTPS 来源地址交给网页。"""

import hashlib
import re
from urllib.parse import urlsplit

ANNAS_CATALOG = "https://annas-archive.gl"
_ANNA_HOSTS = {"annas-archive.gl", "annas-archive.pk", "annas-archive.gd", "annas-archive.org"}
_ANNA_HOSTS |= {"en." + host for host in _ANNA_HOSTS}


# 来自已撤回的 MCP 入口。只限制新回复的交付，不改变已有聊天记录。
WITHDRAWN_HOSTS = (
    "libgen.xyz",
    "libgen.li",
    "libgen.pw",
    "randombook.org",
    "libgen.rs",
    "libgen.is",
    "libgen.st",
    "libgen.la",
    "libgen.bz",
    "libgen.vg",
)
_WITHDRAWN_TEXT = re.compile(
    r"(?<![a-z0-9_-])(?:"
    + "|".join(re.escape(h) for h in WITHDRAWN_HOSTS)
    + r")(?![a-z0-9_-]|\.[a-z0-9_-])",
    re.I,
)


def contains_withdrawn_link(text):
    return bool(_WITHDRAWN_TEXT.search(text))


def withdrawn_host(host):
    host = (host or "").lower().rstrip(".")
    return any(host == base or host.endswith("." + base) for base in WITHDRAWN_HOSTS)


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


def anna_catalog_link(value, digest):
    page = public_https_url(value)
    if (
        page
        and page.hostname in _ANNA_HOSTS
        and not page.fragment
        and isinstance(digest, str)
        and re.fullmatch(r"[0-9a-f]{32}", digest)
        and page.path.rstrip("/") == "/md5/" + digest
    ):
        return f"https://{page.hostname}/md5/{digest}"
    return None


def reference_page(provider, value):
    """MCP 给出标识符时只用固定的公开书目解析器，不把原始外链当成文件。"""
    if not isinstance(value, str):
        return None
    if provider == "openlibrary" and re.fullmatch(r"\d{9}[\dX]|\d{13}", value):
        return "https://openlibrary.org/isbn/" + value
    if (
        provider in ("openalex", "crossref")
        and re.fullmatch(r"10\.\d{4,9}/[-._;()/:a-zA-Z0-9]{1,240}", value)
        and not {".", ".."}.intersection(value.split("/"))
    ):
        return "https://doi.org/" + value
    return None


def reference_id(url):
    return hashlib.sha256(url.encode()).hexdigest()


def library_link(candidate):
    """新候选和已保存的旧候选走同一套发布检查。"""
    source = candidate.get("source", {})
    for value in candidate.get("public_links", ()):
        page = public_https_url(value)
        if not page or page.fragment or page.query or withdrawn_host(page.hostname):
            continue
        if (source.get("adapter"), source.get("provider")) == ("zlibrary_eapi", "zlibrary"):
            if re.fullmatch(r"/book/[^/]+(?:/[^/]+)*/?", page.path):
                return value
        if source.get("adapter") == "libgen_mcp" and source.get("mode") == "checked_catalog":
            if anna_catalog_link(value, source.get("record_id")) == value:
                return value
        if source.get("adapter") == "libgen_mcp" and source.get("mode") == "bibliographic":
            identifier = page.path.removeprefix("/isbn/").lstrip("/")
            if reference_page(source.get("provider"), identifier) == value and reference_id(
                value
            ) == source.get("record_id"):
                return value
    return None


def listed_anna_links(row, digest):
    """只取这一条记录实际列出的入口，剥离推广参数，不按指纹猜地址。"""
    downloads = row.get("downloads")
    if not isinstance(downloads, list):
        return ()
    return tuple(
        dict.fromkeys(
            link
            for entry in downloads
            if isinstance(entry, dict)
            if (link := anna_catalog_link(entry.get("url"), digest))
        )
    )
