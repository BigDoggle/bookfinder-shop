"""网页服务发布健康检查；不访问书库、不修改业务数据。"""

import argparse
import json
import os
import sqlite3
import tempfile
import urllib.request
from contextlib import closing
from pathlib import Path

import psycopg

from .books.adapters.zlibrary import ZLibraryCredentials


def check_runtime(storage_root: Path, release_file: Path, worker_pid: int | None = None):
    metadata = json.loads(release_file.read_text("utf-8"))
    from .agent.settings import Settings

    sqlite_path = Settings.from_env().sqlite_path
    if os.getenv("ZLIBRARY_ORIGIN"):
        ZLibraryCredentials(
            origin=os.environ["ZLIBRARY_ORIGIN"],
            email=os.environ["ZLIBRARY_EMAIL"],
            password=os.environ["ZLIBRARY_PASSWORD"],
        )
    if sqlite_path is not None:
        check_sqlite(sqlite_path, running=worker_pid is not None)
    if sqlite_path is None:
        # 显式配置 PostgreSQL 时只探测连接。
        with psycopg.connect(os.environ["BOOKFINDER_DATABASE_URL"], connect_timeout=10) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SELECT 1")
    storage_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=storage_root) as probe:
        probe.write(b"bookfinder-health")
        probe.flush()
        os.fsync(probe.fileno())
    if worker_pid is not None:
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
