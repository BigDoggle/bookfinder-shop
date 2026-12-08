"""在 WSL 独立开发集群创建一次性测试库，运行全部测试后仅删除本次库。"""

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4


def run():
    root = Path(__file__).resolve().parents[1]
    config = root / ".local/agent-database.dpapi"
    command = (
        "$s=[Console]::In.ReadToEnd()|ConvertTo-SecureString; "
        "$p=[Runtime.InteropServices.Marshal]::SecureStringToBSTR($s); "
        "try {[Runtime.InteropServices.Marshal]::PtrToStringBSTR($p)} "
        "finally {[Runtime.InteropServices.Marshal]::ZeroFreeBSTR($p)}"
    )
    decrypted = subprocess.run(
        ["powershell", "-NoProfile", "-Command", command],
        input=config.read_bytes(),
        capture_output=True,
        timeout=20,
        env={
            **os.environ,
            "PSModulePath": os.path.join(
                os.environ["SystemRoot"], "System32/WindowsPowerShell/v1.0/Modules"
            ),
        },
    )
    if decrypted.returncode:
        raise RuntimeError("无法读取本机开发凭据")
    database = "bookfinder_test_agent_" + uuid4().hex
    prefix = ["wsl", "-d", "Ubuntu-20.04", "-u", "postgres", "--"]
    subprocess.run(
        [*prefix, "createdb", "-p", "55432", "-O", "bookfinder_console", database],
        check=True,
        capture_output=True,
    )
    dsn = json.loads(decrypted.stdout)["dsn"].rsplit("/", 1)[0] + "/" + database
    try:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "unittest",
                *(sys.argv[1:] or ["discover", "-s", "tests", "-v"]),
            ],
            cwd=root,
            env={**os.environ, "BOOKFINDER_TEST_DSN": dsn, "PYTHONUTF8": "1"},
        ).returncode
    finally:
        # 名称完全由本次创建，固定前缀验证后只清理这一个测试库，不碰开发或正式库。
        if not database.startswith("bookfinder_test_agent_"):
            raise RuntimeError("拒绝删除非本次测试库")
        subprocess.run(
            [*prefix, "dropdb", "-p", "55432", database], check=True, capture_output=True
        )


def main():
    # 短命的 createdb 退出后，WSL 可能空闲关机，导致长测试中途丢失数据库。
    # 保持本次发行版驻留，结束后只停止自己启动的客户端，不停止共享数据库。
    keeper = subprocess.Popen(
        ["wsl", "-d", "Ubuntu-20.04", "-u", "root", "--", "tail", "-f", "/dev/null"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        return run()
    finally:
        keeper.terminate()
        keeper.wait(timeout=10)


if __name__ == "__main__":
    raise SystemExit(main())
