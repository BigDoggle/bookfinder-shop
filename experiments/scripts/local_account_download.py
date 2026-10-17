"""本机登录及教材下载验证：凭据不以明文落盘，下载进程参数和报告不含凭据。"""

import argparse
import ctypes
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time
import tkinter as tk
from tkinter import ttk
from urllib.parse import urljoin, urlsplit

import httpx
import requests
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[2]
# 新实验写入运行目录，不改写已归档的验证依据。
RECORD = ROOT / "var/runs/chemical-authenticated-download.json"
LOCAL_LOGIN = ROOT / ".local/zlibrary-login.dpapi"
TARGETS = [
    ("上册", "9787040592849", 121352854),
    ("下册", "9787040604245", 121352855),
]
# 关闭依赖的调试日志，避免 HTTP 请求体、认证头和签名链接被打印。
logging.disable(logging.CRITICAL)


def local_date():
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def prior_books():
    try:
        # 整理后优先读本轮记录，首次运行则沿用只读历史记录核验已有成果。
        record_path = RECORD if RECORD.exists() else ROOT / "docs/research/evidence/pdf-tests/chemical-authenticated-download.json"
        payload = json.loads(record_path.read_text(encoding="utf-8"))
        return payload.get("books", [])
    except (FileNotFoundError, ValueError):
        return []


def reuse_existing(destination, isbn, record_id, previous):
    if not destination.exists():
        return None
    record = next((row for row in previous if row.get("record_id") == record_id
                   and row.get("isbn") == isbn and row.get("http_file_complete")), None)
    if not record or not record.get("sha256"):
        raise ProbeError("destination_exists", "已有文件缺少可核对的验证记录，未覆盖。")
    digest = hashlib.sha256()
    with destination.open("rb") as source:
        for chunk in iter(lambda: source.read(1048576), b""):
            digest.update(chunk)
    if digest.hexdigest() != record["sha256"] or destination.stat().st_size != record.get("bytes"):
        raise ProbeError("existing_file_changed", "已有文件与验证记录不符，未覆盖。")
    # 历史记录保留旧位置；对调用方始终返回本次实际核验的文件路径。
    return dict(record, local_path=str(destination.resolve()), download_attempted=False, reused_existing=True)


class ProbeError(Exception):
    def __init__(self, code, message):
        self.code, self.public_message = code, message
        super().__init__(code)


def load_local_login(path=LOCAL_LOGIN):
    """读取 Windows 当前用户 DPAPI 加密配置；明文只存在于当前进程内。"""
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_byte))]

    encrypted = path.read_bytes()
    source_buffer = ctypes.create_string_buffer(encrypted)
    source = DataBlob(len(encrypted), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_byte)))
    target = DataBlob()
    crypt32, kernel32 = ctypes.WinDLL("crypt32", use_last_error=True), ctypes.WinDLL("kernel32", use_last_error=True)
    decrypt = crypt32.CryptUnprotectData
    decrypt.argtypes = [ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob)]
    decrypt.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    if not decrypt(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(target)):
        raise ProbeError("local_credentials_unavailable", "当前 Windows 用户无法解密本机配置。")
    try:
        payload = json.loads(ctypes.string_at(target.data, target.length).decode("utf-8"))
    finally:
        ctypes.memset(target.data, 0, target.length)
        kernel32.LocalFree(target.data)
    if not all(isinstance(payload.get(k), str) and payload[k] for k in ("origin", "email", "password")):
        raise ProbeError("invalid_local_credentials", "本机加密配置字段不完整。")
    payload["origin"] = origin_of(payload["origin"])
    return payload


def origin_of(value):
    parsed = urlsplit(value.strip())
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or
            parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/")):
        raise ProbeError("invalid_origin", "请输入完整 HTTPS 站点地址，不带路径、参数或账号。")
    return f"https://{parsed.netloc}"


