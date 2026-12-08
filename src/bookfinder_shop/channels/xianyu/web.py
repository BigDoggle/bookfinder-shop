"""店主专用状态与扫码入口，沿用工作台的同源口令保护。"""

import asyncio
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel

from .protocol import ChannelError


class Resolution(BaseModel):
    action: str


def install(app):
    def runtime(request):
        channel = getattr(request.app.state, "xianyu", None)
        if channel is None:
            raise HTTPException(409, "闲鱼通道未启用，先设置 BOOKFINDER_XIANYU_ENABLED=1")
        return channel

    @app.get("/api/channels/xianyu")
    async def status(request: Request):
        channel = getattr(request.app.state, "xianyu", None)
        if channel is None:
            return {"enabled": False, "state": "DISABLED", "problems": []}
        problems = await asyncio.to_thread(channel.store.problems, channel.session.account)
        counts = await asyncio.to_thread(channel.store.counts, channel.session.account)
        orders = await asyncio.to_thread(channel.payments.status) if channel.payments else []
        return {
            **channel.status(),
            "problems": problems,
            "message_counts": counts,
            "orders": orders,
            "listings": await asyncio.to_thread(channel.payments.listings.status)
            if channel.payments
            else [],
        }

    @app.post("/api/channels/xianyu/login")
    async def login(request: Request):
        channel = runtime(request)
        try:
            await channel.begin_login()
        except ChannelError as exc:
            raise HTTPException(409, exc.code) from None
        return channel.status()

    @app.get("/api/channels/xianyu/qr")
    async def qr(request: Request):
        channel = runtime(request)
        if not channel.qr:
            raise HTTPException(404, "暂无有效二维码，请重新生成")
        return Response(channel.qr, media_type="image/png")

    @app.get("/api/channels/xianyu/verification")
    async def verification(request: Request):
        channel = runtime(request)
        url = channel.session.official_verification_url(channel.session.verification_url)
        if not url:
            raise HTTPException(404, "平台未提供可用的官方验证入口")
        # 带签名的验证地址只在已认证店主的重定向中使用，不返回到状态 JSON 或日志。
        return RedirectResponse(url, status_code=303)

    @app.post("/api/channels/xianyu/reconnect")
    async def reconnect(request: Request):
        channel = runtime(request)
        try:
            await channel.reconnect()
        except ChannelError as exc:
            raise HTTPException(409, exc.code) from None
        return channel.status()

    @app.post("/api/channels/xianyu/messages/{oid}/resolve")
    async def resolve(oid: UUID, body: Resolution, request: Request):
        channel = runtime(request)
        try:
            await asyncio.to_thread(
                channel.store.resolve, channel.session.account, oid, body.action
            )
        except (ValueError, LookupError) as exc:
            raise HTTPException(409, str(exc)) from None
        channel.telemetry.emit("xianyu.message_resolved", outbox_id=str(oid), action=body.action)
        return {"accepted": True}
