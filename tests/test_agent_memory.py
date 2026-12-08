"""离线验证完整输入预算、摘要验收和恢复；不登录平台、不调用真实模型。"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
from langchain_core.exceptions import ContextOverflowError
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from test_agent import model

from bookfinder_shop.agent.context import RunContext
from bookfinder_shop.agent.harness import build_harness, build_model
from bookfinder_shop.agent.memory import BudgetedSummary
from bookfinder_shop.agent.replies import CustomerReply
from bookfinder_shop.agent.settings import Settings
from bookfinder_shop.agent.telemetry import Telemetry, sanitize


class MemoryBackend:
    def __init__(self):
        self.files = {}
        self.writes = []

    async def adownload_files(self, paths):
        return [
            SimpleNamespace(
                content=self.files.get(p, "").encode() if p in self.files else None, error=None
            )
            for p in paths
        ]

    async def awrite(self, path, content):
        self.files[path] = content
        self.writes.append(path)
        return SimpleNamespace(error=None)

    async def aedit(self, path, old, new):
        self.files[path] = self.files[path].replace(old, new)
        self.writes.append(path)
        return SimpleNamespace(error=None)


class MemoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_plain_reply_uses_auto_and_preserves_structured_reply_validation(self):
        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "id": "test-plain-reply",
                    "object": "chat.completion",
                    "model": "deepseek-flash",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "之前记录的是第四版。"},
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            m = build_model(Settings("unused", "test-placeholder"), http_async_client=client)
            response = await m.bind_tools([CustomerReply], tool_choice="required").ainvoke(
                [HumanMessage(content="之前记录的是第几版？")]
            )
            self.assertEqual(requests[-1]["tool_choice"], "auto")
            self.assertEqual(response.additional_kwargs["reply_transport"], "plain_text")
            reply = CustomerReply.model_validate(response.tool_calls[0]["args"])
            self.assertEqual(reply.text, "之前记录的是第四版。")
            self.assertTrue(reply.send)
            self.assertEqual(reply.presentations, [])
            self.assertEqual(response.usage_metadata["total_tokens"], 30)
            summary = await m.ainvoke([HumanMessage(content="生成内部摘要")])
            self.assertEqual(summary.text, "之前记录的是第四版。")
            self.assertFalse(summary.tool_calls)

    async def test_reply_adapter_keeps_explicit_silence_and_rejects_truncated_text(self):
        responses = [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "silent",
                            "type": "function",
                            "function": {
                                "name": "CustomerReply",
                                "arguments": '{"send":false,"text":""}',
                            },
                        }
                    ],
                },
            },
            {"finish_reason": "length", "message": {"role": "assistant", "content": "不完整"}},
        ]

        def respond(request):
            return httpx.Response(
                200,
                json={
                    "id": "test-reply",
                    "object": "chat.completion",
                    "model": "deepseek-flash",
                    "choices": [{"index": 0, **responses.pop(0)}],
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            m = build_model(Settings("unused", "test-placeholder"), http_async_client=client)
            bound = m.bind_tools([CustomerReply], tool_choice="required")
            silence = await bound.ainvoke([HumanMessage(content="谢谢")])
            self.assertEqual(silence.tool_calls[0]["id"], "silent")
            self.assertFalse(CustomerReply.model_validate(silence.tool_calls[0]["args"]).send)
            truncated = await bound.ainvoke([HumanMessage(content="继续")])
            self.assertFalse(truncated.tool_calls)
            self.assertNotIn("reply_transport", truncated.additional_kwargs)

    def setup_memory(self, answers, *, limit=12000, backend=None):
        m = model(*answers)
        m.profile = {"max_input_tokens": limit}
        m.max_tokens = 2048
        mw = BudgetedSummary(m, backend=backend or MemoryBackend())
        mw.telemetry = Mock()
        return mw

    def request(self, mw, messages, *, cid="one", system="客服规则 " * 800):
        return ModelRequest(
            model=mw.model,
            messages=messages,
            system_message=SystemMessage(content=system),
            tools=[],
            state={"messages": messages},
            runtime=SimpleNamespace(context=RunContext(cid, "run-" + cid, "test")),
        )

    def history(self, label="old"):
        return [
            HumanMessage(content=f"历史要求 {label}，第四版扫描 PDF。" * 5000, id="old-" + label),
            AIMessage(content="已经记录要求。", id="ack-" + label),
            HumanMessage(content="请继续核对。", id="latest-" + label),
        ]

    def handler(self, seen):
        async def invoke(request):
            seen.append(request)
            return ModelResponse(result=[AIMessage(content="ok")])

        return invoke

    def events(self, mw, name):
        return [c.kwargs for c in mw.telemetry.emit.call_args_list if c.args[0] == name]

    async def test_full_budget_archive_and_bounded_summary_input(self):
        mw = self.setup_memory([AIMessage(content="用户要第四版扫描 PDF，待核对。")])
        messages = self.history()
        seen = []
        request = self.request(mw, messages)
        response = await mw.awrap_model_call(request, self.handler(seen))
        self.assertIsInstance(response, ExtendedModelResponse)
        self.assertIn("_summarization_event", response.command.update)
        self.assertEqual(len(seen), 1)
        final = seen[0]
        self.assertLessEqual(
            mw._count_tokens(final.messages, final.system_message, final.tools),
            mw._input_budget(final),
        )
        self.assertIn("latest-old", [m.id for m in final.messages])
        self.assertIn(messages[0].text, next(iter(mw._backend.files.values())))
        self.assertLess(mw._text_size(mw.model._seen[0][0].text), 12000 - 1600)
        self.assertTrue(self.events(mw, "memory.summary_started")[0]["sampled"])
        self.assertIsNone(mw._budget)  # 调用结束不污染共享实例。

    async def test_previous_api_usage_does_not_change_component_counting(self):
        mw = self.setup_memory([AIMessage(content="旧要求已归档，按第四版继续。")])
        messages = self.history()
        messages.insert(
            -1,
            AIMessage(
                content="上一轮已记录。",
                id="previous-api",
                usage_metadata={"input_tokens": 40000, "output_tokens": 10, "total_tokens": 40010},
            ),
        )
        plain = messages[-2].model_copy(update={"usage_metadata": None})
        self.assertEqual(
            mw._count_tokens([messages[-2]], None, []), mw._count_tokens([plain], None, [])
        )
        seen = []
        await mw.awrap_model_call(self.request(mw, messages), self.handler(seen))
        self.assertEqual(len(seen), 1)

    async def test_deepseek_receives_effective_max_tokens_on_summary_binding(self):
        sent = []

        async def respond(request):
            sent.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "id": "offline",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "test",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "ok"},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            m = build_model(Settings("unused", "placeholder"), http_async_client=client)
            await m.bind(max_tokens=128).ainvoke([HumanMessage(content="test")])
            await m.ainvoke([HumanMessage(content="test")])
        self.assertEqual([r["max_tokens"] for r in sent], [128, 2048])
        self.assertTrue(all("max_completion_tokens" not in r for r in sent))

    async def test_truncated_summary_retried_once_without_duplicate_archive(self):
        mw = self.setup_memory(
            [
                AIMessage(content="不完整摘要", response_metadata={"finish_reason": "length"}),
                AIMessage(content="用户要第四版，尚未确认。"),
            ]
        )
        seen = []
        response = await mw.awrap_model_call(self.request(mw, self.history()), self.handler(seen))
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(mw.model._seen), 2)
        self.assertEqual(len(mw._backend.writes), 1)
        self.assertEqual(self.events(mw, "memory.summary_rejected")[0]["reason"], "truncated")
        self.assertIn(
            "尚未确认", response.command.update["_summarization_event"]["summary_message"].text
        )

    async def test_oversized_summary_not_silently_sliced(self):
        mw = self.setup_memory(
            [
                AIMessage(content="错误的大摘要 " * 3000),
                AIMessage(content="用户要扫描 PDF。"),
            ]
        )
        await mw.awrap_model_call(self.request(mw, self.history()), self.handler([]))
        self.assertEqual(self.events(mw, "memory.summary_rejected")[0]["reason"], "over_budget")
        self.assertEqual(len(mw.model._seen), 2)

    async def test_invalid_twice_stops_before_foreground_model(self):
        mw = self.setup_memory([AIMessage(content=""), AIMessage(content="")])
        handler = AsyncMock()
        with self.assertRaisesRegex(ContextOverflowError, "RECOVERY_EXHAUSTED"):
            await mw.awrap_model_call(self.request(mw, self.history()), handler)
        handler.assert_not_called()
        self.assertEqual(len(mw.model._seen), 2)
        self.assertEqual(len(self.events(mw, "memory.failed")), 1)

    async def test_archive_failure_prevents_summary_generation(self):
        backend = MemoryBackend()
        backend.awrite = AsyncMock(return_value=SimpleNamespace(error="unavailable"))
        mw = self.setup_memory([AIMessage(content="不会被调用")], backend=backend)
        with self.assertRaisesRegex(RuntimeError, "HISTORY_ARCHIVE_FAILED"):
            await mw.awrap_model_call(self.request(mw, self.history()), self.handler([]))
        self.assertFalse(mw.model._seen)

    async def test_long_current_input_and_tools_offloaded_and_checkpointed(self):
        mw = self.setup_memory([])
        long = "LONG-INPUT-完整用户要求\n" * 3000
        messages = [
            HumanMessage(content=long, id="input"),
            AIMessage(
                content="", id="call", tool_calls=[{"name": "search_books", "args": {}, "id": "t"}]
            ),
            ToolMessage(content="RESULT-原始书目\n" * 3000, id="result", tool_call_id="t"),
        ]
        seen = []
        response = await mw.awrap_model_call(self.request(mw, messages), self.handler(seen))
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(mw._backend.files), 2)
        self.assertIn(long, mw._backend.files.values())
        self.assertTrue(any("/context_inputs/" in m.text for m in seen[0].messages))
        self.assertEqual({m.id for m in response.command.update["messages"]}, {"input", "result"})
        self.assertFalse(mw.model._seen)

    async def test_pending_batch_is_not_summarized(self):
        mw = self.setup_memory([AIMessage(content="历史只记第四版。")])
        messages = self.history()[:-1] + [
            HumanMessage(content="改成第五版", id="new-1", additional_kwargs={"input_batch": 8}),
            HumanMessage(content="要下册", id="new-2", additional_kwargs={"input_batch": 8}),
        ]
        seen = []
        await mw.awrap_model_call(self.request(mw, messages), self.handler(seen))
        self.assertTrue({"new-1", "new-2"} <= {m.id for m in seen[0].messages})
        self.assertNotIn("改成第五版", mw.model._seen[0][0].text)

    async def test_fixed_envelope_too_large_never_calls_model(self):
        mw = self.setup_memory([])
        with self.assertRaisesRegex(ContextOverflowError, "FIXED_CONTEXT"):
            await mw.awrap_model_call(
                self.request(mw, [HumanMessage(content="hello")], system="X" * 60000),
                self.handler([]),
            )
        self.assertFalse(mw.model._seen)

    async def test_provider_overflow_uses_same_single_recovery_allowance(self):
        mw = self.setup_memory([AIMessage(content="用户此前只要求扫描 PDF。")])
        messages = [
            HumanMessage(content="先按第四版扫描 PDF 找，作者尚未确定。" * 50, id="old"),
            AIMessage(content="收到。", id="ack"),
            HumanMessage(content="继续。", id="new"),
        ]
        attempts = 0

        async def provider(request):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ContextOverflowError("provider context length exceeded")
            return ModelResponse(result=[AIMessage(content="ok")])

        response = await mw.awrap_model_call(self.request(mw, messages), provider)
        self.assertEqual(attempts, 2)
        self.assertIn("_summarization_event", response.command.update)
        self.assertEqual(len(self.events(mw, "memory.recovery")), 1)

    async def test_provider_overflow_after_summary_repair_does_not_retry_again(self):
        mw = self.setup_memory(
            [
                AIMessage(content="", response_metadata={"finish_reason": "length"}),
                AIMessage(content="用户要第四版。"),
            ]
        )
        handler = AsyncMock(side_effect=ContextOverflowError("provider context length exceeded"))
        with self.assertRaises(ContextOverflowError):
            await mw.awrap_model_call(self.request(mw, self.history()), handler)
        self.assertEqual(handler.await_count, 1)
        self.assertEqual(len(mw.model._seen), 2)
        self.assertEqual(len(self.events(mw, "memory.recovery")), 1)

    async def test_memory_counts_survive_redaction_but_secret_strings_do_not(self):
        metrics = sanitize(
            {
                "summary_tokens": 77,
                "tool_schema_tokens": 99,
                "before_tokens": 200,
                "after_tokens": 100,
                "summary_tokens_secret": "private",
                "api_key": "private",
            }
        )
        self.assertEqual(metrics["summary_tokens"], 77)
        self.assertEqual(metrics["tool_schema_tokens"], 99)
        self.assertEqual(metrics["before_tokens"], 200)
        self.assertNotIn("private", str(metrics))
        self.assertEqual(sanitize({"summary_tokens": "private"})["summary_tokens"], "[redacted]")

    async def test_concurrent_requests_do_not_share_budget_or_archive(self):
        def summary(messages):
            text = messages[0].text
            return AIMessage(
                content="只保留 alpha 的要求" if "alpha" in text else "只保留 beta 的要求"
            )

        mw = self.setup_memory([summary, summary])
        seen_a, seen_b = [], []
        a, b = await asyncio.gather(
            mw.awrap_model_call(
                self.request(mw, self.history("alpha"), cid="a"), self.handler(seen_a)
            ),
            mw.awrap_model_call(
                self.request(mw, self.history("beta"), cid="b", system="short"),
                self.handler(seen_b),
            ),
        )
        event_a, event_b = (r.command.update["_summarization_event"] for r in (a, b))
        self.assertNotEqual(event_a["file_path"], event_b["file_path"])
        self.assertNotIn("beta", event_a["summary_message"].text)
        self.assertNotIn("alpha", event_b["summary_message"].text)
        self.assertIsNone(mw._budget)

    async def test_real_graph_checkpoints_archive_and_recovers_next_turn(self):
        # 真实工具 schema、StateBackend 和官方检查点；只替换模型与业务存储。
        repo = Mock()
        repo.conversation.return_value = {"channel": "console", "paused": False, "processed_seq": 0}
        repo.items.return_value = []
        repo.query.return_value = []
        repo.pending.return_value = []
        repo.latest.return_value = 0

        def answer(messages):
            if any("Context Extraction Assistant" in m.text for m in messages):
                return AIMessage(content="用户找第四版扫描 PDF，尚未确认。")
            return AIMessage(content="好的，按第四版核对。")

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings("unused", "placeholder", input_tokens=12000, storage_root=Path(tmp))
            logs = Telemetry(Path(tmp) / "logs")
            try:
                m = model(*([answer] * 12))
                saver = InMemorySaver()
                graph = build_harness(settings, repo, Mock(), logs, saver, model=m)
                config = {"configurable": {"thread_id": "isolated-offline-memory"}}
                await graph.ainvoke(
                    {"messages": self.history()},
                    config,
                    context=RunContext.create("offline", "first", settings),
                )
                first = (await graph.aget_state(config)).values
                self.assertIn("_summarization_event", first)
                self.assertTrue(any(p.startswith("/conversation_history/") for p in first["files"]))
                second = await graph.ainvoke(
                    {"messages": [HumanMessage(content="之前要什么版次？", id="new-question")]},
                    config,
                    context=RunContext.create("offline", "second", settings),
                )
                self.assertIn("第四版", second["structured_response"]["text"])
                self.assertTrue(any("第四版" in x.text for x in m._seen[-1]))
                self.assertTrue(any(e["event"] == "memory.request_ready" for e in logs.events))
                long_input = "新的完整要求与限制\n" * 4000
                await graph.ainvoke(
                    {"messages": [HumanMessage(content=long_input, id="long-input")]},
                    config,
                    context=RunContext.create("offline", "third", settings),
                )
                state = (await graph.aget_state(config)).values
                saved = next(x for x in state["messages"] if x.id == "long-input")
                self.assertIn("/context_inputs/", saved.text)
                self.assertLess(len(saved.text), len(long_input))
                self.assertTrue(any(p.startswith("/context_inputs/") for p in state["files"]))
                budgets = [e for e in logs.events if e["event"] == "memory.budget"]
                self.assertTrue(all(isinstance(e["fixed_tokens"], int) for e in budgets))
            finally:
                logs.close()


if __name__ == "__main__":
    unittest.main()