def classify_html(body):
    lower = body.lower()
    if any(s in lower for s in (b"checking your browser", b"captcha", b"diamwall")):
        return "browser_verification_required", "接口返回浏览器或人机验证页，已停止。"
    if any(s in lower for s in (b"download limit", "每日限额".encode(), "下载限额".encode())):
        return "download_quota_exhausted", "站点提示下载额度不足，已停止。"
    return "unexpected_html", "接口返回网页而非预期数据，已停止，未将网页作为 PDF。"


def read_json(response):
    # 不回显响应正文；登录响应可能同时包含邮箱和认证令牌。
    if response.is_redirect:
        raise ProbeError("api_redirect", "接口要求跳转；未向另一地址转发密码或令牌。")
    if response.status_code >= 400:
        category, message = classify_html(response.content[:200_000])
        if category == "unexpected_html":
            raise ProbeError(f"http_{response.status_code}", f"接口返回 HTTP {response.status_code}。")
        raise ProbeError(category, message)
    try:
        payload = response.json()
    except ValueError:
        raise ProbeError(*classify_html(response.content[:200_000])) from None
    if not isinstance(payload, dict):
        raise ProbeError("invalid_json_shape", "接口数据结构与预期不一致。")
    return payload


def login(client, origin, email, password):
    result = read_json(client.post(origin + "/eapi/user/login", data={"email": email, "password": password}))
    if result.get("success") != 1:
        # 不保存服务端错误原文，避免其回显账号或凭据。
        raise ProbeError("login_rejected", "登录接口拒绝了请求，请核对站点、账号、密码及邮箱验证状态。")
    user = result.get("user", {})
    account_id, key = user.get("id"), user.get("remix_userkey")
    if not account_id or not key:
        raise ProbeError("login_contract_changed", "登录响应未提供预期会话字段，需继续核对接口。")
    # Cookie 仅保存在内存并绑定当前站点；不导出浏览器凭据。
    host = urlsplit(origin).hostname
    client.cookies.set("remix_userid", str(account_id), domain=host, path="/")
    client.cookies.set("remix_userkey", str(key), domain=host, path="/")
    return str(account_id)


def get_quota(client, origin, account_id):
    payload = read_json(client.get(origin + "/eapi/user/profile"))
    user = payload.get("user", {})
    if payload.get("success") != 1 or not user or str(user.get("id", "")) != account_id:
        raise ProbeError("profile_not_authenticated", "登录后的资料回读未能确认同一账号会话。")
    limit = user.get("downloads_limit", user.get("dailyDownloadLimit"))
    used = user.get("downloads_today", user.get("dailyDownloadsCount"))
    remaining = max(0, limit - used) if type(limit) is int and type(used) is int else None
    return {"daily_limit": limit if type(limit) is int else None,
            "downloads_used": used if type(used) is int else None, "remaining": remaining}


def verify_pdf(path, transferred, declared_length, catalog_size):
    with path.open("rb") as source:
        if not source.read(1024).lstrip().startswith(b"%PDF-"):
            raise ProbeError("not_pdf", "下载内容不是 PDF，已拒绝作为成果保存。")
        source.seek(max(0, transferred - 8192))
        if b"%%EOF" not in source.read():
            raise ProbeError("missing_pdf_eof", "PDF 缺少结束标记，可能未传完。")
    if declared_length is not None and transferred != declared_length:
        raise ProbeError("length_mismatch", "实际长度与传输声明不符。")
    if catalog_size and transferred != catalog_size:
        raise ProbeError("catalog_size_mismatch", "实际文件大小与目标记录不一致，需核对，未发布为成果。")
    reader = PdfReader(path, strict=False)
    try:
        if reader.is_encrypted and not reader.decrypt(""):
            raise ProbeError("pdf_encrypted", "PDF 需要额外密码，无法完成内容核验。")
        pages = len(reader.pages)
        if pages < 2:
            raise ProbeError("too_few_pages", "文件页数过少，不符合整书预期。")
        # 实际解析首尾页；正文只保留在本机 PDF，不复制到日志。
        checked = sorted({0, 1, pages - 1})
        text_lengths = {str(i + 1): len(reader.pages[i].extract_text() or "") for i in checked}
        return {"pages": pages, "checked_page_text_lengths": text_lengths,
                "http_file_complete": True, "book_complete": None,
                "content_scope": "pending_cover_edition_and_contents_review"}
    finally:
        reader.close()


