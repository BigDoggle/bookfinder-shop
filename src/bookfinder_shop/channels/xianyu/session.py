"""纯 HTTP 扫码和会话维护；不会运行浏览器、打印 Cookie 或发布商品。"""

import asyncio
import io
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import qrcode
from cryptography.fernet import Fernet

from .protocol import ChannelError, LoginRequired, check_api, now_ms, sign

ORIGIN = "https://www.goofish.com"
PASSPORT = "https://passport.goofish.com"
API = "https://h5api.m.goofish.com/h5"
logger = logging.getLogger("bookfinder.xianyu.session")
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)


def atomic_private(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        os.chmod(temporary, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class Session:
    def __init__(self, directory, *, transport=None):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        key_path = self.directory / "session.key"
        # 密钥留在受限主机文件，不进入 PG、页面、日志或发布包。
        # 它不能防止主机管理员同时读取密钥与密文。
        if not key_path.exists():
            try:
                with key_path.open("xb") as handle:
                    os.chmod(key_path, 0o600)
                    handle.write(Fernet.generate_key())
            except FileExistsError:
                pass
        self.cipher = Fernet(key_path.read_bytes())
        self.client = httpx.AsyncClient(
            transport=transport,
            timeout=20,
            follow_redirects=False,
            headers={"User-Agent": UA, "Origin": ORIGIN, "Referer": ORIGIN + "/"},
        )
        self.lock = asyncio.Lock()
        self.device = uuid4().hex
        self.since = now_ms()
        self.verification_url = None
        self.restore()

    @staticmethod
    def official_verification_url(value):
        if not isinstance(value, str) or any(c in value for c in "\r\n"):
            return None
        try:
            url = urlsplit(value)
            if (
                url.scheme == "https"
                and url.hostname
                and (url.hostname == "goofish.com" or url.hostname.endswith(".goofish.com"))
                and not url.username
                and not url.password
                and url.port in (None, 443)
            ):
                return value
        except ValueError:
            pass
        return None

    @property
    def user_agent(self):
        return self.client.headers["User-Agent"]

    @property
    def account(self):
        values = [c.value for c in self.client.cookies.jar if c.name == "unb"]
        return values[-1] if values else None

    def cookie(self, name):
        values = [
            c.value for c in self.client.cookies.jar if c.name == name and "goofish.com" in c.domain
        ]
        return values[-1] if values else ""

    def restore(self):
        path = self.directory / "session.enc"
        if not path.exists():
            return
        try:
            value = json.loads(self.cipher.decrypt(path.read_bytes()))
            self.device, self.since = value["device"], value["since"]
            user_agent = value.get("user_agent", UA)
            if (
                not isinstance(user_agent, str)
                or not user_agent.isascii()
                or any(c in user_agent for c in "\r\n")
            ):
                raise ValueError("INVALID_USER_AGENT")
            self.client.headers["User-Agent"] = user_agent
            self.verification_url = self.official_verification_url(value.get("verification_url"))
            self.client.cookies.clear()
            for cookie in value["cookies"]:
                self.client.cookies.set(**cookie)
        except Exception as exc:
            raise ChannelError("SESSION_STORE_UNREADABLE") from exc

    def save(self):
        value = {
            "device": self.device,
            "since": self.since,
            "user_agent": self.user_agent,
            "verification_url": self.verification_url,
            "cookies": [
                {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
                for c in self.client.cookies.jar
            ],
        }
        atomic_private(
            self.directory / "session.enc", self.cipher.encrypt(json.dumps(value).encode())
        )

    async def response(self, method, url, **kwargs):
        try:
            result = await self.client.request(method, url, **kwargs)
            result.raise_for_status()
            value = result.json()
            if not isinstance(value, dict):
                raise ValueError("INVALID_RESPONSE")
            return value
        except (httpx.HTTPError, ValueError) as exc:
            raise ChannelError("HTTP_REQUEST_FAILED") from exc

    async def signed(self, api, value):
        async with self.lock:
            data = json.dumps(value, separators=(",", ":"))
            for attempt in range(2):
                timestamp = str(now_ms())
                params = {
                    "jsv": "2.7.2",
                    "appKey": "34839810",
                    "t": timestamp,
                    "v": "1.0",
                    "type": "originaljson",
                    "dataType": "json",
                    "api": api,
                    "accountSite": "xianyu",
                    "sessionOption": "AutoLoginOnly",
                    "sign": sign(timestamp, self.cookie("_m_h5_tk").split("_")[0], data),
                }
                result = await self.response(
                    "POST", f"{API}/{api}/1.0/", params=params, data={"data": data}
                )
                # Set-Cookie 更新由 HTTP 会话接收，原子保存后才报告成功。
                self.save()
                try:
                    checked = check_api(result)
                    return checked
                except LoginRequired:
                    self.verification_url = self.official_verification_url(
                        result.get("data", {}).get("url")
                    )
                    self.save()
                    raise
                except ChannelError as exc:
                    if exc.code != "REQUEST_TOKEN_EXPIRED" or attempt:
                        raise
            raise ChannelError("REQUEST_TOKEN_EXPIRED")

    async def token(self):
        if not self.account:
            raise LoginRequired("LOGIN_REQUIRED")
        if not self.device.endswith("-" + self.account):
            # 与网页协议一致：保留已生成的 UUID，只规范格式并绑定当前账号。
            # 不是遇到验证后不断更换设备身份。
            self.device = str(UUID(self.device)).upper() + "-" + self.account
        if not self.cookie("_m_h5_tk"):
            # 手机扫码建立账号会话，不一定同时建立 MTOP 请求令牌。
            # 导航接口首次 TOKEN_EMPTY 会正常下发令牌，再签名重试一次。
            await self.signed("mtop.idle.web.user.page.nav", {})
        result = await self.signed(
            "mtop.taobao.idlemessage.pc.login.token",
            {
                "appKey": "444e9908a51d1cb236a27862abc769c9",
                "deviceId": self.device,
            },
        )
        token = result.get("data", {}).get("accessToken")
        if not token:
            raise ChannelError("MISSING_IM_TOKEN")
        # 普通导航/商品请求成功不能解除聊天验证；只认真实取得 IM Token。
        self.verification_url = None
        self.save()
        return token

    async def begin_login(self):
        self.client.cookies.clear()
        self.verification_url = None
        self.device, self.since = uuid4().hex, now_ms()
        # 不伪造设备挑战、不自动处理验证码；要求验证时停止并告知店主。
        try:
            async with self.lock:
                await self.client.get(
                    PASSPORT + "/mini_login.htm",
                    params={
                        "lang": "zh_cn",
                        "appName": "xianyu",
                        "appEntrance": "web",
                        "styleType": "vertical",
                        "qrCodeFirst": "true",
                        "isMobile": "false",
                    },
                )
                params = {
                    "appName": "xianyu",
                    "fromSite": "77",
                    "appEntrance": "web",
                    "_csrf_token": self.cookie("XSRF-TOKEN"),
                    "lang": "zh_CN",
                    "isMobile": "false",
                    "umidTag": "SERVER",
                }
                result = await self.response(
                    "GET", PASSPORT + "/newlogin/qrcode/generate.do", params=params
                )
                data = result.get("content", {}).get("data", {})
                if not all(k in data for k in ("codeContent", "t", "ck")):
                    raise LoginRequired("QR_GENERATION_REQUIRES_VERIFICATION")
                output = io.BytesIO()
                qrcode.make(data["codeContent"]).save(output, format="PNG")
                return output.getvalue(), {**params, "t": str(data["t"]), "ck": data["ck"]}
        except httpx.HTTPError as exc:
            raise ChannelError("QR_GENERATION_FAILED") from exc

    async def poll_login(self, params):
        async with self.lock:
            result = await self.response(
                "POST", PASSPORT + "/newlogin/qrcode/query.do", data=params
            )
            data = result.get("content", {}).get("data", {})
            status = data.get("qrCodeStatus")
            # 仅记录状态枚举和结构存在性，登录令牌与完整响应绝不能进入日志。
            safe_status = str(status)
            if not re.fullmatch(r"[A-Z_]{1,40}|\d{1,4}", safe_status):
                safe_status = "UNKNOWN"
            (logger.debug if status in {"NEW", "SCANNED", "SCANED"} else logger.warning)(
                "xianyu.qr_polled status=%s has_account=%s has_error=%s",
                safe_status,
                bool(self.account),
                bool(result.get("content", {}).get("errorCode") or data.get("errorCode")),
            )
            if status == "EXPIRED":
                raise LoginRequired("QR_EXPIRED")
            if status != "CONFIRMED":
                # 平台两种拼写都出现过，SCANED 仍是等待手机确认，不是风控失败。
                if status not in ("NEW", "SCANNED", "SCANED"):
                    raise LoginRequired("ACCOUNT_VERIFICATION_REQUIRED")
                return False
            token = data.get("token") or data.get("lgToken")
            if token:
                await self.response(
                    "POST",
                    PASSPORT + "/login_token/login.do",
                    params={
                        "token": token,
                        "subFlow": "DIALOG_CHECK_LOGIN_RPC",
                        "nextCode": "0018",
                        "bizScene": "qrcode",
                        "confirm": "true",
                    },
                )
            if not self.account:
                raise LoginRequired("LOGIN_CONFIRMATION_INCOMPLETE")
            self.save()
            return True

    async def upload(self, path):
        async with self.lock:
            with Path(path).open("rb") as handle:
                result = await self.response(
                    "POST",
                    "https://stream-upload.goofish.com/api/upload.api",
                    params={"floderId": "0", "appkey": "xy_chat", "_input_charset": "utf-8"},
                    files={"file": ("cover.jpg", handle, "image/jpeg")},
                )
            self.save()
        value = result.get("object", {})
        if not value.get("url"):
            raise ChannelError("IMAGE_UPLOAD_REJECTED")
        return value["url"]

    async def download_image(self, url):
        host = urlsplit(url)
        if (
            host.scheme != "https"
            or not host.hostname
            or host.username
            or host.password
            or host.port not in (None, 443)
        ):
            raise ChannelError("INVALID_MEDIA_URL")
        if not any(
            host.hostname == d or host.hostname.endswith("." + d)
            for d in ("alicdn.com", "goofish.com", "taobaocdn.com")
        ):
            raise ChannelError("UNTRUSTED_MEDIA_HOST")
        # 独立无凭据客户端，禁止重定向和任意主机，避免泄露登录态或 SSRF。
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            async with client.stream("GET", url) as response:
                if response.status_code != 200:
                    raise ChannelError("MEDIA_FETCH_FAILED")
                data = bytearray()
                async for block in response.aiter_bytes():
                    data.extend(block)
                    if len(data) > 10 * 1024**2:
                        raise ChannelError("MEDIA_TOO_LARGE")
                return bytes(data)

    async def close(self):
        await self.client.aclose()
