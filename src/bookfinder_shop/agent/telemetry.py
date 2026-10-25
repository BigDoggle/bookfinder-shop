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
    r"password|secret|cookie|authorization|api.?key|token|dsn|database_url", re.I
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


class Telemetry:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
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
        return row

    def recent(self, conversation_id, after=0):
        with self.lock:
            return [
                x
                for x in self.events
                if x["conversation_id"] == str(conversation_id) and x["id"] > after
            ][-200:]

    def close(self):
        self.book_logger.removeHandler(self.bridge)
        for handler in self.logger.handlers[:]:
            handler.close()
            self.logger.removeHandler(handler)
