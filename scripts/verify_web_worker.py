"""手动验收真实模型。使用临时 SQLite，不接触现有会话，不注册为 CI。"""

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from bookfinder_shop.agent.settings import Settings
from bookfinder_shop.agent.web import create_app


def run():
    settings = Settings.from_env()
    app = create_app(settings)
    with TestClient(app, backend_options={"loop_factory": asyncio.SelectorEventLoop}) as client:
        cid = client.post("/api/conversations").json()["id"]
        url = "/api/conversations/" + cid
        latest = None
        overlap = False

        def state():
            nonlocal latest, overlap
            detail = client.get(url).json()
            tasks = detail["tasks"]
            snapshot = [(t["title"], t["revision"], t["action"]) for t in tasks]
            overlap |= (
                sum(
                    t["state"] == "active" and t["action"] not in ("queued", "updated")
                    for t in tasks
                )
                >= 2
            )
            if snapshot != latest:
                print(json.dumps(snapshot, ensure_ascii=False), flush=True)
                latest = snapshot
            if detail["conversation"]["has_error"] and detail["conversation"]["paused"]:
                raise RuntimeError("Router 运行失败")
            return detail

        def wait(predicate, seconds):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                value = state()
                if predicate(value):
                    return value
                time.sleep(0.3)
            raise RuntimeError("验收超时")

        def send(body):
            client.post(
                url + "/messages",
                json={
                    "external_id": str(uuid4()),
                    "content": body,
                },
            ).raise_for_status()

        try:
            send("帮我找天津大学的《化工原理》第四版。")
            first = wait(lambda d: d["tasks"] and "working" in d["tasks"][0]["steps"], 80)
            book_id = first["tasks"][0]["id"]
            send("顺便帮我排个杭州两日行程，核实浙江省博物馆之江馆区周一是否开放，附来源。")
            wait(
                lambda d: len(d["tasks"]) == 2 and all("working" in t["steps"] for t in d["tasks"]),
                100,
            )
            send("书只要下册")
            wait(lambda d: any(t["id"] == book_id and t["revision"] == 2 for t in d["tasks"]), 80)
            # Worker 写完结果与 Router 发布消息之间可能短暂空闲，只认当前版本实际发出的回复。
            final = wait(
                lambda d: (
                    len(d["tasks"]) == 2
                    and not d["running"]
                    and all((t["anchor"] or {}).get("role") == "assistant" for t in d["tasks"])
                ),
                300,
            )
            tasks = final["tasks"]
            book = next(t for t in tasks if t["id"] == book_id)
            travel = next(t for t in tasks if t["id"] != book_id)
            replies = {r["input_seq"]: r["content"] for r in final["replies"]}
            book_reply, travel_reply = (replies[t["anchor"]["seq"]] for t in (book, travel))
            evidence = app.state.repo.item(cid, travel["id"])["finder"].get("sources", [])
            checks = {
                "两项任务曾并行运行": overlap,
                "同一找书卡更新到下册": book["revision"] == 2,
                "行程独立完成": travel["state"] == "done" and travel["revision"] == 1,
                "行程读到网页正文": any(s["level"] == "page" for s in evidence),
                "Router 交付行程和来源": "杭州" in travel_reply and "https://" in travel_reply,
                "找书有答复": "下册" in book_reply,
            }
            print(json.dumps(checks, ensure_ascii=False))
            if not all(checks.values()):
                raise RuntimeError("未通过所有验收条件")
        except Exception:
            # 只显示安全诊断字段，排除原文、URL、密钥和模型推理。
            for e in app.state.telemetry.recent(cid, 0):
                if e["level"] in {"ERROR", "WARNING"} or e["event"] in {
                    "task.web_result",
                    "task.reported",
                    "task.report_rejected",
                }:
                    print(
                        {
                            k: e.get(k)
                            for k in (
                                "event",
                                "error_type",
                                "http_status",
                                "code",
                                "reason",
                                "status",
                                "activity",
                                "source_count",
                                "error",
                            )
                        }
                    )
            raise


if __name__ == "__main__":
    with (
        tempfile.TemporaryDirectory() as directory,
        patch.dict(
            os.environ,
            {
                "BOOKFINDER_SQLITE_PATH": str(Path(directory) / "web.sqlite3"),
                "BOOKFINDER_STORAGE_ROOT": directory,
                "BOOKFINDER_LOG_ROOT": directory,
                "FEISHU_APP_ID": "",
                "FEISHU_APP_SECRET": "",
                "FEISHU_RECEIVE_ID": "",
            },
        ),
    ):
        run()
