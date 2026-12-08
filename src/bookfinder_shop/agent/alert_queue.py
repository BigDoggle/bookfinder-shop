"""独立磁盘告警队列：数据库故障时仍可保存，失败有限退避，重启后继续。"""

import hashlib
import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


class AlertQueue:
    def __init__(self, directory, send, *, interval=900, clock=time.time):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "alerts.sqlite3"
        self.send, self.interval, self.clock = send, interval, clock
        self.stop = threading.Event()
        with self.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS alerts (key TEXT PRIMARY KEY, body TEXT, "
                "uuid TEXT, attempts INTEGER, due REAL, sent REAL, state TEXT)"
            )
            db.execute("UPDATE alerts SET state='pending' WHERE state='sending'")
        self.path.chmod(0o600)
        self.thread = threading.Thread(target=self.run, daemon=True, name="feishu-outbox")
        self.thread.start()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                yield db
        finally:
            db.close()

    def put(self, key, text):
        digest, now = hashlib.sha256(repr(key).encode()).hexdigest(), self.clock()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state,sent,due FROM alerts WHERE key=?", (digest,)).fetchone()
            if row and (
                row[0] in {"pending", "sending"} or now - (row[1] or row[2]) < self.interval
            ):
                return False
            db.execute(
                "INSERT OR REPLACE INTO alerts VALUES (?,?,?,0,?,NULL,'pending')",
                (digest, text, str(uuid4()), now),
            )
        return True

    def tick(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT key,body,uuid,attempts FROM alerts WHERE state='pending' "
                "AND due<=? ORDER BY due LIMIT 1",
                (self.clock(),),
            ).fetchone()
            if row is None:
                return False
            db.execute("UPDATE alerts SET state='sending' WHERE key=?", (row[0],))
        try:
            self.send(row[1], message_uuid=row[2])
        except Exception as exc:
            attempts = row[3] + 1
            with self.connect() as db:
                db.execute(
                    "UPDATE alerts SET state=?,attempts=?,due=? WHERE key=?",
                    (
                        "failed" if attempts >= 8 else "pending",
                        attempts,
                        self.clock() + min(2**attempts * 5, 600),
                        row[0],
                    ),
                )
            logging.getLogger("bookfinder.alerts").warning(
                "飞书告警待重试 attempts=%s type=%s", attempts, type(exc).__name__
            )
        else:
            with self.connect() as db:
                db.execute(
                    "UPDATE alerts SET state='sent',sent=? WHERE key=?", (self.clock(), row[0])
                )
        return True

    def run(self):
        while not self.stop.wait(1):
            try:
                self.tick()
            except Exception as exc:
                logging.getLogger("bookfinder.alerts").warning(
                    "飞书队列暂不可用 type=%s", type(exc).__name__
                )

    def close(self):
        self.stop.set()
        self.thread.join(timeout=2)
