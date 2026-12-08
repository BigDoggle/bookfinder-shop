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
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from PIL import Image, ImageDraw
from psycopg.types.json import Jsonb
from test_agent import model, tool_call
from test_repository import PostgresTestCase

from bookfinder_shop.agent.harness import RunContext, build_harness, build_model
from bookfinder_shop.agent.media import MAX_UPLOAD, MediaError, MediaStore
from bookfinder_shop.agent.repository import AgentRepository
from bookfinder_shop.agent.service import AgentService
from bookfinder_shop.agent.settings import Settings
from bookfinder_shop.agent.telemetry import Telemetry
from bookfinder_shop.agent.web import create_app
from bookfinder_shop.books.matching import match_book
from bookfinder_shop.books.models import (
    BookMetadata,
    Candidate,
    PrepareResult,
    SearchHit,
    SearchResult,
    SourceRef,
)
from bookfinder_shop.books.storage import FileStore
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
            "TRUNCATE agent.xianyu_payment_allocations,agent.xianyu_orders,agent.checkouts, "
            "agent.outbox,agent.inbox,agent.media,agent.items,agent.conversations"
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
        self.books = BookTools(None, self.repository, FileStore(self.settings.storage_root))

    def run_async(self, operation):
        import asyncio

        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            return runner.run(operation)

    def graph(self, m, saver=None):
        return build_harness(
            self.settings, self.repo, self.books, self.logs, saver or InMemorySaver(), model=m
        )

    def fixture(self):
        import hashlib

        pages = []
        for text in (
            "SCANNING NOTE - NOT A COVER",
            "INTENTIONALLY BLANK",
            "CALCULUS - EIGHTH EDITION - VOLUME I",
        ):
            image = Image.new("RGB", (480, 640), "white")
            ImageDraw.Draw(image).text((25, 80), text, fill="black", font_size=17)
            pages.append(image)
        stream = io.BytesIO()
        pages[0].save(stream, "PDF", save_all=True, append_images=pages[1:])
        for image in pages:
            image.close()
        data = stream.getvalue()
        digest = hashlib.sha256(data).hexdigest()
        fid = uuid4()
        path = self.books.storage.asset_path(digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        meta = BookMetadata(title="Calculus", edition="8", volumes=("上册",), format="pdf")
        candidate = Candidate(
            metadata=meta, source=SourceRef(provider="self", adapter="test", record_id="4827")
        )
        candidate_id = str(uuid4())
        item = self.repo.save_search(
            self.cid,
            str(uuid4()),
            meta.model_dump(mode="json"),
            [
                {
                    "id": candidate_id,
                    "candidate": candidate.model_dump(mode="json"),
                    "match": match_book(meta, meta).model_dump(mode="json"),
                }
            ],
        )
        self.repo.select(
            self.cid,
            item["id"],
            1,
            {
                "candidate_id": candidate_id,
                "file_id": str(fid),
                "expected": meta.model_dump(mode="json"),
            },
        )
        with self.pool.connection() as conn:
            conn.execute(
                """INSERT INTO bookfinder.file_assets
                (id,sha256,size_bytes,format,storage_status,book_metadata,review_status,review,source_provenance)
                VALUES (%s,%s,%s,'pdf','AVAILABLE',%s,'PENDING',%s,%s)""",
                (
                    fid,
                    digest,
                    len(data),
                    Jsonb(meta.model_dump(mode="json")),
                    Jsonb({}),
                    Jsonb({"kind": "self_generated"}),
                ),
            )
        return item, candidate_id, fid

    def test_image_only_upload_roundtrip_authentication_and_cross_conversation(self):
        settings = Settings(
            os.environ["BOOKFINDER_TEST_DSN"],
            "placeholder",
            storage_root=Path(self.temp.name),
            console_token="test-secret",
        )
        app = create_app(settings, graph_factory=lambda *args: Mock(), books_override=self.books)
        with (
            patch.dict(os.environ, {"BOOKFINDER_BDPAN_ENABLED": "0"}),
            TestClient(app, backend_options={"loop_factory": asyncio.SelectorEventLoop}) as client,
        ):
            headers = {"Authorization": "Bearer test-secret"}
            cid = client.post("/api/conversations", headers=headers).json()["id"]
            url = f"/api/conversations/{cid}"
            self.assertEqual(client.post(url + "/images", content=png()).status_code, 401)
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
            self.assertEqual(client.get(url + "/images/" + mid).status_code, 401)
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
            patch.dict(os.environ, {"BOOKFINDER_BDPAN_ENABLED": "0"}),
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

    def test_pdf_page_selection_is_real_cached_and_not_content_approval(self):
        async def scenario():
            item, candidate_id, fid = self.fixture()
            self.repo.receive(self.cid, "first", "帮我确认这本书的封面")

            def inspect(pages):
                return tool_call(
                    "inspect_book_pages",
                    {
                        "item_id": str(item["id"]),
                        "candidate_id": candidate_id,
                        "revision": 1,
                        "pages": pages,
                    },
                    "inspect-" + str(pages),
                )

            def choose(messages):
                response = json.loads(
                    next(
                        x.content
                        for x in reversed(messages)
                        if isinstance(x, ToolMessage) and x.name == "inspect_book_pages"
                    )
                )
                cover = next(x for x in response["images"] if x["binding"]["page"] == 3)
                return tool_call(
                    "CustomerReply",
                    {
                        "text": "亲，您看是这本第八版上册吗？",
                        "presentations": [
                            {
                                "item_id": str(item["id"]),
                                "revision": 1,
                                "candidate_id": candidate_id,
                                "image_ids": [cover["id"]],
                            }
                        ],
                    },
                    "reply",
                )

            m = model(inspect([1]), inspect([2, 3]), choose)
            service = AgentService(self.graph(m), self.repo, self.books, self.logs, self.settings)
            await service.run(self.cid)
            self.assertTrue(self.repo.replies(self.cid), self.logs.recent(str(self.cid)))
            reply = self.repo.replies(self.cid)[0]
            self.assertEqual(reply["content"], "亲，您看是这本第八版上册吗？")
            self.assertEqual(reply["images"][0]["binding"]["page"], 3)
            self.assertEqual(len(reply["candidates"]), 1)
            self.assertEqual(self.repository.get_asset(fid)["review_status"], "PENDING")
            binding = {"item_id": str(item["id"]), "revision": 1, "candidate_id": candidate_id}
            with patch("bookfinder_shop.agent.media.subprocess.run") as render:
                render.return_value.returncode = 0
                render.return_value.stdout = b"3\n"
                again = self.media.pdf_pages(
                    self.cid, self.books, self.repository.get_asset(fid), [3], binding
                )
                self.assertTrue(render.called)
                self.assertTrue(all(len(call.args[0]) == 4 for call in render.call_args_list))
                self.assertEqual(again[0]["id"], reply["images"][0]["id"])
            with self.assertRaises(MediaError):
                self.media.pdf_pages(
                    self.cid, self.books, self.repository.get_asset(fid), [7], binding
                )
            self.assertEqual(
                [x["images"][0]["binding"]["page"] for x in self.repo.replies(self.cid)], [3]
            )
            with (
                patch.object(self.media, "page_count", return_value=30),
                patch.object(self.media, "viewed_pages", return_value=set(range(1, 13))),
                self.assertRaises(MediaError) as caught,
            ):
                self.media.pdf_pages(
                    self.cid, self.books, self.repository.get_asset(fid), [13], binding
                )
            self.assertIn("12", str(caught.exception))

        self.run_async(scenario())

    def test_plain_reply_never_automatically_attaches_old_candidates(self):
        async def scenario():
            self.fixture()
            self.repo.receive(self.cid, "first", "在吗")
            service = AgentService(
                self.graph(model(AIMessage(content="在的亲。"))),
                self.repo,
                self.books,
                self.logs,
                self.settings,
            )
            await service.run(self.cid)
            reply = self.repo.replies(self.cid)[0]
            self.assertEqual(reply["candidates"], [])
            self.assertEqual(reply["images"], [])

        self.run_async(scenario())

    def test_institution_and_volume_update_filter_old_editions_and_workbooks(self):
        async def scenario():
            query = BookMetadata(title="高等数学", institution="同济大学", edition="第八版")
            raw = [
                BookMetadata(
                    title=title,
                    authors=("同济大学数学科学学院 编",),
                    edition=edition,
                    volumes=(volume,),
                )
                for title, edition, volume in (
                    ("高等数学", "八", "上册"),
                    ("高等数学", "八", "下册"),
                    ("高等数学", "七", "上册"),
                    ("高等数学习题全解指导", "八", "上册"),
                )
            ]
            candidates = [
                Candidate(
                    metadata=x, source=SourceRef(provider="test", adapter="test", record_id=str(n))
                )
                for n, x in enumerate(raw)
            ]
            self.books.search_books = AsyncMock(
                return_value=SearchResult(
                    candidates=tuple(
                        SearchHit(candidate=x, match=match_book(x.metadata, query))
                        for x in candidates
                    ),
                    sources=(),
                )
            )
            self.repo.receive(self.cid, "first", "找同济大学第八版高等数学")
            m = model(
                tool_call("search_books", {"query": query.model_dump(mode="json")}),
                AIMessage(content="亲，要上册还是下册呀？"),
            )
            graph = self.graph(m)
            config = {"configurable": {"thread_id": str(self.cid)}}
            await graph.ainvoke(
                {"messages": []}, config, context=RunContext.create(self.cid, "one", self.settings)
            )
            response = json.loads(
                next(
                    x.content
                    for x in m._seen[-1]
                    if isinstance(x, ToolMessage) and x.name == "search_books"
                )
            )
            self.assertEqual(len(response["item"]["candidates"]), 2)
            item = self.repo.items(self.cid)[0]
            self.repo.receive(self.cid, "second", "要上册")
            updated = query.model_copy(update={"volumes": ("上册",)})
            m._answers = [
                tool_call(
                    "update_book_request",
                    {
                        "item_id": str(item["id"]),
                        "revision": 1,
                        "query": updated.model_dump(mode="json"),
                    },
                    "update",
                ),
                AIMessage(content="好的，按上册找。"),
            ]
            await graph.ainvoke(
                {"messages": []}, config, context=RunContext.create(self.cid, "two", self.settings)
            )
            current = self.repo.items(self.cid)[0]
            self.assertEqual(current["revision"], 2)
            self.assertEqual(current["expected"]["volumes"], ["上册"])
            response = json.loads(
                next(
                    x.content
                    for x in reversed(m._seen[-1])
                    if isinstance(x, ToolMessage) and x.name == "update_book_request"
                )
            )
            self.assertEqual(len(response["item"]["candidates"]), 1)
            self.books.search_books.assert_awaited_once()

        self.run_async(scenario())

    def test_natural_confirmation_uses_actual_display_not_raw_candidate_count(self):
        async def scenario():
            item, candidate_id, _ = self.fixture()
            # 原始列表中有多个条目，但只实际展示一本，用户的自然确认应可关联。
            entries = item["candidates"] + [dict(item["candidates"][0], id=str(uuid4()))]
            self.repo.query(
                "UPDATE agent.items SET candidates=%s WHERE id=%s", (Jsonb(entries), item["id"])
            )
            first = self.repo.receive(self.cid, "first", "找这本书")["seq"]
            self.repo.finish(
                self.cid, first, "亲，您看是这本上册吗？", [f"{item['id']}:1:{candidate_id}"]
            )
            seq = self.repo.receive(self.cid, "confirm", "对，就是这本")["seq"]
            self.books.prepare_book = Mock(return_value=PrepareResult(file_id=uuid4()))
            m = model(
                tool_call(
                    "prepare_book",
                    {
                        "item_id": str(item["id"]),
                        "revision": 1,
                        "candidate_id": candidate_id,
                        "confirmation_seq": seq,
                    },
                ),
                AIMessage(content="好的亲。"),
            )
            await self.graph(m).ainvoke(
                {"messages": []},
                {"configurable": {"thread_id": str(self.cid)}},
                context=RunContext.create(self.cid, "one", self.settings),
            )
            self.books.prepare_book.assert_called_once()
            self.assertEqual(
                self.repo.item(self.cid, item["id"])["confirmed"]["candidates"][candidate_id], seq
            )

        self.run_async(scenario())

    def test_images_cannot_be_forged_as_candidate_cover(self):
        item, candidate_id, _ = self.fixture()
        upload = self.media.save(self.cid, png())
        service = AgentService(None, self.repo, self.books, self.logs, self.settings)
        data = {
            "text": "亲，您看是这本吗？",
            "presentations": [
                {
                    "item_id": str(item["id"]),
                    "revision": 1,
                    "candidate_id": candidate_id,
                    "image_ids": [upload["id"]],
                }
            ],
        }
        with self.assertRaises(ValueError):
            service.resolve_reply(self.cid, {"structured_response": data, "messages": []})

    def test_invalid_reply_is_corrected_once_without_sending_internal_protocol(self):
        async def scenario():
            item, candidate_id, _ = self.fixture()
            self.repo.receive(self.cid, "one", "核对这个版本")
            bad = tool_call(
                "CustomerReply",
                {
                    "text": "不应发送这句话",
                    "presentations": [
                        {
                            "item_id": str(item["id"]),
                            "revision": 99,
                            "candidate_id": candidate_id,
                        }
                    ],
                },
                "bad-reply",
            )
            m = model(bad, AIMessage(content="亲，我再核对下版本。"))
            service = AgentService(self.graph(m), self.repo, self.books, self.logs, self.settings)
            await service.run(self.cid)
            replies = self.repo.replies(self.cid)
            self.assertEqual([x["content"] for x in replies], ["亲，我再核对下版本。"])
            self.assertEqual(len(m._seen), 2)
            self.assertEqual(
                sum(
                    x["event"] == "reply.validation_rejected"
                    for x in self.logs.recent(str(self.cid))
                ),
                1,
            )
            self.assertNotIn("CustomerReply", json.dumps(replies, default=str))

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

    def test_reply_rejects_unviewed_pages_and_stale_or_rejected_sources(self):
        item, candidate_id, fid = self.fixture()
        binding = {"item_id": str(item["id"]), "candidate_id": candidate_id, "revision": 1}
        images = self.media.pdf_pages(
            self.cid, self.books, self.repository.get_asset(fid), [3], binding
        )
        data = {
            "text": "亲，您看是这本吗？",
            "presentations": [{**binding, "image_ids": [images[0]["id"]]}],
        }
        service = AgentService(None, self.repo, self.books, self.logs, self.settings)
        result = {"structured_response": data, "messages": []}
        with self.assertRaises(ValueError):
            service.resolve_reply(self.cid, result)
        result["messages"] = [
            ToolMessage(
                content=json.dumps({"images": images}),
                tool_call_id="inspect",
                name="inspect_book_pages",
            )
        ]
        self.assertEqual(service.resolve_reply(self.cid, result)[2][0]["binding"]["page"], 3)
        self.repo.query("UPDATE agent.items SET revision=2 WHERE id=%s", (item["id"],))
        with self.assertRaises(ValueError):
            service.resolve_reply(self.cid, result)
        self.repo.query("UPDATE agent.items SET revision=1 WHERE id=%s", (item["id"],))
        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE bookfinder.file_assets SET review_status='REJECTED' WHERE id=%s", (fid,)
            )
        with self.assertRaises(ValueError):
            service.resolve_reply(self.cid, result)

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
                service = AgentService(graph, self.repo, self.books, self.logs, settings)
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

    @unittest.skipUnless(os.getenv("BOOKFINDER_LIVE_VISION") == "1", "需显式启用真实视觉模型验收")
    def test_live_deepseek_selects_cover_after_scanning_note_and_blank_page(self):
        async def scenario():
            item, _, fid = self.fixture()
            self.repo.receive(
                self.cid,
                "one",
                "这是本地功能验收：请查看当前已关联且完整的PDF页面，选出真正的封面发给我确认。不要搜索、不要准备新文件，也不要批准验收。",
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
                service = AgentService(graph, self.repo, self.books, self.logs, settings)
                await service.run(self.cid)
                replies = self.repo.replies(self.cid)
                self.assertTrue(replies, self.logs.recent(str(self.cid)))
                self.assertEqual(len(replies[0]["images"]), 1)
                self.assertEqual(replies[0]["images"][0]["binding"]["page"], 3)
                self.assertEqual(self.repository.get_asset(fid)["review_status"], "PENDING")
                proof = {
                    "model": settings.model,
                    "self_generated_pdf": True,
                    "selected_page": 3,
                    "actual_rendering": True,
                    "plain_reply": True,
                    "candidate_bound": replies[0]["candidates"][0].startswith(str(item["id"])),
                    "content_review_unchanged": True,
                }
                output = Path("var/runs/agent-media/live-vision.json")
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(
                    json.dumps(proof, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                media = MediaStore(settings.storage_root, self.repo)
                _, path = media.get(self.cid, replies[0]["images"][0]["id"])
                (output.parent / "selected-cover.jpg").write_bytes(path.read_bytes())

        self.run_async(scenario())
