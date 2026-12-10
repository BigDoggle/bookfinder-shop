"""仅给网页 Worker 推荐需要辨认的书目。相似分数不代表已经确认。"""

import re
import unicodedata
from difflib import SequenceMatcher

from .matching import normalized


def _similar(a, b):
    a, b = normalized(a), normalized(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if min(len(a), len(b)) < 3:
        return 0.0
    return SequenceMatcher(None, a[:512], b[:512], autojunk=False).ratio()


def _name_variant(wanted, actual):
    def words(name):
        return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", name).casefold())

    w, a = words(wanted), words(actual)
    # 允许姓氏、姓名倒序及首字母缩写，不让姓相同但名字不同的人互相替代。
    return bool(
        w
        and a
        and (
            sorted(a) == sorted(w)
            or (len(w) == 1 and w[0] in a)
            or (
                len(w) == len(a)
                and w[-1] == a[-1]
                and all(
                    x == y or (min(len(x), len(y)) == 1 and x[0] == y[0])
                    for x, y in zip(w[:-1], a[:-1], strict=True)
                )
            )
        )
    )


def review_score(entry, expected):
    meta, match = entry["candidate"]["metadata"], entry["match"]
    differences = set(match["differences"])
    if (
        not differences
        or differences - {"title", "authors"}
        or match["unknown_fields"]
        or not expected.title
        or not meta.get("title")
    ):
        return 0.0
    if "authors" in differences and not all(
        any(_name_variant(w, a) for a in meta.get("authors", ())) for w in expected.authors
    ):
        return 0.0
    a, b = expected.title, meta["title"]
    head_a, *sub_a = re.split(r"[:：]", a, maxsplit=1)
    head_b, *sub_b = re.split(r"[:：]", b, maxsplit=1)
    if sub_a and sub_b and _similar(sub_a[0], sub_b[0]) < 0.72:
        return 0.0
    score = _similar(a, b)
    if bool(sub_a) != bool(sub_b):
        score = max(score, _similar(head_a, head_b) * 0.95)
    corroborated = bool(expected.isbns or (expected.authors and "authors" not in differences))
    short_han = 3 <= len(normalized(a)) <= 6 and re.fullmatch(r"[\u3400-\u9fff]+", normalized(a))
    return score if score >= (0.70 if corroborated or short_han else 0.79) else 0.0
