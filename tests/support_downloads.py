"""受控 HTTP 文件服务器，真实连接用于复现断网和 Range 行为。"""

import io
import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pypdf import PdfWriter

from bookfinder_shop.books.models import SourceHints
from bookfinder_shop.books.transfer import ResolvedFile


def pdf_bytes():
    output = io.BytesIO()
    writer = PdfWriter()
    for _ in range(4):
        writer.add_blank_page(width=300, height=400)
    writer.add_metadata({"/Title": "test fixture", "/Subject": "padding" * 100_000})
    writer.write(output)
    return output.getvalue()


@contextmanager
def file_server(body=None, mode="normal"):
    body = body or pdf_bytes()

    class RequestLog(list):
        active = 0
        peak_active = 0

    requests = RequestLog()
    guard = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            with guard:
                requests.active += 1
                requests.peak_active = max(requests.peak_active, requests.active)
            try:
                self.serve_file()
            finally:
                with guard:
                    requests.active -= 1

        def serve_file(self):
            with guard:
                index = len(requests)
                requests.append(
                    {"range": self.headers.get("Range"), "if_range": self.headers.get("If-Range")}
                )
            if mode in {"503", "verification"}:
                content = b"Checking your browser captcha" if mode == "verification" else b""
                self.send_response(503)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            range_header = self.headers.get("Range")
            offset = int(range_header.split("=")[1].split("-")[0]) if range_header else 0
            if mode == "416" and offset:
                self.send_response(416)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            partial = bool(offset and mode != "ignore_range")
            if not partial:
                offset = 0
            self.send_response(206 if partial else 200)
            if mode != "no_etag":
                self.send_header(
                    "ETag", '"changed"' if partial and mode == "changed" else '"version-1"'
                )
            if partial:
                start = offset + 1 if mode == "wrong_range" else offset
                self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(body) - offset))
            self.end_headers()
            try:
                if index == 0 and mode in {
                    "cut",
                    "ignore_range",
                    "changed",
                    "wrong_range",
                    "no_etag",
                    "416",
                }:
                    self.wfile.write(body[:262144])
                    self.wfile.flush()
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                else:
                    for start in range(offset, len(body), 65536):
                        if mode == "slow":
                            time.sleep(0.04)
                        self.wfile.write(body[start : start + 65536])
                        self.wfile.flush()
            except (OSError, BrokenPipeError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/file", requests, body
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


class LocalDownloadSource:
    account_key = "a" * 64

    def __init__(self, url, body):
        self.url, self.size, self.calls = url, len(body), 0

    def resolve(self, source):
        self.calls += 1
        return ResolvedFile(
            url=self.url + f"?token=private-{self.calls}",
            hints=SourceHints(size_bytes=self.size, format="pdf"),
        )
