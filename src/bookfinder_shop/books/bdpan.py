"""官方 bdpan CLI 适配器；不读取授权配置、不执行登录或购买、不回显原始响应。"""

import json
import logging
import os
import re
import shutil
import subprocess
import time
import unicodedata
from pathlib import Path
from uuid import uuid4

logger = logging.getLogger(__name__)


class DeliveryError(Exception):
    def __init__(self, code, message, *, retryable=False, upstream_code=None):
        super().__init__(message)
        self.code, self.retryable = code, retryable
        self.upstream_code = upstream_code

    def public(self):
        return {
            "code": self.code,
            "message": str(self),
            "retryable": self.retryable,
            "upstream_code": self.upstream_code,
        }


class BdpanClient:
    def __init__(
        self, executable: str, *, timeout: float = 300, runner=subprocess.run, directory: str = ""
    ):
        if not 1 <= timeout <= 1800:
            raise ValueError("CLI 超时必须为 1～1800 秒")
        # 子目录只允许单层名称，避免调用方逃逸到应用授权目录之外。
        if directory and (
            directory in {".", ".."}
            or directory.startswith(("-", "."))
            or re.search(r'[\\/:*?"<>|\[\]]', directory)
            or directory != directory.strip()
            or len(directory.encode("utf-8")) > 120
            or any(unicodedata.category(c).startswith("C") for c in directory)
        ):
            raise DeliveryError("INVALID_INPUT", "网盘子目录名称无效")
        self.directory = directory
        if directory:
            self.publication_scope = "bdpan:" + directory
        resolved = shutil.which(executable)
        if not resolved:
            raise DeliveryError("NOT_CONFIGURED", "未找到官方 bdpan 可执行文件")
        self.executable, self.timeout, self.runner = resolved, timeout, runner
        self.session_id = f"{int(time.time())}-{uuid4().hex[:6]}"

    @classmethod
    def from_env(cls):
        # 使用项目自己的开关，不修改官方 CLI 的 BDPAN_* 配置和凭据位置。
        if os.getenv("BOOKFINDER_BDPAN_ENABLED", "0") != "1":
            return None
        # 默认使用官方工具；社区路线仅保留为显式配置的实验适配。
        backend = os.getenv("BOOKFINDER_BDPAN_BACKEND", "bdpan")
        if backend == "baidupcs":
            from .baidupcs import BaiduPCSClient

            executable = os.getenv("BOOKFINDER_BAIDUPCS_EXECUTABLE")
            config_directory = os.getenv("BOOKFINDER_BAIDUPCS_CONFIG_DIR")
            if not executable or not config_directory:
                raise DeliveryError("NOT_CONFIGURED", "需要根目录工具路径与独立会话目录")
            return BaiduPCSClient(
                executable,
                config_directory,
                directory=os.getenv("BOOKFINDER_BAIDUPCS_DIRECTORY", "/王大猪/找书商铺"),
                timeout=float(os.getenv("BOOKFINDER_BDPAN_TIMEOUT", "300")),
            )
        if backend != "bdpan":
            raise DeliveryError("NOT_CONFIGURED", "未知的网盘接入方式")
        return cls(
            os.getenv("BOOKFINDER_BDPAN_EXECUTABLE", "bdpan"),
            directory=os.getenv("BOOKFINDER_BDPAN_DIRECTORY", "找书商铺"),
            timeout=float(os.getenv("BOOKFINDER_BDPAN_TIMEOUT", "300")),
        )

    def _call(self, command, *args, read_only=False):
        # 生产程序调用不传用户聊天内容；CLI 只接收这次后台操作的固定说明。
        argv = [
            self.executable,
            command,
            *map(str, args),
            "--json",
            "--no-check-update",
            "--agentname",
            "bookfinder-shop",
            "--session-input",
            "准备网盘分享",
            "--session-id",
            self.session_id,
        ]
        for attempt in range(1, 3 if read_only else 2):
            started = time.monotonic()
            try:
                process = self.runner(
                    argv,
                    capture_output=True,
                    timeout=self.timeout,
                    check=False,
                    stdin=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            except (subprocess.TimeoutExpired, OSError) as exc:
                logger.warning(
                    "bdpan.failed command=%s attempt=%s type=%s",
                    command,
                    attempt,
                    type(exc).__name__,
                )
                if read_only and attempt == 1:
                    time.sleep(0.2)
                    continue
                raise DeliveryError(
                    "CLI_TIMEOUT" if isinstance(exc, subprocess.TimeoutExpired) else "CLI_FAILED",
                    "网盘工具请求未完成，请检查网络和授权状态",
                    retryable=read_only,
                ) from None
            logger.info(
                "bdpan.completed command=%s attempt=%s elapsed_ms=%s exit_code=%s",
                command,
                attempt,
                round((time.monotonic() - started) * 1000),
                process.returncode,
            )
            try:
                value = json.loads(process.stdout.decode("utf-8-sig"))
            except (ValueError, UnicodeError, AttributeError):
                raise DeliveryError("INVALID_RESPONSE", "网盘工具未返回有效 JSON") from None
            # CLI 有时进程返回 0，业务 JSON 仍为失败；两层都必须检查。
            if isinstance(value, dict) and (
                value.get("code", 0) != 0 or value.get("errno", 0) != 0 or value.get("error")
            ):
                code = value.get("errno", value.get("code"))
                raw = str(value.get("error", ""))
                embedded = re.search(r"(?:错误码|errno)[\s:=]*(-?\d+)", raw)
                if embedded:
                    code = int(embedded[1])
                if command == "ls" and (code == -9 or "错误码 -9" in raw):
                    return None
                safe_code = code if type(code) is int else None
                logger.warning("bdpan.rejected command=%s upstream_code=%s", command, safe_code)
                error = {
                    13998: ("APP_NOT_ALLOWED", "应用未获准调用此能力，请核对官方服务权益"),
                    13080: ("ENTITLEMENT_REQUIRED", "网盘服务权益不足，请在官方平台核对"),
                    13081: ("ENTITLEMENT_REQUIRED", "网盘服务权益不足，请在官方平台核对"),
                    -6: ("AUTH_REQUIRED", "网盘授权失效，请通过官方 Skill 重新授权"),
                    111: ("AUTH_REQUIRED", "网盘授权失效，请通过官方 Skill 重新授权"),
                    429: ("RATE_LIMITED", "网盘调用过于频繁，请稍后重试"),
                }.get(safe_code, ("CLI_REJECTED", "网盘拒绝操作，请检查权限、额度及服务权益"))
                raise DeliveryError(*error, upstream_code=safe_code)
            if process.returncode:
                raise DeliveryError("CLI_FAILED", "网盘工具执行失败")
            return value.get("data", value) if isinstance(value, dict) else value

    @staticmethod
    def _path(remote):
        # 文件名允许中文书名；仍只接受应用目录内的单一文件，不开放任意路径。
        if (
            not isinstance(remote, str)
            or len(remote.encode("utf-8")) > 220
            or remote.startswith(("-", "."))
            or re.search(r'[\\/:*?"<>|\[\]]', remote)
            or any(unicodedata.category(c).startswith("C") for c in remote)
            or not remote.endswith((".pdf", ".epub"))
            or remote != remote.strip()
        ):
            raise DeliveryError("INVALID_INPUT", "远端文件名无效，不能包含目录或控制字符")
        return remote

    def _remote(self, remote):
        name = self._path(remote)
        return self.directory + "/" + name if self.directory else name

    def ensure_login(self):
        value = self._call("whoami", read_only=True)
        if not isinstance(value, dict) or not (
            value.get("authenticated") is True and value.get("has_valid_token") is True
        ):
            raise DeliveryError("AUTH_REQUIRED", "请通过官方 Skill 登录脚本完成网盘授权")
        if self.directory:
            rows = self._call("ls", self.directory, read_only=True)
            if rows is None:
                self._call("mkdir", self.directory)
                rows = self._call("ls", self.directory, read_only=True)
            # 官方 ls 对空目录可能返回目录本身，非空目录则返回其内容。
            # 空列表也代表目录存在；不存在已经由上面的 -9 分支单独处理。
            prefix = "/apps/bdpan/" + self.directory
            if not isinstance(rows, list) or any(
                not isinstance(row, dict)
                or not (
                    (row.get("path") == prefix and row.get("isdir"))
                    or str(row.get("path", "")).startswith(prefix + "/")
                )
                for row in rows
            ):
                raise DeliveryError("INVALID_RESPONSE", "未确认网盘发布子目录")

    def stat(self, remote):
        rows = self._call("ls", self._remote(remote), read_only=True)
        if rows is None:
            return None
        if not isinstance(rows, list) or len(rows) != 1:
            raise DeliveryError("INVALID_RESPONSE", "未取得唯一的网盘目标文件")
        if rows[0].get("path") != "/apps/bdpan/" + self._remote(remote):
            raise DeliveryError("INVALID_RESPONSE", "网盘返回的路径不在本次目标范围内")
        return rows[0]

    def upload(self, local: Path, remote):
        self._call("upload", local.resolve(), self._remote(remote))

    def download(self, remote, local: Path):
        if local.exists():
            raise DeliveryError("LOCAL_CONFLICT", "下载目标已存在，未覆盖")
        self._call("download", self._remote(remote), local.resolve())

    def share(self, remote, period):
        value = self._call("share", self._remote(remote), "--period", period)
        # 只接受官方返回的真实分享链接，不拼接或使用本人查看入口代替。
        if (
            not isinstance(value, dict)
            or not re.fullmatch(
                r"https://pan\.baidu\.com/s/[A-Za-z0-9_-]+", str(value.get("link", ""))
            )
            or value.get("period") != period
            or not isinstance(value.get("pwd", ""), str)
        ):
            raise DeliveryError("INVALID_RESPONSE", "分享结果缺少有效链接或期限")
        return {"link": value["link"], "pwd": value.get("pwd", "")}