def transfer(client, url, destination, catalog_size, progress, cancelled, observe=None):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ProbeError("unsafe_download_url", "文件接口返回非预期 HTTPS 地址。")
    temporary = ROOT / "var/tmp/pdfs" / (destination.name + ".partial")
    temporary.parent.mkdir(parents=True, exist_ok=True)
    digest, size, last_report = hashlib.sha256(), 0, 0.0
    active_url, total = url, catalog_size or None
    requests_count = resumes = consecutive_failures = 0
    entity_tag = None
    range_enabled = True
    # 每次请求至多 8 MiB，减少慢速大文件被中间代理提前断开的风险。
    block_size = 8 * 1024 * 1024
    try:
        with temporary.open("wb") as output:
            while total is None or size < total:
                if cancelled.is_set():
                    raise ProbeError("cancelled", "用户已取消。")
                start = size
                end = min(start + block_size - 1, total - 1) if total else start + block_size - 1
                headers = {"Accept-Encoding": "identity"}
                if range_enabled:
                    headers["Range"] = f"bytes={start}-{end}"
                if entity_tag and start:
                    headers["If-Range"] = entity_tag
                requests_count += 1
                try:
                    # 首次解析最终 CDN 地址；之后直接复用，避免重复访问计额入口。
                    with client.stream("GET", active_url, follow_redirects=True, headers=headers) as response:
                        if observe:
                            observe({"http_status": response.status_code, "host": response.url.host,
                                     "content_type": response.headers.get("content-type"),
                                     "accept_ranges": response.headers.get("accept-ranges"),
                                     "content_range": response.headers.get("content-range"),
                                     "content_length": response.headers.get("content-length"),
                                     "range_requested": range_enabled})
                        if response.status_code == 416 and start == 0 and range_enabled:
                            # 部分服务只允许完整 GET；同一文件地址回退一次，不重新申请票据。
                            range_enabled = False
                            active_url = str(response.url)
                            continue
                        if response.status_code not in (200, 206):
                            preview = next(response.iter_bytes(200_000), b"")
                            category, message = classify_html(preview)
                            if category == "unexpected_html":
                                raise ProbeError(f"file_http_{response.status_code}", f"文件请求返回 HTTP {response.status_code}。")
                            raise ProbeError(category, message)
                        content_type = response.headers.get("content-type", "").lower()
                        if "text/" in content_type or "json" in content_type:
                            preview = next(response.iter_bytes(200_000), b"")
                            raise ProbeError(*classify_html(preview))
                        if urlsplit(str(response.url)).scheme != "https":
                            raise ProbeError("insecure_redirect", "文件重定向到非 HTTPS 地址，已停止。")
                        active_url = str(response.url)
                        new_tag = response.headers.get("etag")
                        if entity_tag and new_tag and entity_tag != new_tag:
                            raise ProbeError("file_changed", "分段请求间文件标识改变，拒绝拼接。")
                        if new_tag and not new_tag.startswith("W/"):
                            entity_tag = new_tag
                        content_length = response.headers.get("content-length")
                        content_length = int(content_length) if content_length and content_length.isdigit() else None
                        if response.status_code == 206:
                            matched = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("content-range", ""))
                            if not matched:
                                raise ProbeError("invalid_content_range", "分段响应缺少有效 Content-Range。")
                            range_start, range_end, remote_total = map(int, matched.groups())
                            if range_start != start or range_end > end or range_end < range_start:
                                raise ProbeError("wrong_content_range", "服务器返回错误字节区间，拒绝拼接。")
                            if total and total != remote_total:
                                raise ProbeError("catalog_size_mismatch", "分段总长度与目标记录不符。")
                            total = remote_total
                            expected_end = range_end + 1
                        else:
                            if start:
                                raise ProbeError("range_not_supported", "服务器未接受断点请求，未将重复内容追加到文件。")
                            if content_length and not response.headers.get("content-encoding"):
                                if total and total != content_length:
                                    raise ProbeError("catalog_size_mismatch", "文件长度与目标记录不符。")
                                total = content_length
                            expected_end = total
                        if total and total > 250 * 1024 * 1024:
                            raise ProbeError("size_limit", "文件超过本次单册 250 MiB 上限。")
                        for chunk in response.iter_bytes(262144):
                            if cancelled.is_set():
                                raise ProbeError("cancelled", "用户已取消。")
                            if not size and not chunk[:1024].lstrip().startswith(b"%PDF-"):
                                raise ProbeError(*classify_html(chunk[:200_000]))
                            size += len(chunk)
                            if size > 250 * 1024 * 1024 or (expected_end and size > expected_end):
                                raise ProbeError("range_overflow", "文件响应超过预期区间。")
                            output.write(chunk)
                            digest.update(chunk)
                            if time.monotonic() - last_report >= 2:
                                progress(size, total)
                                last_report = time.monotonic()
                        if expected_end is not None and size != expected_end:
                            raise httpx.RemoteProtocolError("incomplete range response")
                        if expected_end is None:
                            total = size
                        consecutive_failures = 0
                except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ReadTimeout, httpx.ConnectError, httpx.ConnectTimeout):
                    # 仅恢复同一文件传输，不重复登录或申请文件票据。
                    output.flush()
                    resumes += 1
                    consecutive_failures += 1
                    if consecutive_failures > 3 or resumes > 8:
                        raise ProbeError("transfer_retry_exhausted", "同一文件断点恢复达到上限，已停止。") from None
                    progress(size, total)
                    time.sleep(min(2 ** consecutive_failures, 8))
        result = verify_pdf(temporary, size, total, catalog_size)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            raise ProbeError("destination_exists", "成果路径已有文件，未覆盖。")
        temporary.replace(destination)
        return dict(result, bytes=size, sha256=digest.hexdigest(), local_path=str(destination),
                    range_requests=requests_count, connection_resumes=resumes)
    finally:
        temporary.unlink(missing_ok=True)


