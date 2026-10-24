"""只提取书目中明确出现的字段，不猜测未提供的版次和分册。"""

import html
import re

from ..models import BookMetadata


def catalog_metadata(row: dict) -> BookMetadata:
    title = html.unescape(str(row.get("title") or "")).strip()
    edition = row.get("edition")
    # 部分来源的 edition 实际填的是出版年份，不能拿年份充当第几版。
    if edition and re.fullmatch(r"(?:19|20)\d{2}(?:[-./]\d{1,2})?", str(edition)):
        edition = None
    volumes = []
    # 仅去除明确的版次、分册标记，保留副标题等身份信息。
    for pattern, target in (
        (
            r"第[一二三四五六七八九十\d]+版|\b(?:\d+(?:st|nd|rd|th)|First|Second|Third|Fourth)\s+Edition\b",
            "edition",
        ),
        (r"[上中下]册", "volume"),
    ):
        for match in re.finditer(pattern, title, re.IGNORECASE):
            if target == "edition":
                edition = edition or match[0]
            else:
                volumes.append(match[0])
        title = re.sub(pattern, " ", title, flags=re.IGNORECASE)
    title = re.sub(r"[（(]\s*[）)]", "", title).strip(" .，,;；-—()（）")
    author = row.get("authors") or row.get("author") or ""
    authors = (
        tuple(str(x).strip() for x in author)
        if isinstance(author, list)
        else tuple(x.strip() for x in re.split(r"[;；]", html.unescape(str(author))) if x.strip())
    )
    isbns = []
    for key in ("isbn", "isbn10", "isbn13", "identifier"):
        raw = row.get(key) or ""
        if isinstance(raw, list):
            raw = ";".join(str(x) for x in raw)
        for item in re.split(r"[;,；\n]", str(raw)):
            value = re.sub(r"[\s-]", "", item).upper()
            if re.fullmatch(r"\d{9}[\dX]|\d{13}", value) and value not in isbns:
                isbns.append(value)
    extension = str(row.get("extension") or "").lower()
    return BookMetadata(
        title=title or None,
        authors=authors,
        edition=str(edition) if edition else None,
        volumes=tuple(volumes),
        language=str(row["language"]) if row.get("language") else None,
        isbns=tuple(isbns),
        format=extension if extension in {"pdf", "epub"} else None,
    )
