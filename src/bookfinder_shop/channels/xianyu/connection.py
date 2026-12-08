"""单一读取协程分发回执和推送，长任务不占用 WebSocket 读取权。"""

import asyncio
import json

from .protocol import ChannelError, frame


class Connection:
    def __init__(self, ws, on_push, telemetry):
        self.ws, self.on_push, self.telemetry = ws, on_push, telemetry
        self.pending = {}
        self.pushes = asyncio.Queue(maxsize=200)
        self.reader = self.consumer = self.heartbeat = None

    async def start(self):
        self.reader = asyncio.create_task(self.read())
        self.consumer = asyncio.create_task(self.consume())
        self.heartbeat = asyncio.create_task(self.beat())

    async def activate(self, registration, synchronization):
        # 注册成功与传输层心跳是不同事实，只有注册回执成功才能继续初始化。
        await self.request(registration)
        await self.ws.send(json.dumps(synchronization))
        return await self.request(frame("/!"))

    async def request(self, value):
        mid = value["headers"]["mid"]
        future = asyncio.get_running_loop().create_future()
        self.pending[mid] = future
        attempted = False
        try:
            attempted = True
            await self.ws.send(json.dumps(value))
            result = await asyncio.wait_for(future, 20)
            body = result.get("body", {})
            code = result.get("code", body.get("code") if isinstance(body, dict) else None)
            if code not in (0, 200, "0", "200"):
                raise ChannelError("PLATFORM_MESSAGE_REJECTED")
            if isinstance(body, dict) and body.get("code") not in (None, 0, 200, "0", "200"):
                raise ChannelError("PLATFORM_MESSAGE_REJECTED")
            return result
        except (TimeoutError, OSError) as exc:
            raise ChannelError("MESSAGE_RESULT_UNKNOWN", uncertain=attempted) from exc
        except ChannelError:
            raise
        except Exception as exc:
            raise ChannelError("MESSAGE_RESULT_UNKNOWN", uncertain=attempted) from exc
        finally:
            self.pending.pop(mid, None)

    async def read(self):
        try:
            async for raw in self.ws:
                value = json.loads(raw)
                mid = value.get("headers", {}).get("mid")
                if mid in self.pending and "syncPushPackage" not in value.get("body", {}):
                    future = self.pending[mid]
                    if not future.done():
                        future.set_result(value)
                elif "syncPushPackage" in value.get("body", {}):
                    # 队列满时断开并从保存位置恢复，不静默丢消息。
                    self.pushes.put_nowait(value)
                elif value.get("lwp") == "/s/vulcan":
                    await self.ws.send(
                        json.dumps({"code": 200, "headers": value.get("headers", {})})
                    )
        finally:
            for future in tuple(self.pending.values()):
                if not future.done():
                    future.set_exception(ChannelError("CONNECTION_CLOSED", uncertain=True))

    async def consume(self):
        while True:
            value = await self.pushes.get()
            try:
                await self.on_push(value)
                # 业务入库之后才确认推送，失败则不 ACK，交给重连恢复。
                headers = {
                    k: v
                    for k, v in value.get("headers", {}).items()
                    if k in {"mid", "sid", "app-key", "ua", "dt"}
                }
                await self.ws.send(json.dumps({"code": 200, "headers": headers}))
            finally:
                self.pushes.task_done()

    async def beat(self):
        while True:
            await asyncio.sleep(15)
            # 心跳也等待回执，发现僵死连接后交给外层重连。
            await self.request(frame("/!"))

    async def wait(self):
        done, _ = await asyncio.wait(
            [self.reader, self.consumer, self.heartbeat], return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            task.result()
        raise ChannelError("CONNECTION_CLOSED")

    async def close(self):
        for task in (self.reader, self.consumer, self.heartbeat):
            if task:
                task.cancel()
        await asyncio.gather(
            *(t for t in (self.reader, self.consumer, self.heartbeat) if t), return_exceptions=True
        )
