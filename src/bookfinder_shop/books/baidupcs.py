"""经扫码验证的根目录 CLI 适配；仅操作配置的交付目录，不启动第三方 HTTP 服务。"""

import logging
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath

from .bdpan import BdpanClient, DeliveryError

logger = logging.getLogger(__name__)


class BaiduPCSClient(BdpanClient):
    def __init__(self, executable, config_directory, *, directory="/王大猪/找书商铺", **kwargs):
        super().__init__(executable, **kwargs)
        self.config_directory = Path(config_directory).resolve()
        root = PurePosixPath(directory)
        if (
            not directory.startswith("/")
            or directory == "/"
            or root.as_posix() != directory
            or ".." in root.parts
            or any(ord(c) < 32 for c in directory)
            or re.search(r'[\\:*?"<>|\[\]]', directory)
        ):
            raise DeliveryError("NOT_CONFIGURED", "网盘交付目录配置无效")
        self.directory = directory
        self.publication_scope = "baidupcs:" + directory

    def _remote(self, name):
        self._path(name)
        if "[" in name or "]" in name:
            raise DeliveryError("INVALID_INPUT", "文件名不能包含 CLI 通配符")
        return self.directory + "/" + name

    def _run(self, command, *args, read_only=False):
        environment = dict(os.environ)
        environment.update(
            {
                "BAIDUPCS_GO_CONFIG_DIR": str(self.config_directory),
                "BAIDUPCS_GO_VERBOSE": "0",
            }
        )
        for attempt in range(1, 3 if read_only else 2):
            started = time.monotonic()
            try:
                result = self.runner(
                    [self.executable, command, *map(str, args)],
                    capture_output=True,
                    timeout=self.timeout,
                    check=False,
                    stdin=subprocess.DEVNULL,
                    env=environment,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            except (OSError, subprocess.TimeoutExpired):
                logger.warning("baidupcs.failed command=%s attempt=%s", command, attempt)
                if read_only and attempt == 1:
                    time.sleep(0.2)
                    continue
                raise DeliveryError("CLI_TIMEOUT", "根目录网盘工具请求未完成") from None
            logger.info(
                "baidupcs.completed command=%s elapsed_ms=%s exit_code=%s",
                command,
                round((time.monotonic() - started) * 1000),
                result.returncode,
            )
            try:
                text = result.stdout.decode("utf-8-sig")
            except UnicodeError:
                text = result.stdout.decode("gb18030", errors="replace")
            text = re.sub(r"\x1b\[[0-9;]*m", "", text)
            code = re.search(r"(?:错误|代码|errno|error_code)[:：=\s]+(-?\d+)", text)
            if code:
                number = int(code[1])
                if command == "meta" and number in {31066, -9}:
                    return None
                logger.warning("baidupcs.rejected command=%s upstream_code=%s", command, number)
                if number in {31045, -6, 111}:
                    raise DeliveryError(
                        "AUTH_REQUIRED",
                        "根目录网页登录会话失效，请重新扫码登录",
                        upstream_code=number,
                    )
                raise DeliveryError(
                    "CLI_REJECTED",
                    "根目录工具拒绝请求，请核对会话和服务状态",
                    upstream_code=number,
                )
            if result.returncode:
                raise DeliveryError("CLI_FAILED", "根目录网盘工具执行失败")
            return text

    @staticmethod
    def _field(text, label):
        value = re.search(r"(?m)^\s*" + re.escape(label) + r"\s+([^\r\n]+)", text or "")
        return value[1].strip() if value else None

    def ensure_login(self):
        text = self._run("who", read_only=True)
        if not re.search(r"当前帐号 uid:\s*[1-9]\d*", text):
            raise DeliveryError("AUTH_REQUIRED", "请先完成根目录工具的独立扫码登录")
        directory = self._run("meta", self.directory, read_only=True)
        if directory is None:
            self._run("mkdir", self.directory)
            directory = self._run("meta", self.directory, read_only=True)
        if self._field(directory, "目录路径") != self.directory:
            raise DeliveryError("DIRECTORY_UNAVAILABLE", "未确认指定网盘交付目录")

    def stat(self, remote):
        path = self._remote(remote)
        text = self._run("meta", path, read_only=True)
        if text is None:
            return None
        fsid = self._field(text, "fs_id")
        size = self._field(text, "文件大小")
        mtime = self._field(text, "修改日期")
        if (
            self._field(text, "文件路径") != path
            or not fsid
            or not fsid.isdigit()
            or not size
            or not re.match(r"^\d+,", size)
            or not mtime
        ):
            raise DeliveryError("INVALID_RESPONSE", "根目录工具未返回完整的目标文件信息")
        return {
            "fsid": fsid,
            "size": int(size.split(",")[0]),
            "server_mtime": mtime,
            "isdir": False,
            "path": path,
        }

    def upload(self, local, remote):
        self._remote(remote)
        if local.name != remote:
            raise DeliveryError("INVALID_INPUT", "上传文件名与目标书名不一致")
        # 禁止覆盖，禁用 CLI 内部重试；随后由发布模块重新查询远端信息。
        # 此账号实测普通上传成功；旧秒传路径会失败，因此关闭秒传且限制为单文件单线程。
        self._run(
            "upload",
            "--retry",
            "0",
            "--policy",
            "skip",
            "--norapid",
            "-p",
            "1",
            "-l",
            "1",
            local.resolve(),
            self.directory,
        )

    def download(self, remote, local):
        path = self._remote(remote)
        if local.exists():
            raise DeliveryError("LOCAL_CONFLICT", "下载目标已存在，未覆盖")
        with tempfile.TemporaryDirectory(dir=local.parent) as name:
            self._run("download", "--retry", "0", "-p", "1", "-l", "1", "--saveto", name, path)
            matches = [p for p in Path(name).rglob(remote) if p.is_file()]
            if len(matches) != 1:
                raise DeliveryError("INVALID_RESPONSE", "根目录工具没有生成唯一的下载文件")
            # 用独占创建导出到调用方位置，避免先检查再覆盖的竞争；哈希由发布模块校验。
            import shutil

            with matches[0].open("rb") as source, local.open("xb") as output:
                shutil.copyfileobj(source, output)

    def share(self, remote, period):
        text = self._run("share", "set", "--period", str(period), self._remote(remote))
        link = re.search(r"https://pan\.baidu\.com/s/[A-Za-z0-9_-]+", text)
        pwd = re.search(r"密码[:：]\s*([A-Za-z0-9]{4})\b", text)
        if not link or not pwd:
            raise DeliveryError("INVALID_RESPONSE", "根目录工具没有返回有效分享结果")
        return {"link": link[0], "pwd": pwd[1]}
