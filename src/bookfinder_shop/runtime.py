"""worker 生命周期与发布健康检查；不访问书库、不修改业务数据。"""

import argparse
import json
import os
import signal
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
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
    ZLibraryCredentials(
        origin=os.environ["ZLIBRARY_ORIGIN"],
        email=os.environ["ZLIBRARY_EMAIL"],
        password=os.environ["ZLIBRARY_PASSWORD"],
    )
    # 校验应用所需列，而不运行 CREATE/ALTER 或修改任何作业状态。
    with psycopg.connect(os.environ["BOOKFINDER_DATABASE_URL"], connect_timeout=10) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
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
    storage_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=storage_root) as probe:
        probe.write(b"bookfinder-health")
        probe.flush()
        os.fsync(probe.fileno())
    if worker_pid is not None:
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
    return {"status": "ok", "release_id": metadata["release_id"], "pid": worker_pid}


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
