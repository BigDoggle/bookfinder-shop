"""仅把可直接交给读者打开的 HTTPS 来源地址交给网页。"""

import re
from urllib.parse import parse_qs, urlsplit, urlunsplit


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
