"""真实 PG、PDF 渲染与官方 Harness 组合验证；默认不调用外部模型。"""

import asyncio
import io
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from PIL import Image, ImageDraw
from test_agent import model, tool_call
from test_repository import PostgresTestCase

from bookfinder_shop.agent.harness import RunContext, build_harness, build_model
from bookfinder_shop.agent.media import MAX_UPLOAD, MediaError, MediaStore
from bookfinder_shop.agent.repository import AgentRepository
from bookfinder_shop.agent.service import AgentService
from bookfinder_shop.agent.settings import Settings
from bookfinder_shop.agent.telemetry import Telemetry
from bookfinder_shop.agent.web import create_app
from bookfinder_shop.books.tools import BookTools


def png():
    image = Image.new("RGB", (120, 160), "white")
    ImageDraw.Draw(image).text((10, 20), "BOOK 4827", fill="black")
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    image.close()
    return buffer.getvalue()


class MediaAgentTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.repo = AgentRepository(self.pool)
        self.repo.initialize()
        self.repo.query(
            "TRUNCATE agent.outbox,agent.inbox,agent.media,agent.items,agent.conversations"
        )
        self.cid = self.repo.create()["id"]
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = Settings(
            os.environ["BOOKFINDER_TEST_DSN"], "placeholder", storage_root=Path(self.temp.name)
        )
        self.media = MediaStore(self.settings.storage_root, self.repo)
        self.logs = Telemetry(Path(self.temp.name) / "logs")
        self.addCleanup(self.logs.close)
        self.books = BookTools(None)

    def run_async(self, operation):
        import asyncio

        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            return runner.run(operation)

    def graph(self, m, saver=None):
        return build_harness(
            self.settings, self.repo, self.books, self.logs, saver or InMemorySaver(), model=m
        )

    def test_image_only_upload_roundtrip_and_cross_conversation(self):
        settings = Settings(
            os.environ["BOOKFINDER_TEST_DSN"],
            "placeholder",
            storage_root=Path(self.temp.name),
        )
        app = create_app(settings, graph_factory=lambda *args: Mock(), books_override=self.books)
        with (
            TestClient(app, backend_options={"loop_factory": asyncio.SelectorEventLoop}) as client,
        ):
            headers = {"Authorization": "Bearer test-secret"}
            cid = client.post("/api/conversations", headers=headers).json()["id"]
            url = f"/api/conversations/{cid}"
            image = client.post(url + "/images", content=png(), headers=headers)
            self.assertEqual(image.status_code, 200)
            # 真实图片预览用 Object URL；页面 CSP 必须允许 blob:，不能只允许已上传图片。
            self.assertIn(
                "img-src 'self' data: blob:", client.get("/").headers["content-security-policy"]
            )
            mid = image.json()["id"]
            self.repo.pause(cid, True)
            body = {"external_id": str(uuid4()), "media_ids": [mid]}
            self.assertEqual(
                client.post(url + "/messages", json=body, headers=headers).status_code, 200
            )
            self.assertEqual(self.repo.history(cid)[0]["media_ids"], [mid])
            content = client.get(url + "/images/" + mid, headers=headers)
            self.assertEqual(content.headers["content-type"], "image/jpeg")
            self.assertNotIn("exif", Image.open(io.BytesIO(content.content)).info)
            other = client.post("/api/conversations", headers=headers).json()["id"]
            foreign = f"/api/conversations/{other}"
            self.assertEqual(
                client.get(foreign + "/images/" + mid, headers=headers).status_code, 404
            )
            self.assertEqual(
                client.post(foreign + "/messages", json=body, headers=headers).status_code, 400
            )
            self.assertEqual(
                client.post(url + "/images", content=b"<svg></svg>", headers=headers).status_code,
                400,
            )
            self.assertEqual(
                client.post(
                    url + "/images", content=b"x" * (MAX_UPLOAD + 1), headers=headers
                ).status_code,
                413,
            )
            self.assertEqual(
                client.post(
                    url + "/messages",
                    json={"external_id": str(uuid4()), "content": " "},
                    headers=headers,
                ).status_code,
                422,
            )

    def test_screenshot_sized_upload_is_normalized_and_retrievable(self):
        # 随机像素 PNG 接近截图大小，避免小样本掩盖几十 KB 的入口限额。
        image = Image.frombytes("RGB", (480, 360), os.urandom(480 * 360 * 3))
        buffer = io.BytesIO()
        image.save(buffer, "PNG")
        image.close()
        data = buffer.getvalue()
        self.assertGreater(len(data), 512 * 1024 - 8192)
        app = create_app(
            self.settings, graph_factory=lambda *args: Mock(), books_override=self.books
        )
        with (
            TestClient(app, backend_options={"loop_factory": asyncio.SelectorEventLoop}) as client,
        ):
            cid = client.post("/api/conversations").json()["id"]
            url = f"/api/conversations/{cid}/images"
            response = client.post(url, content=data, headers={"Content-Type": "image/png"})
            self.assertEqual(response.status_code, 200)
            saved = client.get(url + "/" + response.json()["id"])
            self.assertEqual(saved.status_code, 200)
            with Image.open(io.BytesIO(saved.content)) as normalized:
                self.assertEqual(normalized.size, (480, 360))

    def test_uploaded_images_are_in_model_request_but_not_checkpoints_and_can_be_recalled(self):
        async def scenario():
            saved = self.media.save(self.cid, png())
            self.repo.receive(self.cid, "first", "看这张封面", media_ids=[saved["id"]])
            self.repo.receive(self.cid, "followup", "请先看图，不要搜索")
            m = model(AIMessage(content="亲，您要哪一版呀？"))
            saver = InMemorySaver()
            graph = self.graph(m, saver)
            config = {"configurable": {"thread_id": str(self.cid)}}
            await graph.ainvoke(
                {"messages": []}, config, context=RunContext.create(self.cid, "one", self.settings)
            )
            self.assertTrue(any("data:image/jpeg;base64," in str(x.content) for x in m._seen[-1]))
            state = await graph.aget_state(config)
            self.assertNotIn("data:image", str(state.values))
            self.assertIn(saved["id"], str(state.values))
            self.repo.receive(self.cid, "second", "再看一下刚才那张图")
            m._answers = [
                tool_call("view_images", {"image_ids": [saved["id"]]}, "recall"),
                AIMessage(content="亲，看到了。"),
            ]
            await graph.ainvoke(
                {"messages": []}, config, context=RunContext.create(self.cid, "two", self.settings)
            )
            self.assertTrue(any("data:image/jpeg;base64," in str(x.content) for x in m._seen[-1]))
            self.assertNotIn("data:image", str((await graph.aget_state(config)).values))
            self.assertNotIn("base64", (Path(self.temp.name) / "logs/events.jsonl").read_text())

        self.run_async(scenario())

    def test_concurrent_uploads_reuse_content_and_quota_prevents_disk_writes(self):
        import hashlib

        with ThreadPoolExecutor(2) as executor:
            rows = list(executor.map(lambda _: self.media.save(self.cid, png()), range(2)))
        self.assertEqual(rows[0]["id"], rows[1]["id"])
        row, _ = self.media.get(self.cid, rows[0]["id"])
        self.repo.query(
            "INSERT INTO agent.media(id,conversation_id,kind,sha256,width,height,size_bytes) "
            "SELECT md5(%s||n::text)::uuid,%s,'upload',%s,1,1,1 FROM generate_series(1,99) AS n",
            (str(self.cid), self.cid, row["sha256"]),
        )
        image = Image.new("RGB", (10, 10), "red")
        buffer = io.BytesIO()
        image.save(buffer, "PNG")
        image.close()
        data = buffer.getvalue()
        digest = hashlib.sha256(self.media.normalize(data)[0]).hexdigest()
        with self.assertRaises(MediaError):
            self.media.save(self.cid, data)
        self.assertFalse(self.media.path(digest).exists())
        self.assertEqual(self.media.save(self.cid, png())["id"], rows[0]["id"])

    @unittest.skipUnless(os.getenv("BOOKFINDER_LIVE_VISION") == "1", "需显式启用真实视觉模型验收")
    def test_live_deepseek_reads_uploaded_image(self):
        async def scenario():
            image = Image.new("RGB", (480, 180), "white")
            ImageDraw.Draw(image).text((35, 50), "BOOK 4827", font_size=48, fill="black")
            buffer = io.BytesIO()
            image.save(buffer, "PNG")
            image.close()
            saved = self.media.save(self.cid, buffer.getvalue())
            self.repo.receive(
                self.cid,
                "one",
                "这是图片输入验收，请只读出图片文字，不搜索、不准备文件。",
                media_ids=[saved["id"]],
            )
            settings = replace(self.settings, api_key=os.environ["API_KEY_DEEPSEEK"])
            async with httpx.AsyncClient(timeout=60) as client:
                graph = build_harness(
                    settings,
                    self.repo,
                    self.books,
                    self.logs,
                    InMemorySaver(),
                    model=build_model(settings, http_async_client=client),
                )
                service = AgentService(graph, self.repo, self.logs, settings)
                await service.run(self.cid)
                replies = self.repo.replies(self.cid)
                self.assertTrue(replies, self.logs.recent(str(self.cid)))
                self.assertIn("BOOK", replies[0]["content"])
                self.assertIn("4827", replies[0]["content"])
                snapshot = await graph.aget_state({"configurable": {"thread_id": str(self.cid)}})
                self.assertNotIn("data:image", str(snapshot.values))
                proof = {
                    "model": settings.model,
                    "self_generated_image": True,
                    "recognized_text": "BOOK 4827",
                    "checkpoint_contains_base64": False,
                    "ordinary_text_reply": True,
                }
                output = Path("var/runs/agent-media/live-input.json")
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(
                    json.dumps(proof, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )

        self.run_async(scenario())
