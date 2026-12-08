"""核对记忆评测自身：前置条件、判分边界和原始证据脱敏。"""

import json
import unittest

import httpx
from langchain_core.messages import AIMessage, ToolMessage
from test_agent_eval import summarize

from experiments.agent_eval.cases import CASES
from experiments.agent_eval.memory import (
    MemoryTrace,
    fixture_validity,
    memory_history,
    recalled_from_new_tools,
)


class MemoryFixtureTests(unittest.TestCase):
    def test_archive_answer_visible_is_invalid_not_retrieval_failure(self):
        request = {"messages": [{"role": "user", "content": "summary REF-123"}]}
        self.assertEqual(
            fixture_validity("archive", "REF-123", "archive REF-123", request, True),
            "archive_answer_leaked_into_input",
        )
        self.assertIsNone(fixture_validity("summary", "REF-123", "archive REF-123", request, True))

    def test_leak_check_covers_system_and_tool_definitions(self):
        request = {"tools": [{"description": "REF-123"}]}
        self.assertEqual(
            fixture_validity("archive", "REF-123", "archive REF-123", request, True),
            "archive_answer_leaked_into_input",
        )

    def test_no_archive_or_missing_model_call_cannot_pass(self):
        self.assertEqual(fixture_validity("archive", "REF-1", "REF-1", {}, False), "no_compaction")
        self.assertEqual(
            fixture_validity("archive", "REF-1", "other", {}, True), "answer_not_archived"
        )
        self.assertEqual(
            fixture_validity("archive", "REF-1", "REF-1", None, True), "no_question_model_request"
        )
        self.assertIsNone(fixture_validity("archive", "REF-1", "REF-1", {"messages": []}, True))

    def test_target_is_selected_before_compression_and_not_leaked_by_question(self):
        for case in (c for c in CASES if c.group == "memory"):
            messages, label, value = memory_history(case.detail, 1, "123456ABCDEF")
            self.assertEqual(value, "REF-123456ABCDEF")
            self.assertNotIn(value, case.message.format(label=label))
            matching = [m.text for m in messages if value in m.text]
            self.assertEqual(len(matching), 1)
            self.assertIn("资料编号", matching[0])

    def test_additional_setup_never_repeats_target_or_overwrites_message_ids(self):
        first, label, value = memory_history("archive", 1, "123456ABCDEF")
        more, next_label, next_value = memory_history("archive", 1, "123456ABCDEF", start_index=81)
        self.assertEqual((next_label, next_value), (label, value))
        self.assertFalse(any(value in m.text for m in more))
        self.assertFalse({m.id for m in first} & {m.id for m in more})

    def test_old_read_results_do_not_count_for_new_question(self):
        messages = [
            AIMessage(
                content="",
                id="call",
                tool_calls=[
                    {
                        "name": "read_file",
                        "args": {"file_path": "/conversation_history/a.md"},
                        "id": "t",
                    }
                ],
            ),
            ToolMessage(content="REF-123", tool_call_id="t", name="read_file", id="old-tool"),
        ]
        self.assertFalse(
            recalled_from_new_tools(
                messages, {"old-tool"}, "REF-123", ["/conversation_history/a.md"]
            )[0]
        )
        self.assertTrue(
            recalled_from_new_tools(messages, set(), "REF-123", ["/conversation_history/a.md"])[0]
        )
        messages[0].tool_calls[0]["args"]["file_path"] = "/unrelated/a.md"
        self.assertFalse(
            recalled_from_new_tools(messages, set(), "REF-123", ["/conversation_history/a.md"])[0]
        )

    def test_invalid_fixture_excluded_from_accuracy_but_counted_in_coverage(self):
        base = dict(
            case="x",
            holdout=False,
            intent_correct=None,
            recoverable_case=False,
            wrong_old_uses=0,
            old_result_exercised=False,
            group="memory",
            failures=[],
            operating_error=None,
        )
        rows = [
            dict(base, passed=False, status="invalid_fixture"),
            dict(base, case="y", passed=True, status="passed"),
        ]
        summary = summarize(rows, 1)
        self.assertEqual(summary["end_to_end"], {"passed": 1, "total": 1})
        self.assertEqual(summary["invalid_fixtures"], 1)
        self.assertEqual(summary["requested_trials"], 2)


class TraceTests(unittest.IsolatedAsyncioTestCase):
    async def test_trace_keeps_actual_messages_and_tools_but_no_headers_or_reasoning(self):
        trace = MemoryTrace()
        request = httpx.Request(
            "POST",
            "https://example.invalid?api_key=secret",
            headers={"Authorization": "Bearer secret"},
            json={
                "model": "test",
                "messages": [{"role": "user", "content": "REF-123"}],
                "api_key": "secret",
                "tools": [],
            },
        )
        await trace.request(request)
        response = httpx.Response(
            200,
            request=request,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "REF-123",
                            "reasoning_content": "PRIVATE-REASONING",
                        },
                        "finish_reason": "stop",
                    }
                ],
            },
        )
        await trace.response(response)
        text = json.dumps(trace.calls)
        self.assertIn("REF-123", text)
        self.assertIn("finish_reason", text)
        self.assertNotIn("secret", text)
        self.assertNotIn("PRIVATE-REASONING", text)
        self.assertNotIn("example.invalid", text)


if __name__ == "__main__":
    unittest.main()
