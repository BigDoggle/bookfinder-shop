"""保守核对明确字段；缺版次不能被相同书名或 ISBN 自动补全。"""

import re
import unicodedata

from .models import BookMatch, BookMetadata, MatchStatus


def normalized(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    return "".join(c for c in value if c.isalnum())


def edition(value: str) -> str:
    text = normalized(value)
    match = re.fullmatch(r"第?([一二三四五六七八九十]|\d+)(?:版|edition|ed)?", text)
    if not match:
        match = re.fullmatch(r"(\d+)(?:st|nd|rd|th)(?:edition|ed)?", text)
    english = {"first": "1", "second": "2", "third": "3", "fourth": "4"}
    for name, number in english.items():
        if text in {name, name + "edition"}:
            return number
    if match:
        return (
            str("一二三四五六七八九十".index(match[1]) + 1)
            if match[1] in "一二三四五六七八九十"
            else str(int(match[1]))
        )
    return text


def language(value: str) -> str:
    text = normalized(value)
    return {
        "中文": "zh",
        "汉语": "zh",
        "chinese": "zh",
        "zho": "zh",
        "zhcn": "zh",
        "英文": "en",
        "英语": "en",
        "english": "en",
        "eng": "en",
    }.get(text, text)


def match_book(actual: BookMetadata, expected: BookMetadata) -> BookMatch:
    differences, unknown = [], []
    for field in ("title", "authors", "edition", "language", "volumes", "isbns", "format"):
        wanted, found = getattr(expected, field), getattr(actual, field)
        if not wanted:
            continue
        if not found:
            unknown.append(field)
            continue
        normalizer = (
            edition if field == "edition" else language if field == "language" else normalized
        )
        if isinstance(wanted, tuple):
            left, right = {normalized(x) for x in wanted}, {normalized(x) for x in found}
            # 多 ISBN 中任一个相同即可；分册和作者必须包含本次明确指定的项。
            same = bool(left & right) if field == "isbns" else left <= right
        else:
            same = normalizer(wanted) == normalizer(found)
        if not same:
            differences.append(field)
    # “同济版”是编写机构线索，不是对作者全称的精确声明；不放宽明确的人名匹配。
    if expected.institution:
        institutions = [actual.institution] if actual.institution else list(actual.authors)
        if not institutions:
            unknown.append("institution")
        elif not any(normalized(expected.institution) in normalized(x) for x in institutions):
            differences.append("institution")
    status = (
        MatchStatus.MISMATCH
        if differences
        else MatchStatus.UNKNOWN
        if unknown
        else MatchStatus.MATCH
    )
    # 完全没有核对条件时，不宣称已确认是用户要的书。
    if not any(getattr(expected, f) for f in BookMetadata.model_fields):
        status = MatchStatus.UNKNOWN
    return BookMatch(status=status, differences=tuple(differences), unknown_fields=tuple(unknown))
