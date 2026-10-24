"""用已安装的 PostgreSQL 程序启动独立临时实例，不连接现有服务。"""

import argparse
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", type=Path, required=True)
    parser.add_argument("--run-script", type=Path, help="在独立实例中运行本项目验证脚本")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    parent = (root / "var/tmp/postgres-tests").resolve()
    parent.mkdir(parents=True, exist_ok=True)
    cluster = Path(tempfile.mkdtemp(prefix="run-", dir=parent)).resolve()
    suffix = ".exe" if os.name == "nt" else ""
    initdb, pg_ctl = (args.pg_bin / (name + suffix) for name in ("initdb", "pg_ctl"))
    if not initdb.is_file() or not pg_ctl.is_file():
        parser.error("指定目录中没有 initdb 和 pg_ctl")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    password = secrets.token_hex(24)
    password_file = cluster / "password.tmp"
    password_file.write_text(password, encoding="utf-8")
    password_file.chmod(0o600)
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

    def run(arguments):
        # 后台服务可能继承输出句柄；使用文件，避免 Windows 管道一直等不到 EOF。
        with (cluster / "commands.log").open("ab") as log:
            completed = subprocess.run(
                [str(x) for x in arguments],
                stdout=log,
                stderr=log,
                timeout=60,
                creationflags=flags,
            )
        if completed.returncode:
            raise RuntimeError("临时 PostgreSQL 启停失败；诊断日志保留于 var/tmp/postgres-tests")

    started = False
    try:
        run(
            [
                initdb,
                "-D",
                cluster / "data",
                "-U",
                "bookfinder",
                "--encoding=UTF8",
                "--locale=C",
                "--auth=scram-sha-256",
                "--pwfile",
                password_file,
                "--no-instructions",
            ]
        )
        password_file.unlink()
        # 只监听本机，使用随机端口和随机密码，与已有 PostgreSQL 服务完全隔离。
        run(
            [
                pg_ctl,
                "-D",
                cluster / "data",
                "-l",
                cluster / "server.log",
                "-w",
                "-t",
                "30",
                "-o",
                f"-h 127.0.0.1 -p {port}",
                "start",
            ]
        )
        started = True
        import psycopg
        from psycopg import sql

        database = "bookfinder_test_" + uuid4().hex
        dsn = f"postgresql://bookfinder:{password}@127.0.0.1:{port}/"
        with psycopg.connect(dsn + "postgres", autocommit=True, connect_timeout=5) as connection:
            connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        environment = dict(os.environ, BOOKFINDER_TEST_DSN=dsn + database, PYTHONUTF8="1")
        result = subprocess.run(
            [sys.executable, str(args.run_script.resolve())]
            if args.run_script
            else [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=7200 if args.run_script else 90,
        )
        print(result.stdout, end="")
        print(result.stderr, end="", file=sys.stderr)
        return result.returncode
    finally:
        if password_file.exists():
            password_file.unlink()
        if (cluster / "data/postmaster.pid").exists():
            run([pg_ctl, "-D", cluster / "data", "-m", "fast", "-w", "-t", "30", "stop"])
        # 只删除本次创建、已停止的实例目录，绝不清理外部服务或父目录。
        if started and cluster.is_relative_to(parent) and cluster.parent == parent:
            for attempt in range(3):
                try:
                    shutil.rmtree(cluster)
                    break
                except PermissionError:
                    if attempt == 2:
                        print(
                            "临时实例已停止，部分日志仍被 Windows 占用，"
                            "保留在 var/tmp/postgres-tests",
                            file=sys.stderr,
                        )
                    else:
                        time.sleep(0.25)


if __name__ == "__main__":
    raise SystemExit(main())
