"""客服自主决策与可靠执行回归；平台、模型和飞书均不使用真实账号。"""

import tempfile
from unittest import TestCase
from unittest.mock import Mock

from bookfinder_shop.agent.alert_queue import AlertQueue


class PersistentAlertTests(TestCase):
    def test_failed_alert_survives_restart_and_reuses_idempotency_uuid(self):
        now, calls = [100.0], []

        def send(text, *, message_uuid):
            calls.append(message_uuid)
            if len(calls) == 1:
                raise TimeoutError()

        with tempfile.TemporaryDirectory() as directory:
            queue = AlertQueue(directory, send, clock=lambda: now[0])
            queue.close()
            self.assertTrue(queue.put(("login",), "登录失效"))
            queue.tick()
            restarted = AlertQueue(directory, send, clock=lambda: now[0])
            restarted.close()
            now[0] += 100
            self.assertTrue(restarted.tick())
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0], calls[1])
            self.assertFalse(restarted.put(("login",), "登录失效"))

    def test_alert_retry_budget_does_not_loop_forever(self):
        now = [100.0]
        send = Mock(side_effect=TimeoutError())
        with tempfile.TemporaryDirectory() as directory:
            queue = AlertQueue(directory, send, clock=lambda: now[0])
            queue.close()
            queue.put(("offline",), "服务离线")
            for _ in range(10):
                queue.tick()
                now[0] += 1000
            self.assertEqual(send.call_count, 8)