def curl_transfer(client, url, destination, catalog_size, progress, cancelled, observe=None):
    """用独立 HTTP 实现对照传输；不传账号 Cookie，不将签名 URL 放在参数或磁盘。"""
    executable = shutil.which("curl.exe")
    if not executable:
        raise ProbeError("curl_unavailable", "未找到系统 curl。")
    cookie_domains = {cookie.domain.lstrip(".") for cookie in client.cookies.jar}
    host = urlsplit(url).hostname
    final_url = url
    if any(host == domain or host.endswith("." + domain) for domain in cookie_domains):
        # 仅当入口仍在认证站点时解析重定向；独立 CDN 签名地址无需额外 HEAD。
        preflight = client.head(url, follow_redirects=True, headers={"Accept-Encoding": "identity"})
        if observe:
            observe({"method": "HEAD", "http_status": preflight.status_code,
                     "host": preflight.url.host, "content_length": preflight.headers.get("content-length"),
                     "content_type": preflight.headers.get("content-type")})
        if preflight.status_code != 200:
            raise ProbeError("file_head_failed", f"文件预检返回 HTTP {preflight.status_code}。")
        final_url = str(preflight.url)
    if urlsplit(final_url).scheme != "https" or "\n" in final_url or "\r" in final_url:
        raise ProbeError("unsafe_download_url", "文件预检未得到有效 HTTPS 地址。")
    temporary = ROOT / "var/tmp/pdfs" / (destination.name + ".partial")
    temporary.parent.mkdir(parents=True, exist_ok=True)

    def quoted(value):
        return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'

    # URL 由 stdin 送入 curl；不使用 verbose、请求追踪、Cookie 导出或签名日志。
    configuration = "\n".join([
        "url = " + quoted(final_url), "output = " + quoted(temporary.as_posix()),
        "silent", "show-error", "fail", "location", 'proto = "=https"', 'proto-redir = "=https"',
        "max-redirs = 5", "connect-timeout = 20", "max-time = 1200", "max-filesize = 262144000",
        'user-agent = "BookSourceValidation/0.2"', 'header = "Accept-Encoding: identity"',
        'write-out = "%{http_code} %{size_download} %{content_type}"', "",
    ])
    try:
        for attempt in range(1, 4):
            process = subprocess.Popen([executable, "-q", "--config", "-"], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            try:
                process.stdin.write(configuration.encode("utf-8"))
                process.stdin.close()
                process.stdin = None
                last = 0.0
                while process.poll() is None:
                    if cancelled.is_set():
                        process.terminate()
                        raise ProbeError("cancelled", "用户已取消。")
                    if time.monotonic() - last >= 2 and temporary.exists():
                        progress(temporary.stat().st_size, catalog_size or None)
                        last = time.monotonic()
                    time.sleep(0.4)
                stdout, stderr = process.communicate(timeout=5)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)
            size = temporary.stat().st_size if temporary.exists() else 0
            if observe:
                # stderr 可能含远端 URL，故不回显或存储。
                observe({"transport": "curl", "attempt": attempt, "exit_code": process.returncode,
                         "received_bytes": size})
            if process.returncode == 0:
                metrics = stdout.decode("utf-8", "replace").strip().split(maxsplit=2)
                if not metrics or metrics[0] != "200":
                    raise ProbeError("curl_unexpected_http", "文件请求未返回完整 HTTP 200。")
                result = verify_pdf(temporary, size, catalog_size or None, catalog_size)
                digest = hashlib.sha256()
                with temporary.open("rb") as source:
                    for chunk in iter(lambda: source.read(1048576), b""):
                        digest.update(chunk)
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists():
                    raise ProbeError("destination_exists", "成果路径已有文件，未覆盖。")
                temporary.replace(destination)
                return dict(result, bytes=size, sha256=digest.hexdigest(), local_path=str(destination),
                            transport="curl", full_transfer_attempts=attempt)
            if process.returncode not in (6, 7, 18, 28, 52, 55, 56) or attempt == 3:
                raise ProbeError(f"curl_exit_{process.returncode}", f"文件传输失败，curl 状态码 {process.returncode}。")
            # 服务器不支持 Range 时，仅对已确认的网络错误重试完整 GET，最多两次。
            time.sleep(2)
        raise ProbeError("curl_retry_exhausted", "文件传输重试已用完。")
    finally:
        temporary.unlink(missing_ok=True)


