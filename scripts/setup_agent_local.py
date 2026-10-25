"""Windows 本地调试数据库：使用独立 WSL 集群，凭据以 DPAPI 保存。"""

import json
import os
import secrets
import subprocess
from pathlib import Path


def main():
    root = Path(__file__).resolve().parents[1]
    config = root / ".local/agent-database.dpapi"
    if config.exists():
        print("本地数据库配置已存在，未覆盖")
        return
    password = secrets.token_hex(24)
    # 固定开发角色与数据库，与正式环境没有网络或凭据关联。
    script = (
        "SET password_encryption='scram-sha-256';\n"
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='bookfinder_console') "
        "THEN CREATE ROLE bookfinder_console LOGIN; END IF; END $$;\n"
        f"ALTER ROLE bookfinder_console PASSWORD '{password}';\n"
        "SELECT 'CREATE DATABASE bookfinder_agent_dev OWNER bookfinder_console' "
        "WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname='bookfinder_agent_dev')\\gexec\n"
    )
    result = subprocess.run(
        [
            "wsl",
            "-d",
            "Ubuntu-20.04",
            "-u",
            "postgres",
            "--",
            "psql",
            "-p",
            "55432",
            "-v",
            "ON_ERROR_STOP=1",
            "postgres",
        ],
        input=script.encode(),
        capture_output=True,
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError("独立开发数据库初始化失败，未输出可能含凭据的 SQL 响应")
    payload = json.dumps(
        {"dsn": f"postgresql://bookfinder_console:{password}@127.0.0.1:55432/bookfinder_agent_dev"}
    )
    encrypted = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            "$v=[Console]::In.ReadToEnd(); "
            "ConvertTo-SecureString -String $v -AsPlainText -Force | ConvertFrom-SecureString",
        ],
        input=payload.encode(),
        capture_output=True,
        timeout=20,
        env={
            **os.environ,
            "PSModulePath": os.path.join(
                os.environ["SystemRoot"], "System32/WindowsPowerShell/v1.0/Modules"
            ),
        },
    )
    if encrypted.returncode:
        raise RuntimeError("本机凭据加密失败")
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_bytes(encrypted.stdout.strip())
    print("独立开发数据库已建立；凭据已加密保存到 .local/agent-database.dpapi")


if __name__ == "__main__":
    main()
