import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from bookfinder_shop.runtime import WorkerRuntime, check_agent_http


class RuntimeTests(unittest.TestCase):
    def test_agent_health_rejects_different_process_or_release(self):
        response = MagicMock()
        response.__enter__.return_value = response
        opener = MagicMock()
        opener.open.return_value = response
        with patch("urllib.request.build_opener", return_value=opener):
            response.read.return_value = b'{"status":"ok","pid":12,"release_id":"new"}'
            check_agent_http(12, "new")
            with self.assertRaises(ValueError):
                check_agent_http(13, "new")
            with self.assertRaises(ValueError):
                check_agent_http(12, "old")
        opener.open.assert_called_with("http://127.0.0.1:8765/healthz", timeout=5)

    @unittest.skipUnless(sys.platform == "linux", "需要真实 POSIX SIGTERM")
    def test_sigterm_finishes_active_job_before_exit(self):
        program = """
import sys, time
from pathlib import Path
from bookfinder_shop.runtime import WorkerRuntime
root = Path(sys.argv[1])
class Executor:
    def run_once(self):
        with (root / 'claims').open('a') as out:
            out.write('claim\\n')
        time.sleep(0.8)
        (root / 'finished').touch()
        return 'job'
WorkerRuntime(root).run(Executor())
"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            process = subprocess.Popen([sys.executable, "-c", program, folder])
            try:
                deadline = time.monotonic() + 5
                while not (root / "claims").exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue((root / "claims").exists())
                os.kill(process.pid, signal.SIGTERM)
                self.assertEqual(process.wait(timeout=5), 0)
                self.assertTrue((root / "finished").exists())
                self.assertEqual((root / "claims").read_text(), "claim\n")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()

    def test_stop_drains_current_job_without_claiming_another(self):
        entered, finish = threading.Event(), threading.Event()

        class Executor:
            calls = 0

            def run_once(self):
                self.calls += 1
                entered.set()
                if not finish.wait(5):
                    raise RuntimeError("test timeout")
                return "completed-job"

        with tempfile.TemporaryDirectory() as folder:
            runtime = WorkerRuntime(Path(folder))
            executor = Executor()
            thread = threading.Thread(target=runtime.run, args=(executor,))
            thread.start()
            self.assertTrue(entered.wait(3))
            runtime.stop_requested.set()
            self.assertTrue(thread.is_alive())
            finish.set()
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(executor.calls, 1)
            state = json.loads((Path(folder) / "worker.json").read_text())
            self.assertEqual(state["state"], "stopped")
            self.assertIsNotNone(state["last_poll_at"])