def requests_transfer(client, url, destination, catalog_size, progress, cancelled, observe=None):
    """服务器不支持 Range 时，用 requests 独立验证完整流，限三次网络重试。"""
    temporary = ROOT / "var/tmp/pdfs" / (destination.name + ".partial")
    temporary.parent.mkdir(parents=True, exist_ok=True)
    try:
        for attempt in range(1, 4):
            size, digest, last = 0, hashlib.sha256(), 0.0
            try:
                with requests.get(url, stream=True, timeout=(20, 60), headers={
                    "User-Agent": "BookSourceValidation/0.2", "Accept-Encoding": "identity", "Connection": "close"
                }) as response:
                    # 允许读出最后一个短块，但仍由长度、EOF 和 PDF 解析独立拒绝残缺文件。
                    response.raw.enforce_content_length = False
                    if observe:
                        observe({"transport": "requests", "attempt": attempt,
                                 "http_status": response.status_code, "host": urlsplit(response.url).hostname,
                                 "content_length": response.headers.get("content-length"),
                                 "content_encoding": response.headers.get("content-encoding"),
                                 "content_type": response.headers.get("content-type")})
                    if response.status_code != 200:
                        raise ProbeError(f"file_http_{response.status_code}", f"文件请求返回 HTTP {response.status_code}。")
                    declared = response.headers.get("content-length")
                    declared = int(declared) if declared and declared.isdigit() else None
                    if response.headers.get("content-encoding"):
                        declared = None
                    with temporary.open("wb") as output:
                        for chunk in response.iter_content(262144):
                            if cancelled.is_set():
                                raise ProbeError("cancelled", "用户已取消。")
                            if not chunk:
                                continue
                            if not size and not chunk[:1024].lstrip().startswith(b"%PDF-"):
                                raise ProbeError(*classify_html(chunk[:200_000]))
                            size += len(chunk)
                            if size > 250 * 1024 * 1024:
                                raise ProbeError("size_limit", "文件超过本次单册 250 MiB 上限。")
                            output.write(chunk)
                            digest.update(chunk)
                            if time.monotonic() - last >= 2:
                                progress(size, declared or catalog_size)
                                last = time.monotonic()
                result = verify_pdf(temporary, size, declared, catalog_size)
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists():
                    raise ProbeError("destination_exists", "成果路径已有文件，未覆盖。")
                temporary.replace(destination)
                return dict(result, bytes=size, sha256=digest.hexdigest(), local_path=str(destination),
                            transport="requests", full_transfer_attempts=attempt)
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as exc:
                tail_is_eof = False
                if temporary.exists() and temporary.stat().st_size:
                    with temporary.open("rb") as source:
                        source.seek(max(0, temporary.stat().st_size - 8192))
                        tail_is_eof = b"%%EOF" in source.read()
                if observe:
                    observe({"transport": "requests", "attempt": attempt,
                             "network_error": type(exc).__name__, "received_bytes": size,
                             "partial_has_pdf_eof": tail_is_eof})
                if attempt == 3:
                    raise ProbeError("requests_retry_exhausted", "完整文件传输三次未完成，已停止。") from None
                time.sleep(2)
    finally:
        temporary.unlink(missing_ok=True)


