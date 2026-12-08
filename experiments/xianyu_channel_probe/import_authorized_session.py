"""仅用于已获用户明确授权的本机会话对照，不是自动浏览器登录方案。

浏览器通过官方 CUA 读取当前闲鱼账号，stdin 传入；凭据不经过命令行或明文文件。
"""

import asyncio
import json
import sys
from pathlib import Path

from bookfinder_shop.channels.xianyu.protocol import ChannelError
from bookfinder_shop.channels.xianyu.session import Session, atomic_private


async def import_session(directory, payload):
    cookies = payload.get("cookies")
    agent = payload.get("user_agent")
    if not isinstance(cookies, list) or not cookies or len(cookies) > 200:
        raise ChannelError("INVALID_COOKIE_INPUT")
    if (
        not isinstance(agent, str)
        or not agent.isascii()
        or not 1 <= len(agent) <= 512
        or any(c in agent for c in "\r\n")
    ):
        raise ChannelError("INVALID_USER_AGENT")
    values = []
    for cookie in cookies:
        if not isinstance(cookie, dict):
            raise ChannelError("INVALID_COOKIE_INPUT")
        domain = str(cookie.get("domain", "")).lstrip(".").lower()
        if domain != "goofish.com" and not domain.endswith(".goofish.com"):
            raise ChannelError("UNAUTHORIZED_COOKIE_DOMAIN")
        value = {
            k: cookie.get(k, "/" if k == "path" else "")
            for k in ("name", "value", "domain", "path")
        }
        if any(not isinstance(v, str) or any(c in v for c in "\r\n") for v in value.values()):
            raise ChannelError("INVALID_COOKIE_INPUT")
        if not value["name"] or not value["path"].startswith("/"):
            raise ChannelError("INVALID_COOKIE_INPUT")
        values.append(value)
    identities = {v["value"] for v in values if v["name"] == "unb" and v["value"]}
    session = Session(directory)
    try:
        # 此次只授权同一个卖家号对照；不能把其他浏览器账号覆盖进来。
        if not session.account or identities != {session.account}:
            raise ChannelError("SELLER_ACCOUNT_MISMATCH")
        previous = Path(directory) / "session.enc"
        backup = Path(directory) / "session.before-browser-import.enc"
        if not backup.exists():
            atomic_private(backup, previous.read_bytes())
        session.client.cookies.clear()
        for value in values:
            session.client.cookies.set(**value)
        session.client.headers["User-Agent"] = agent
        # 保留待验证状态，只有实际获取聊天 Token 后才由连接器解除。
        session.save()
        return {"saved_encrypted": True, "same_seller_verified": True, "cookie_count": len(values)}
    finally:
        await session.close()


def main():
    directory = Path(__file__).resolve().parents[2] / ".local" / "xianyu"
    try:
        # 输入体设上限，禁止把无限数据或整份浏览器资料灌入。
        raw = sys.stdin.buffer.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ChannelError("INPUT_TOO_LARGE")
        result = asyncio.run(import_session(directory, json.loads(raw)))
        print(json.dumps(result))
    except Exception as exc:
        print(
            json.dumps(
                {
                    "saved_encrypted": False,
                    "error_code": exc.code if isinstance(exc, ChannelError) else "IMPORT_FAILED",
                }
            )
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
