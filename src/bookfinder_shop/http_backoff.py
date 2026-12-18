"""解析书源与网页工具共享的 HTTP 退避信号。"""

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from math import ceil


def retry_after_seconds(response) -> int | None:
    """Retry-After 可以是秒数或 HTTP 日期。无效值交由调用方选用默认冷却。"""
    value = response.headers.get("retry-after", "").strip()
    if not value or len(value) > 128:
        return None
    if value.isascii() and value.isdecimal():
        return int(value) if len(value) <= 10 else None
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0, ceil((when - datetime.now(UTC)).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return None