class LocalApp:
    def __init__(self, root):
        self.root, self.events, self.cancelled = root, queue.Queue(), threading.Event()
        self.running = False
        self.previous_books = prior_books()
        self.transport = "requests"
        self.report = {"checked_on": local_date(), "state": "waiting_credentials",
                       "authenticated": False, "books": []}
        root.title("找书接口验证 · 本地账号输入")
        root.geometry("660x460")
        root.resizable(False, False)
        frame = ttk.Frame(root, padding=22)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="登录并验证《化工原理》第四版", font=("Microsoft YaHei UI", 15)).pack(anchor="w")
        ttk.Label(frame, text="账号、密码和会话仅在本机进程内使用，不写入聊天、代码或报告。", wraplength=610).pack(anchor="w", pady=(8, 14))
        self.origin = tk.StringVar(value="https://zh.z-library.biz")
        self.email, self.password = tk.StringVar(), tk.StringVar()
        for label, value, hidden in [("接口站点（请核对与你注册的站点一致）", self.origin, False),
                                     ("账号 / 邮箱", self.email, False), ("密码", self.password, True)]:
            ttk.Label(frame, text=label).pack(anchor="w", pady=(5, 2))
            entry = ttk.Entry(frame, textvariable=value, show="●" if hidden else "", width=76)
            entry.pack(anchor="w")
        ttk.Label(frame, text="请求会直接发往上方站点。依次尝试上、下册；遇到验证、限额或文件错误即停止。", wraplength=610).pack(anchor="w", pady=(13, 8))
        self.button = ttk.Button(frame, text="登录并开始下载验证", command=self.start)
        self.button.pack(anchor="w")
        self.status = tk.StringVar(value="等待你在此窗口输入。")
        ttk.Label(frame, textvariable=self.status, wraplength=610).pack(anchor="w", pady=12)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.save()
        root.after(200, self.poll)

    def save(self):
        # 状态文件只含明确允许的业务字段，不序列化 HTTP 对象和原始响应。
        RECORD.parent.mkdir(parents=True, exist_ok=True)
        temporary = RECORD.with_suffix(".pending")
        temporary.write_text(json.dumps(self.report, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(RECORD)

    def tell(self, phase, message):
        self.report.update(phase=phase, message=message)
        self.save()
        self.events.put(message)

    def start(self):
        if self.running:
            return
        try:
            origin = origin_of(self.origin.get())
            email, password = self.email.get().strip(), self.password.get()
            if not email or not password:
                raise ProbeError("missing_credentials", "请先输入账号和密码。")
        except ProbeError as exc:
            self.status.set(exc.public_message)
            return
        self.running = True
        self.previous_books = prior_books()
        self.password.set("")
        self.email.set("")
        self.button.state(["disabled"])
        self.report.update(state="running", origin=origin, authenticated=False, books=[])
        self.tell("login", "正在验证接口登录……")
        threading.Thread(target=self.work, args=(origin, email, password), daemon=False).start()

    def work(self, origin, email, password):
        try:
            with httpx.Client(timeout=httpx.Timeout(60, connect=15), follow_redirects=False,
                              headers={"User-Agent": "BookSourceValidation/0.2", "Accept": "application/json"}) as client:
                account_id = login(client, origin, email, password)
                email = password = ""
                self.report["authenticated"] = True
                self.tell("profile", "接口登录成功，正在回读账号会话与下载额度……")
                quota = get_quota(client, origin, account_id)
                self.report["quota_before"] = quota
                if quota["remaining"] is not None and quota["remaining"] <= 0:
                    raise ProbeError("download_quota_exhausted", "账号下载额度为 0，已停止。")
                for volume, isbn, expected_id in TARGETS:
                    if self.cancelled.is_set():
                        raise ProbeError("cancelled", "用户已取消。")
                    destination = ROOT / "var/artifacts/pdf" / f"化工原理_第四版_{volume}.pdf"
                    cached = reuse_existing(destination, isbn, expected_id, self.previous_books)
                    if cached:
                        self.report["books"].append(cached)
                        self.tell("reused_existing", f"{volume}文件哈希未变，复用已验证文件，不重复下载。")
                        continue
                    if self.report["books"]:
                        quota = get_quota(client, origin, account_id)
                        self.report["quota_between_books"] = quota
                        if quota["remaining"] is not None and quota["remaining"] <= 0:
                            raise ProbeError("download_quota_exhausted", "上册已完成，但剩余额度不足以下载下册。")
                    self.tell("search", f"正在核对《化工原理》第四版{volume}……")
                    payload = read_json(client.post(origin + "/eapi/book/search", data={
                        "message": isbn, "extensions[]": "pdf", "e": "1", "limit": "5", "page": "1"}))
                    matches = [b for b in payload.get("books", []) if str(b.get("id")) == str(expected_id)
                               and str(b.get("extension", "")).lower() == "pdf"]
                    if len(matches) != 1:
                        raise ProbeError("book_not_confirmed", "搜索未返回唯一的已核对教材记录，未请求文件。")
                    book = matches[0]
                    detail = read_json(client.get(origin + f"/eapi/book/{book['id']}/{book['hash']}"))
                    metadata = detail.get("book", {})
                    if detail.get("success") != 1 or str(metadata.get("id")) != str(expected_id):
                        raise ProbeError("detail_mismatch", "详情与目标记录不符，未请求文件。")
                    if metadata.get("deleted") or metadata.get("active") == 0:
                        raise ProbeError("book_unavailable", "详情显示文件不可用，已停止。")
                    row = {"volume": volume, "isbn": isbn, "record_id": expected_id,
                           "title": metadata.get("title"), "declared_bytes": metadata.get("filesize"),
                           "download_attempted": True, "http_file_complete": False, "book_complete": None}
                    self.report["books"].append(row)
                    self.tell("file_link", f"正在请求{volume}文件地址（本册不自动重试）……")
                    result = read_json(client.get(origin + f"/eapi/book/{book['id']}/{book['hash']}/file"))
                    link = result.get("file", {}).get("downloadLink") or result.get("downloadLink") or result.get("url") or result.get("link")
                    if not isinstance(link, str) or not link:
                        raise ProbeError("missing_download_link", "文件接口未提供下载地址，需继续核对接口响应结构。")
                    def progress(size, total):
                        row["received_bytes"] = size
                        text = f"正在下载{volume}：{size / 1048576:.1f} MiB"
                        if total:
                            text += f" / {total / 1048576:.1f} MiB"
                        self.tell("downloading", text)

                    def observe(data):
                        row.setdefault("transport_observations", []).append(data)
                        self.save()

                    downloader = {"httpx": transfer, "curl": curl_transfer, "requests": requests_transfer}[
                        getattr(self, "transport", "httpx")]
                    resolved_link = urljoin(origin + "/", link)
                    row["file_link_host"] = urlsplit(resolved_link).hostname
                    self.tell("transfer_start", f"已取得{volume}地址，正在启动文件传输……")
                    row.update(downloader(client, resolved_link, destination,
                                        int(metadata.get("filesize") or 0), progress, self.cancelled, observe))
                    self.tell("pdf_checked", f"{volume}已下载并通过 PDF 结构检查，共 {row['pages']} 页。")
                    time.sleep(1)
                if all(row.get("book_complete") is True for row in self.report["books"]):
                    self.report["state"] = "complete"
                    self.tell("content_checked", "已复用上下册核验文件，哈希未变。")
                else:
                    self.report["state"] = "files_downloaded_pending_review"
                    self.tell("pending_content_review", "上下册已下载。等待 Agent 核对封面、版次、目录与末页。")
        except ProbeError as exc:
            self.report.update(state="failed", error_category=exc.code)
            self.tell("stopped", exc.public_message)
        except httpx.HTTPError as exc:
            self.report.update(state="failed", error_category=type(exc).__name__)
            self.tell("stopped", f"网络请求失败（{type(exc).__name__}），未回显请求地址或凭据。")
        except Exception as exc:
            self.report.update(state="failed", error_category=type(exc).__name__)
            self.tell("stopped", f"本地验证中止（{type(exc).__name__}），需检查实现。")
        finally:
            email = password = ""
            self.events.put(None)

    def poll(self):
        try:
            while True:
                event = self.events.get_nowait()
                if event is None:
                    self.running = False
                    if self.cancelled.is_set():
                        self.root.destroy()
                        return
                    self.button.state(["!disabled"])
                else:
                    self.status.set(event)
        except queue.Empty:
            pass
        self.root.after(200, self.poll)

    def close(self):
        self.password.set("")
        self.email.set("")
        self.cancelled.set()
        if self.running:
            self.status.set("正在停止当前请求并清理临时文件，请稍候……")
        else:
            if self.report["state"] == "waiting_credentials":
                self.report.update(state="cancelled", phase="closed_before_login")
                self.save()
            self.root.destroy()


class HeadlessJob:
    """复用同一业务流程，以加密配置直接运行，不创建账号输入窗口。"""
    save = LocalApp.save
    tell = LocalApp.tell
    work = LocalApp.work

    def __init__(self, transport="requests"):
        self.transport = transport
        self.previous_books = prior_books()
        self.events, self.cancelled = queue.Queue(), threading.Event()
        self.report = {"checked_on": local_date(), "state": "running",
                       "authenticated": False, "books": [], "credential_storage": "windows_current_user_dpapi"}

    def run(self):
        try:
            credentials = load_local_login()
            self.report["origin"] = credentials["origin"]
            self.tell("login", "正在使用本机加密配置验证登录……")
            self.work(credentials["origin"], credentials["email"], credentials["password"])
            credentials.clear()
        except ProbeError as exc:
            self.report.update(state="failed", error_category=exc.code)
            self.tell("stopped", exc.public_message)
        except Exception as exc:
            self.report.update(state="failed", error_category=type(exc).__name__)
            self.tell("stopped", "读取本机配置失败，未回显配置内容。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke-ui", action="store_true", help="只启动窗口并自动关闭，不发起网络请求")
    parser.add_argument("--saved-login", action="store_true", help="使用当前 Windows 用户加密配置直接验证")
    parser.add_argument("--transport", choices=("httpx", "curl", "requests"), default="requests", help="文件传输实现")
    args = parser.parse_args()
    if args.saved_login:
        HeadlessJob(args.transport).run()
    else:
        window = tk.Tk()
        app = LocalApp(window)
        if args.smoke_ui:
            window.after(500, window.destroy)
        window.mainloop()
