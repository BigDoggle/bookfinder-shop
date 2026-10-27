"""启动真实本地 Agent Server，检查官方任务工具及通知，不调用真实模型。"""

import asyncio
import importlib.metadata
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
from langgraph_sdk import get_client


async def exercise(url: str) -> list[dict]:
    client = get_client(url=url)
    checks = []

    async def run(tid, text):
        started = await client.runs.create(
            tid, "supervisor", input={"messages": [{"role": "user", "content": text}]}
        )
        await client.runs.join(tid, started["run_id"])
        final = await client.runs.get(tid, started["run_id"])
        assert final["status"] == "success", final
        return await client.threads.get_state(tid)

    async def fresh():
        return (await client.threads.create())["thread_id"]

    def notices(state, task_id=None):
        found = []
        for m in state["values"].get("messages", []):
            content = m.get("content")
            if (
                m.get("type") == "ai"
                and isinstance(content, str)
                and content.startswith("NOTICES: ")
            ):
                for notice in json.loads(content.removeprefix("NOTICES: ")):
                    if task_id is None or notice["event"]["task_id"] == task_id:
                        found.append(notice)
        return found

    async def wait_notice(tid, task_id, status="success"):
        # 测试端观察持久状态；这不是让客服模型轮询下载。
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            state = await client.threads.get_state(tid)
            if any(n["event"]["status"] == status for n in notices(state, task_id)):
                return state
            await asyncio.sleep(0.2)
        raise AssertionError(f"任务没有自动通知：{tid} / {task_id} / {status}")

    async def launch(tid, marker, **kwargs):
        before = await client.threads.get_state(tid)
        old = set(before["values"].get("async_tasks", {}))
        state = await run(tid, "START:" + json.dumps({"marker": marker, **kwargs}))
        created = set(state["values"]["async_tasks"]) - old
        assert len(created) == 1, state
        return created.pop(), state

    async def record(name, operation):
        started = time.monotonic()
        try:
            details = await operation()
            result = {
                "name": name,
                "passed": True,
                "seconds": round(time.monotonic() - started, 2),
                **details,
            }
        except Exception as exc:
            result = {
                "name": name,
                "passed": False,
                "error": str(exc),
                "error_type": type(exc).__name__,
            }
        checks.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)

    async def idle_isolated():
        tid = await fresh()
        await run(tid, "PARENT_ONLY_SENTINEL")
        task, state = await launch(tid, "isolated", delay=4)
        assert not notices(state, task), "启动工具阻塞等待了完成通知"
        await run(tid, "下载期间继续聊天")
        assert (await client.threads.get(task))["status"] == "busy", "未观察到父子同时运行"
        state = await wait_notice(tid, task)
        child = await client.threads.get_state(task)
        output = json.loads(child["values"]["messages"][-1]["content"])
        assert len(output["received_human_messages"]) == 1, output
        assert "PARENT_ONLY_SENTINEL" not in json.dumps(child["values"]), child
        assert task != tid
        assert len(notices(state, task)) == 1
        await run(tid, "通知后再聊一句")
        assert len(notices(await client.threads.get_state(tid), task)) == 1
        runs = await client.runs.list(tid)
        assert len(runs) == 5, "预期4次主动输入 + 1次自动通知运行"
        return {
            "parent_thread": tid,
            "child_thread": task,
            "parent_runs": len(runs),
            "notification_count": 1,
        }

    async def busy_parent():
        tid = await fresh()
        task, _ = await launch(tid, "busy", delay=2)
        state = await run(tid, "BUSY")
        assert len(notices(state, task)) == 1, state
        return {"parent_thread": tid, "child_thread": task, "notification_count": 1}

    async def parallel():
        tid = await fresh()
        first, _ = await launch(tid, "first", delay=3)
        second, _ = await launch(tid, "second", delay=3)
        assert first != second
        statuses = [(await client.threads.get(t))["status"] for t in (first, second)]
        assert statuses == ["busy", "busy"], statuses
        await wait_notice(tid, first)
        state = await wait_notice(tid, second)
        assert len(notices(state)) == 2, state
        return {"parent_thread": tid, "children": [first, second], "observed_statuses": statuses}

    async def update():
        tid = await fresh()
        task, _ = await launch(tid, "old", revision=1, delay=8)
        original = (await client.runs.list(task))[0]["run_id"]
        await run(
            tid,
            "UPDATE:"
            + json.dumps(
                {
                    "task_id": task,
                    "message": json.dumps({"marker": "new", "revision": 2, "delay": 1}),
                }
            ),
        )
        state = await wait_notice(tid, task)
        child = await client.threads.get_state(task)
        result = json.loads(child["values"]["messages"][-1]["content"])["result"]
        assert result == {"marker": "new", "revision": 2}, result
        old_status = (await client.runs.get(task, original))["status"]
        assert old_status == "interrupted", old_status
        assert len(notices(state, task)) == 1, state
        return {"child_thread": task, "old_run_status": old_status, "latest_result": result}

    async def cancel():
        tid = await fresh()
        task, _ = await launch(tid, "cancel", delay=5)
        run_id = (await client.runs.list(task))[0]["run_id"]
        state = await run(tid, "CANCEL:" + task)
        assert state["values"]["async_tasks"][task]["status"] == "cancelled"
        await asyncio.sleep(6)
        state = await client.threads.get_state(tid)
        assert not notices(state, task), state
        status = (await client.runs.get(task, run_id))["status"]
        assert status == "interrupted", status
        return {"child_thread": task, "run_status": status, "notification_count": 0}

    async def failure():
        tid = await fresh()
        task, _ = await launch(tid, "failure", fail=True, delay=2)
        state = await wait_notice(tid, task, "error")
        assert len(notices(state, task)) == 1
        return {"child_thread": task, "notification_status": "error"}

    for name, operation in [
        ("isolated_idle_wakeup_and_continue_chat", idle_isolated),
        ("busy_parent_receives_result_at_boundary", busy_parent),
        ("parallel_children", parallel),
        ("update_same_task_interrupts_old_run", update),
        ("cancel_no_success_notification", cancel),
        ("failure_wakes_parent", failure),
    ]:
        await record(name, operation)
    return checks


