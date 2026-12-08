"""飞书告警只跟在错误日志之后，发送失败不改变已经写下的日志。"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bookfinder_shop.agent.alerts import FeishuAlerter, FeishuClient, FeishuError, alert_text
from bookfinder_shop.agent.telemetry import Telemetry


class RecordingClient:
    def __init__(self):
        self.texts = []
        self.error = None

    def send_text(self, text):
        if self.error:
            raise self.error
        self.texts.append(text)
        return "om_test"


class AlertTests(unittest.TestCase):
    def test_error_is_logged_before_alert_and_warning_is_not_sent(self):
        client = RecordingClient()
        with tempfile.TemporaryDirectory() as temp:
            logs = Telemetry(Path(temp), FeishuAlerter(client, sync=True))
            logs.emit("run.failed", level="ERROR", conversation_id="c1", error_type="RuntimeError")
            logs.emit("retry.scheduled", level="WARNING", conversation_id="c1")
            logs.close()
            recorded = (Path(temp) / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("run.failed", recorded)
        self.assertIn("retry.scheduled", recorded)
        self.assertEqual(len(client.texts), 1)
        self.assertIn("事件：run.failed", client.texts[0])
        self.assertIn("异常：RuntimeError", client.texts[0])

    def test_send_failure_keeps_the_log(self):
        client = RecordingClient()
        client.error = FeishuError("send_failed", 999, "busy")
        with tempfile.TemporaryDirectory() as temp:
            logs = Telemetry(Path(temp), FeishuAlerter(client, sync=True))
            row = logs.emit("model.failed", level="ERROR", error_type="TimeoutError")
            logs.close()
            recorded = (Path(temp) / "events.jsonl").read_text(encoding="utf-8")
        self.assertEqual(row["event"], "model.failed")
        self.assertIn("model.failed", recorded)
        self.assertEqual(client.texts, [])

    def test_same_error_is_not_sent_twice_within_the_interval(self):
        client = RecordingClient()
        now = {"value": 100.0}
        alerter = FeishuAlerter(client, sync=True, interval=900, clock=lambda: now["value"])
        row = {"event": "run.failed", "conversation_id": "c1", "error_type": "RuntimeError"}
        self.assertTrue(alerter.notify(row))
        now["value"] = 200
        self.assertFalse(alerter.notify(row))
        now["value"] = 1200
        self.assertTrue(alerter.notify(row))
        self.assertEqual(len(client.texts), 2)

    def test_alert_text_drops_secrets_and_keeps_the_last_frame(self):
        text = alert_text(
            {
                "event": "run.failed",
                "password": "never-print",
                "message": "token sk-secretvalue and https://files.example/signed",
                "frames": [
                    {"file": "a.py", "function": "first", "line": 1},
                    {"file": "service.py", "function": "run", "line": 20},
                ],
            }
        )
        self.assertNotIn("never-print", text)
        self.assertNotIn("sk-secretvalue", text)
        self.assertNotIn("files.example", text)
        self.assertIn("位置：service.py run 20", text)

    def test_incomplete_configuration_is_rejected(self):
        with patch.dict(os.environ, {"FEISHU_APP_ID": "cli_test"}, clear=False):
            os.environ.pop("FEISHU_APP_SECRET", None)
            os.environ.pop("FEISHU_RECEIVE_ID", None)
            with self.assertRaises(ValueError):
                FeishuClient.from_env()
        with patch.dict(
            os.environ,
            {"FEISHU_APP_ID": "", "FEISHU_APP_SECRET": "", "FEISHU_RECEIVE_ID": ""},
            clear=False,
        ):
            self.assertIsNone(FeishuClient.from_env())

    def test_client_reports_api_code_without_echoing_the_token(self):
        class Response:
            def __init__(self, payload):
                self.payload = payload

            def read(self):
                return json.dumps(self.payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            if "tenant_access_token" in request.full_url:
                return Response({"code": 0, "tenant_access_token": "t-secret", "msg": "ok"})
            return Response({"code": 230002, "msg": "bot not in chat"})

        client = FeishuClient("app", "secret", "ou_user", opener)
        with self.assertRaises(FeishuError) as caught:
            client.send_text("你好")
        self.assertIn("230002", str(caught.exception))
        self.assertNotIn("t-secret", str(caught.exception))
        self.assertNotIn("secret", calls[0] or "")
