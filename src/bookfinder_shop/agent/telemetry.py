"""结构化滚动日志和页面调试事件；不记录对话原文、推理或凭据。"""

import json
import logging
import os
import re
import threading
import traceback
from collections import deque
from contextvars import ContextVar
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from uuid import uuid4

SENSITIVE = re.compile(
    r"password|secret|cookie|authorization|api.?key|token|dsn|database_url|reasoning_content", re.I
)
MEMORY_METRICS = frozenset(
    {
        "fixed_tokens",
        "system_tokens",
        "tool_schema_tokens",
        "business_tokens",
        "message_tokens",
        "total_tokens",
        "retained_tokens",
        "summary_tokens",
        "before_tokens",
        "after_tokens",
    }
)
TRACE = ContextVar("agent_trace", default=(None, None))


class BookLogBridge(logging.Handler):
    def __init__(self, telemetry):
        super().__init__()
        self.telemetry = telemetry

    def emit(self, record):
        self.telemetry.emit(
            "book.log", level=record.levelname, logger=record.name, message=record.getMessage()
        )


def sanitize(value):
    if isinstance(value, dict):
        return {
            str(k): "[redacted]"
            if SENSITIVE.search(str(k))
            and str(k)
            not in {
                "input_tokens",
                "output_tokens",
                "total_tokens",
                "input_token_details",
                "output_token_details",
                "cache_read",
                "cache_creation",
                "reasoning",
            }
            and not (
                str(k) in MEMORY_METRICS and isinstance(v, (int, float)) and not isinstance(v, bool)
            )
            else sanitize(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize(x) for x in value[:50]]
    if not isinstance(value, str):
        return value
    for key, secret in os.environ.items():
        if SENSITIVE.search(key) and len(secret) >= 6:
            value = value.replace(secret, "[redacted]")
    value = re.sub(r"https?://[^\s\"<>]+", "[url omitted]", value)
    value = re.sub(r"(?:postgres(?:ql)?://)[^\s]+", "[database omitted]", value)
    value = re.sub(r"\bsk-[\w-]+", "[redacted]", value)
    value = re.sub(r"eyJ[\w-]+\.[\w-]+\.[\w-]+", "[redacted]", value)
    return value[:6000]


def error_details(exc):
    # 不打印异常原文与局部变量，保留定位所需的异常类型、文件、函数和行号。
    return {
        "error_type": type(exc).__name__,
        "http_status": getattr(exc, "status_code", None),
        "sqlstate": getattr(exc, "sqlstate", None),
        "frames": [
            {"file": Path(x.filename).name, "function": x.name, "line": x.lineno}
            for x in traceback.extract_tb(exc.__traceback__)[-12:]
        ],
    }


def compact_exception(exc, limit=700):
    """交给模型的错误只留原因。长堆栈只保留最后一处位置，校验错误不附带原始输入。"""
    if hasattr(exc, "errors") and callable(exc.errors):
        parts = []
        errors = exc.errors()
        for err in errors[:6]:
            loc = ".".join(str(x) for x in err.get("loc", ())) or "input"
            parts.append(f"{loc}: {str(err.get('msg', ''))[:160]}")
        omitted = len(errors) - len(parts)
        text = "；".join(parts)
        if omitted:
            text += f"；另有{omitted}项已省略"
    else:
        text = str(exc)
        if "Traceback (most recent call last)" in text:
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            frames = [line for line in lines if line.startswith("File ")]
            tail = lines[-1] if lines else type(exc).__name__
            text = f"{tail}；最近位置 {frames[-1]}" if frames else tail
    text = re.sub(r"\s+", " ", sanitize(text)).strip()
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


class Telemetry:
    def __init__(self, root: Path, alerter=None):
        root.mkdir(parents=True, exist_ok=True)
        self.alerter = alerter
        self.logger = logging.getLogger("bookfinder.agent." + uuid4().hex)
        self.logger.setLevel(os.getenv("BOOKFINDER_LOG_LEVEL", "INFO").upper())
        self.logger.propagate = False
        handler = RotatingFileHandler(
            root / "events.jsonl", maxBytes=10_000_000, backupCount=5, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        self.logger.addHandler(handler)
        self.lock = threading.Lock()
        self.events = deque(maxlen=3000)
        self.sequence = 0
        self.book_logger = logging.getLogger("bookfinder_shop.books")
        self.book_logger.setLevel(logging.INFO)
        self.bridge = BookLogBridge(self)
        self.book_logger.addHandler(self.bridge)

    def emit(self, event, *, conversation_id=None, run_id=None, level="INFO", **fields):
        trace_cid, trace_run = TRACE.get()
        conversation_id = conversation_id or trace_cid
        run_id = run_id or trace_run
        with self.lock:
            self.sequence += 1
            row = sanitize(
                {
                    "id": self.sequence,
                    "time": datetime.now(UTC).isoformat(),
                    "event": event,
                    "level": level,
                    "conversation_id": str(conversation_id) if conversation_id else None,
                    "run_id": run_id,
                    **fields,
                }
            )
            self.events.append(row)
            self.logger.log(
                getattr(logging, level), json.dumps(row, ensure_ascii=False, default=str)
            )
        if (level == "ERROR" or fields.get("notify") is True) and self.alerter is not None:
            try:
                self.alerter.notify(row)
            except Exception as exc:
                logging.getLogger("bookfinder.alerts").warning(
                    "飞书告警未能开始 type=%s", type(exc).__name__
                )
        return row

    def recent(self, conversation_id, after=0):
        with self.lock:
            return [
                x
                for x in self.events
                if x["conversation_id"] == str(conversation_id) and x["id"] > after
            ][-200:]

    def close(self):
        if self.alerter is not None:
            self.alerter.close()
        self.book_logger.removeHandler(self.bridge)
        for handler in self.logger.handlers[:]:
            handler.close()
            self.logger.removeHandler(handler)