def main():
    root = Path(__file__).resolve().parents[2]
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    output = root / "var" / "runs" / "async-subagents" / stamp
    server_dir = output / "server"
    server_dir.mkdir(parents=True)
    for name in ("graphs.py", "langgraph.json"):
        shutil.copy2(Path(__file__).with_name(name), server_dir / name)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {
        k: v
        for k, v in os.environ.items()
        if not any(term in k.upper() for term in ("KEY", "TOKEN", "SECRET", "PASSWORD", "DSN"))
    }
    env.update(
        {
            "LANGSMITH_TRACING": "false",
            "LANGCHAIN_TRACING_V2": "false",
            "LANGGRAPH_CLI_NO_ANALYTICS": "1",
            "PYTHONUTF8": "1",
            "LANGGRAPH_LOG_LEVEL": "WARNING",
            "LOG_COLOR": "false",
            "LOG_JSON": "true",
        }
    )
    cli = Path(sys.executable).with_name("langgraph.exe" if os.name == "nt" else "langgraph")
    args = [
        str(cli),
        "dev",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--no-browser",
        "--no-reload",
        "--n-jobs-per-worker",
        "8",
    ]
    report = {
        "time_utc": stamp,
        "versions": {
            name: importlib.metadata.version(name)
            for name in (
                "deepagents",
                "langgraph",
                "langgraph-sdk",
                "langgraph-cli",
                "langgraph-api",
                "langgraph-runtime-inmem",
            )
        },
    }
    with (output / "server.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(args, cwd=server_dir, env=env, stdout=log, stderr=log)
        try:
            url = f"http://127.0.0.1:{port}"
            deadline = time.monotonic() + 80
            with httpx.Client(trust_env=False) as client:
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        raise RuntimeError("Agent Server 启动失败，见 server.log")
                    try:
                        if client.get(url + "/ok", timeout=1).is_success:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(0.2)
                else:
                    raise TimeoutError("Agent Server 未就绪")
            report["checks"] = asyncio.run(exercise(url))
            report["passed"] = all(c["passed"] for c in report["checks"])
        except Exception as exc:
            report.update(passed=False, error=str(exc), error_type=type(exc).__name__)
        finally:
            # 只终止本实验创建的进程树，不影响其他本地服务。
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    capture_output=True,
                    check=False,
                )
            else:
                process.terminate()
            process.wait(timeout=15)
    (output / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"证据目录：{output}")
    raise SystemExit(0 if report["passed"] else 1)


if __name__ == "__main__":
    main()
