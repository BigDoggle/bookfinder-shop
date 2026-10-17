"""凭据处理与文件接收边界的离线测试；不提交任何真实账号。"""

import io
import hashlib
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import httpx
from pypdf import PdfWriter

import local_account_download as probe


def sample_pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.add_blank_page(width=100, height=100)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


class LocalProbeTests(unittest.TestCase):
    def test_origin_rejects_embedded_secrets_and_non_https(self):
        for value in ("http://fixture.invalid", "https://user:password@fixture.invalid", "https://fixture.invalid/?token=test"):
            with self.assertRaises(probe.ProbeError):
                probe.origin_of(value)
        self.assertEqual(probe.origin_of("https://fixture.invalid/"), "https://fixture.invalid")

    def test_password_post_does_not_follow_redirect(self):
        seen = []

        def handler(request):
            seen.append(request.url.host)
            return httpx.Response(307, headers={"location": "https://elsewhere.invalid/login"})

        with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
            with self.assertRaises(probe.ProbeError) as caught:
                probe.login(client, "https://fixture.invalid", "test@example.invalid", "synthetic-password")
        self.assertEqual(caught.exception.code, "api_redirect")
        self.assertEqual(seen, ["fixture.invalid"])
        self.assertNotIn("synthetic-password", str(caught.exception))

    def test_session_cookie_is_not_sent_to_unrelated_cdn(self):
        observed = {}

        def handler(request):
            observed[request.url.host] = request.headers.get("cookie", "")
            if request.url.host == "fixture.invalid":
                return httpx.Response(302, headers={"location": "https://cdn.invalid/book.pdf"})
            return httpx.Response(200, content=b"ok")

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            client.cookies.set("remix_userkey", "synthetic-token", domain="fixture.invalid", path="/")
            client.get("https://fixture.invalid/download", follow_redirects=True)
        self.assertIn("synthetic-token", observed["fixture.invalid"])
        self.assertNotIn("synthetic-token", observed["cdn.invalid"])

    def test_unknown_quota_is_not_zero(self):
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(
                200, json={"success": 1, "user": {"id": 1}}))) as client:
            result = probe.get_quota(client, "https://fixture.invalid", "1")
        self.assertIsNone(result["remaining"])

    def test_200_html_is_rejected_and_no_pdf_published(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(probe, "ROOT", Path(folder)):
            target = Path(folder) / "output/book.pdf"
            with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(
                    200, headers={"content-type": "text/html"}, content=b"Daily download limit reached"))) as client:
                with self.assertRaises(probe.ProbeError) as caught:
                    probe.transfer(client, "https://fixture.invalid/book.pdf", target, 0, lambda *_: None, threading.Event())
            self.assertEqual(caught.exception.code, "download_quota_exhausted")
            self.assertFalse(target.exists())
            self.assertFalse(list(Path(folder).rglob("*.partial")))

    def test_pdf_is_published_but_not_claimed_as_complete_book(self):
        payload = sample_pdf()
        with tempfile.TemporaryDirectory() as folder, patch.object(probe, "ROOT", Path(folder)):
            target = Path(folder) / "output/book.pdf"
            with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(
                    200, headers={"content-type": "application/pdf", "content-length": str(len(payload))}, content=payload))) as client:
                result = probe.transfer(client, "https://fixture.invalid/book.pdf", target,
                                        len(payload), lambda *_: None, threading.Event())
            self.assertTrue(target.exists())
            self.assertEqual(result["pages"], 2)
            self.assertTrue(result["http_file_complete"])
            self.assertIsNone(result["book_complete"])

    def test_truncated_pdf_and_length_mismatch_fail(self):
        payload = sample_pdf()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "book.pdf"
            path.write_bytes(payload)
            with self.assertRaises(probe.ProbeError) as caught:
                probe.verify_pdf(path, len(payload), len(payload) + 1, 0)
            self.assertEqual(caught.exception.code, "length_mismatch")
            path.write_bytes(payload[:-10])
            with self.assertRaises(probe.ProbeError) as caught:
                probe.verify_pdf(path, len(payload) - 10, None, 0)
            self.assertEqual(caught.exception.code, "missing_pdf_eof")

    def test_range_resume_after_connection_cut_keeps_exact_bytes(self):
        # 此用例只检查传输拼接；PDF 解析由前面的真实小 PDF 用例验证。
        payload = b"%PDF-" + b"x" * 1_000_000 + b"%%EOF"
        offsets = []

        class Interrupted(httpx.SyncByteStream):
            def __iter__(self):
                yield payload[:262144]
                raise httpx.RemoteProtocolError("synthetic connection interruption")

        def handler(request):
            start, end = map(int, request.headers["range"][6:].split("-"))
            end = min(end, len(payload) - 1)
            offsets.append(start)
            headers = {"content-type": "application/pdf", "etag": '"unchanged"',
                       "content-range": f"bytes {start}-{end}/{len(payload)}"}
            if len(offsets) == 1:
                return httpx.Response(206, headers=headers, stream=Interrupted())
            return httpx.Response(206, headers=headers, content=payload[start:end + 1])

        with tempfile.TemporaryDirectory() as folder, patch.object(probe, "ROOT", Path(folder)), \
                patch.object(probe, "verify_pdf", return_value={"http_file_complete": True}), \
                patch.object(probe.time, "sleep"):
            target = Path(folder) / "output/book.pdf"
            with httpx.Client(transport=httpx.MockTransport(handler)) as client:
                result = probe.transfer(client, "https://fixture.invalid/book.pdf", target,
                                        len(payload), lambda *_: None, threading.Event())
            self.assertEqual(offsets, [0, 262144])
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(result["sha256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(result["connection_resumes"], 1)

    def test_wrong_range_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(probe, "ROOT", Path(folder)):
            target = Path(folder) / "output/book.pdf"
            with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(
                    206, headers={"content-type": "application/pdf", "content-range": "bytes 1-9/10"},
                    content=b"%PDF-1234"))) as client:
                with self.assertRaises(probe.ProbeError) as caught:
                    probe.transfer(client, "https://fixture.invalid/book.pdf", target, 10,
                                   lambda *_: None, threading.Event())
            self.assertEqual(caught.exception.code, "wrong_content_range")
            self.assertFalse(target.exists())

    def test_requests_restarts_complete_file_after_interruption(self):
        payload = sample_pdf()
        interrupted = MagicMock()
        interrupted.__enter__.return_value = interrupted
        interrupted.status_code = 200
        interrupted.url = "https://fixture.invalid/book.pdf"
        interrupted.headers = {"content-length": str(len(payload))}

        def cut():
            yield payload[:100]
            raise probe.requests.exceptions.ChunkedEncodingError("synthetic interruption")

        interrupted.iter_content.return_value = cut()
        completed = MagicMock()
        completed.__enter__.return_value = completed
        completed.status_code = 200
        completed.url = interrupted.url
        completed.headers = interrupted.headers
        completed.iter_content.return_value = [payload]
        with tempfile.TemporaryDirectory() as folder, patch.object(probe, "ROOT", Path(folder)), \
                patch.object(probe.requests, "get", side_effect=[interrupted, completed]) as get, \
                patch.object(probe.time, "sleep"):
            target = Path(folder) / "output/book.pdf"
            result = probe.requests_transfer(None, interrupted.url, target, len(payload),
                                             lambda *_: None, threading.Event())
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(result["full_transfer_attempts"], 2)
            self.assertEqual(get.call_count, 2)
            self.assertNotIn("cookies", get.call_args.kwargs)

    def test_requests_rejects_html_without_retries(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 200
        response.url = "https://fixture.invalid/book.pdf"
        response.headers = {"content-type": "text/html"}
        response.iter_content.return_value = [b"Daily download limit reached"]
        with tempfile.TemporaryDirectory() as folder, patch.object(probe, "ROOT", Path(folder)), \
                patch.object(probe.requests, "get", return_value=response) as get:
            target = Path(folder) / "output/book.pdf"
            with self.assertRaises(probe.ProbeError):
                probe.requests_transfer(None, response.url, target, 0, lambda *_: None, threading.Event())
            self.assertFalse(target.exists())
            self.assertEqual(get.call_count, 1)

    def test_verified_existing_file_is_reused_without_download(self):
        payload = sample_pdf()
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "book.pdf"
            target.write_bytes(payload)
            row = {"record_id": 1, "isbn": "test-isbn", "http_file_complete": True,
                   "sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload), "book_complete": True,
                   "local_path": "old-project/book.pdf"}
            result = probe.reuse_existing(target, "test-isbn", 1, [row])
            self.assertTrue(result["reused_existing"])
            self.assertFalse(result["download_attempted"])
            self.assertTrue(result["book_complete"])
            self.assertEqual(result["local_path"], str(target.resolve()))

    def test_changed_existing_file_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "book.pdf"
            target.write_bytes(b"changed")
            row = {"record_id": 1, "isbn": "test-isbn", "http_file_complete": True,
                   "sha256": "wrong", "bytes": 7}
            with self.assertRaises(probe.ProbeError) as caught:
                probe.reuse_existing(target, "test-isbn", 1, [row])
            self.assertEqual(caught.exception.code, "existing_file_changed")
            self.assertEqual(target.read_bytes(), b"changed")


if __name__ == "__main__":
    unittest.main()
