import unittest
from unittest.mock import MagicMock, patch

from bookfinder_shop.runtime import check_agent_http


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
