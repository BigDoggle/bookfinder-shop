"""worker 生命周期与发布健康检查；不访问书库、不修改业务数据。"""

import argparse
import json
import os
import signal
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import closing, contextmanager
from pathlib import Path

import psycopg

from .books.adapters.zlibrary import ZLibraryCredentials
from .books.transfer import atomic_json


class WorkerRuntime:
    def __init__(self, directory: Path, release_file: Path | None = None):
        self.directory = directory
        self.release_id = (
            json.loads(release_file.read_text("utf-8"))["release_id"]
            if release_file
            else "development"
        )
        self.stop_requested = threading.Event()
        self.finished = threading.Event()
        self.state = "starting"
        self.last_poll_at = None

    def publish(self):
        atomic_json(
            self.directory / "worker.json",
            {
                "pid": os.getpid(),
                "release_id": self.release_id,
                "updated_at": time.time(),
                "state": self.state,
                "last_poll_at": self.last_poll_at,
            },
        )

    def heartbeat(self):
        while not self.finished.wait(5):
            try:
                self.publish()
            except OSError:
                # 心跳不能写入时发布检查会失败；不输出配置或异常原文。
                print('{"error":"WORKER_HEARTBEAT_IO"}', file=sys.stderr, flush=True)

    @contextmanager
    def signals(self):
        previous = {}
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGINT):
                previous[signum] = signal.signal(signum, lambda *_: self.stop_requested.set())
        try:
            yield
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)

    def run(self, executor, *, once=False):
        self.directory.mkdir(parents=True, exist_ok=True)
        thread = threading.Thread(target=self.heartbeat, daemon=True)
        with self.signals():
            self.state = "idle"
            self.publish()
            thread.start()
            try:
                while not self.stop_requested.is_set():
                    self.state = "busy"
                    job_id = executor.run_once()
                    self.last_poll_at = time.time()
                    self.state = "idle"
                    if once:
                        return job_id
                    if job_id is None:
                        self.stop_requested.wait(0.5)
                return None
            finally:
                # SIGTERM 只停止领取新任务，当前 run_once 保持原有租约和检查点协议。
                self.state = "stopped"
                self.finished.set()
                thread.join(timeout=6)
                self.publish()


def check_runtime(storage_root: Path, release_file: Path, worker_pid: int | None = None):
    metadata = json.loads(release_file.read_text("utf-8"))
    components = metadata.get("components", ["worker"])
    worker = "worker" in components or "agent" not in components
    sqlite_path = None
    if "agent" in components:
        # 预检只验证必要配置；模型联网调用由发布后的限量验收单独执行。
        from .agent.settings import Settings

        sqlite_path = Settings.from_env().sqlite_path
    if worker or os.getenv("ZLIBRARY_ORIGIN"):
        ZLibraryCredentials(
            origin=os.environ["ZLIBRARY_ORIGIN"],
            email=os.environ["ZLIBRARY_EMAIL"],
            password=os.environ["ZLIBRARY_PASSWORD"],
        )
    if sqlite_path is not None:
        check_sqlite(sqlite_path, running=worker_pid is not None)
    if sqlite_path is None or worker:
        # 历史下载入口仍需验证业务表，发布探针只读。
        with psycopg.connect(os.environ["BOOKFINDER_DATABASE_URL"], connect_timeout=10) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            if worker:
                conn.execute(
                    "SELECT id, state, resource_key, lease_token, lease_expires_at, "
                    "source, attempt_count, file_asset_id, retry_of_job_id, next_run_at, "
                    "deadline_at, last_error, created_at, updated_at "
                    "FROM bookfinder.download_jobs LIMIT 0"
                )
                conn.execute(
                    "SELECT id, sha256, size_bytes, format, storage_status, book_metadata, "
                    "review_status, review, source_provenance, last_accessed_at, "
                    "created_at, updated_at FROM bookfinder.file_assets LIMIT 0"
                )
            else:
                conn.execute("SELECT 1")
    storage_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=storage_root) as probe:
        probe.write(b"bookfinder-health")
        probe.flush()
        os.fsync(probe.fileno())
    if worker_pid is not None and worker:
        value = json.loads((storage_root.parent / "runtime/worker.json").read_text("utf-8"))
        age = time.time() - value["updated_at"]
        if (
            value["pid"] != worker_pid
            or value["release_id"] != metadata["release_id"]
            or not 0 <= age <= 20
            or value["state"] not in {"idle", "busy"}
            or (value["state"] == "idle" and value["last_poll_at"] is None)
        ):
            raise ValueError("worker 心跳与当前发布不符")
    if worker_pid is not None and "agent" in components:
        check_agent_http(worker_pid, metadata["release_id"])
    return {"status": "ok", "release_id": metadata["release_id"], "pid": worker_pid}


def check_sqlite(path, *, running):
    # JSON 路径运算符及 WAL 写入要求在切换前检查，探针不会创建空业务库。
    if sqlite3.sqlite_version_info < (3, 39) or not path.is_absolute():
        raise ValueError("网页数据库需要 SQLite 3.39 或更高版本，以及绝对路径")
    with tempfile.TemporaryFile(dir=path.parent):
        pass
    checkpoints = path.with_name(path.name + ".checkpoints")
    for target, table in ((path, "conversations"), (checkpoints, "checkpoints")):
        if running or target.exists():
            with closing(
                sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=4)
            ) as conn:
                conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()


def check_agent_http(pid, release_id):
    # 不使用代理环境访问回环地址，避免健康探针意外走公网代理。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open("http://127.0.0.1:8765/healthz", timeout=5) as response:
        value = json.loads(response.read(4096))
    if value != {"status": "ok", "pid": pid, "release_id": release_id}:
        raise ValueError("Agent HTTP 服务与当前发布不符")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--storage-root", type=Path, required=True)
    parser.add_argument("--release-file", type=Path, required=True)
    parser.add_argument("--worker-pid", type=int)
    args = parser.parse_args()
    try:
        print(json.dumps(check_runtime(args.storage_root, args.release_file, args.worker_pid)))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "failed", "error_type": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
