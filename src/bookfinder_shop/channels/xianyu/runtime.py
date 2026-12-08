"""同进程常驻连接器；仅传递消息，不运行第二套客服 Agent。"""

import asyncio
import os
import time
from dataclasses import replace
from uuid import uuid5

import websockets

from .admission import Admission
from .connection import Connection
from .payments import PaymentCoordinator, order_hints
from .protocol import (
    ChannelError,
    LoginRequired,
    decode,
    frame,
    history_message,
    incoming,
    message_body,
    notification_chats,
    now_ms,
    registration,
    sync_frame,
)
from .repository import ChannelRepository
from .session import Session


class XianyuRuntime:
    def __init__(self, repo, service, media, telemetry, directory, *, sending=False, session=None):
        self.repo, self.service, self.media, self.telemetry = repo, service, media, telemetry
        self.store = ChannelRepository(repo)
        self.session = session or Session(directory)
        self.sending = sending
        self.shipping_enabled = os.getenv("BOOKFINDER_XIANYU_SHIPPING", "0") == "1"
        self.pricing_enabled = os.getenv("BOOKFINDER_XIANYU_PRICING", "0") == "1"
        self.relisting_enabled = os.getenv("BOOKFINDER_XIANYU_RELISTING", "0") == "1"
        self.unit_cents = int(os.getenv("BOOKFINDER_XIANYU_UNIT_CENTS", "100"))
        if not 1 <= self.unit_cents <= 10000:
            raise ValueError("找书单价必须为 1 至 10000 分")
        self.state, self.error = "NEEDS_LOGIN", None
        self.connection = None
        self.task = self.login_task = None
        self.qr = None
        self.lock_conn = None
        self.login_guard = asyncio.Lock()
        self.payments = None
        self.payment_task = None
        self.input_task = None
        listings = {
            x.strip() for x in os.getenv("BOOKFINDER_XIANYU_ITEM_IDS", "").split(",") if x.strip()
        }
        order_only = {
            x.strip()
            for x in os.getenv("BOOKFINDER_XIANYU_ORDER_ONLY_ITEM_IDS", "").split(",")
            if x.strip()
        }
        if any(not x.isdigit() for x in listings | order_only):
            raise ValueError("闲鱼商品 ID 必须是数字")
        # 聊天准入不依赖付款开关；空白名单默认拒绝全部消息。
        self.admission = Admission(self, listings, order_only)
        self.accept_since_ms = None
        self.service.channel_guard = self.can_process
        if os.getenv("BOOKFINDER_XIANYU_PAYMENTS", "0") == "1":
            if not self.admission.allowed:
                raise ValueError("付款核验需要配置有效的闲鱼商品 ID 白名单")
            self.payments = PaymentCoordinator(self, self.admission.allowed)

    def status(self):
        return {
            "enabled": True,
            "state": self.state,
            "error_code": self.error,
            "sending_enabled": self.sending,
            "qr_available": self.qr is not None,
            "verification_available": bool(self.session.verification_url),
            "payments_enabled": self.payments is not None,
            "admission_product_count": len(self.admission.allowed),
            "admission_active_product_count": len(self.admission.active),
            "admission_order_only_product_count": len(self.admission.order_only),
            "shipping_enabled": self.shipping_enabled and self.payments is not None,
            "pricing_enabled": self.pricing_enabled and self.payments is not None,
            "relisting_enabled": self.relisting_enabled and self.payments is not None,
        }

    def set_state(self, state, code=None):
        if code and state in {"NEEDS_LOGIN", "NEEDS_VERIFICATION"}:
            self.recovery_notice = True
        if (self.state, self.error) != (state, code):
            self.state, self.error = state, code
            self.telemetry.emit(
                "xianyu.state_changed",
                state=state,
                code=code,
                level="ERROR"
                if code and state in {"NEEDS_LOGIN", "NEEDS_VERIFICATION"}
                else "WARNING"
                if code
                else "INFO",
            )
            if state == "ONLINE" and getattr(self, "recovery_notice", False):
                self.recovery_notice = False
                self.telemetry.emit("xianyu.connection_recovered", notify=True, state=state)

    async def start(self):
        # PG 会话锁涵盖登录管理和连接；同账号/目录首版只允许一个服务实例。
        self.lock_conn = await asyncio.to_thread(self.repo.try_lock, "channel:xianyu:primary")
        if self.lock_conn is None:
            raise ChannelError("CHANNEL_ALREADY_RUNNING")
        if self.session.account:
            await self.prepare_admission()
            await asyncio.to_thread(self.store.recover, self.session.account)
            if self.session.verification_url:
                self.set_state("NEEDS_VERIFICATION", "ACCOUNT_VERIFICATION_REQUIRED")
            else:
                self.task = asyncio.create_task(self.run())
        self.telemetry.emit(
            "xianyu.started", sending_enabled=self.sending, sync_since=self.session.since
        )
        if self.payments:
            self.payment_task = asyncio.create_task(self.payments.loop())
        self.input_task = asyncio.create_task(self.recover_inputs())

    async def stop_connection(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def begin_login(self):
        async with self.login_guard:
            await self._begin_login()

    async def _begin_login(self):
        if self.login_task and not self.login_task.done():
            raise ChannelError("LOGIN_ALREADY_PENDING")
        await self.stop_connection()
        self.qr = None
        self.set_state("LOGIN_STARTING")
        try:
            self.qr, params = await self.session.begin_login()
        except ChannelError as exc:
            self.set_state("NEEDS_LOGIN", exc.code)
            raise
        self.set_state("WAITING_FOR_SCAN")
        self.login_task = asyncio.create_task(self.poll_login(params))

    async def reconnect(self):
        async with self.login_guard:
            if self.login_task and not self.login_task.done():
                raise ChannelError("LOGIN_ALREADY_PENDING")
            if not self.session.account:
                raise LoginRequired("LOGIN_REQUIRED")
            await self.stop_connection()
            self.session.restore()
            await self.prepare_admission()
            self.task = asyncio.create_task(self.run())

    async def poll_login(self, params):
        try:
            async with asyncio.timeout(150):
                while not await self.session.poll_login(params):
                    await asyncio.sleep(3)
            self.qr = None
            await self.prepare_admission()
            self.task = asyncio.create_task(self.run())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.qr = None
            self.set_state(
                "NEEDS_LOGIN", exc.code if isinstance(exc, ChannelError) else "QR_EXPIRED"
            )

    async def run(self):
        failures = 0
        while True:
            connection = sender = waiter = None
            try:
                self.set_state("CONNECTING")
                token = await self.session.token()
                # Cookie 不写入 URL，不交给模型，网络库日志不输出握手头。
                cookies = "; ".join(
                    f"{c.name}={c.value}"
                    for c in self.session.client.cookies.jar
                    if "goofish.com" in c.domain
                )
                async with websockets.connect(
                    "wss://wss-goofish.dingtalk.com/",
                    additional_headers={
                        "Cookie": cookies,
                        "User-Agent": self.session.user_agent,
                        "Origin": "https://www.goofish.com",
                    },
                    ping_interval=None,
                    open_timeout=20,
                    close_timeout=5,
                    max_size=4 * 1024**2,
                    proxy=None,
                ) as ws:
                    connection = self.connection = Connection(ws, self.receive, self.telemetry)
                    await connection.start()
                    await connection.activate(
                        registration(token, self.session.device, self.session.user_agent),
                        sync_frame(self.session.since),
                    )
                    self.set_state("ONLINE")
                    failures = 0
                    # 重新扫码后推送游标不能代替会话列表；补拉离线期间新买家的咨询。
                    if self.payments:
                        await self.recover_conversations(connection)
                    sender = asyncio.create_task(self.send_loop())
                    waiter = asyncio.create_task(connection.wait())
                    # 定期重新取 Token 并建连接，更新登录态；不是无限续期承诺。
                    done, _ = await asyncio.wait(
                        [sender, waiter], timeout=1800, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in done:
                        task.result()
            except asyncio.CancelledError:
                raise
            except LoginRequired as exc:
                self.set_state(
                    "NEEDS_VERIFICATION" if "VERIFICATION" in exc.code else "NEEDS_LOGIN", exc.code
                )
                return
            except Exception as exc:
                failures += 1
                if failures >= 5:
                    self.telemetry.emit(
                        "xianyu.connection_unavailable",
                        level="ERROR",
                        code="CONNECTION_RETRIES_EXHAUSTED",
                    )
                self.set_state(
                    "RECONNECTING",
                    exc.code if isinstance(exc, ChannelError) else "CONNECTION_FAILED",
                )
            finally:
                for task in (sender, waiter):
                    if task:
                        task.cancel()
                await asyncio.gather(*(t for t in (sender, waiter) if t), return_exceptions=True)
                if connection:
                    await connection.close()
                self.connection = None
            # 单轮最多快速重试五次，其后低频等待；不在错误时频繁登录。
            await asyncio.sleep(min(2**failures, 30) if failures < 5 else 60)

    async def prepare_admission(self):
        self.accept_since_ms = await asyncio.to_thread(
            self.store.prepare_admission, self.session.account, self.admission.allowed, now_ms()
        )
        self.telemetry.emit(
            "xianyu.admission_configured",
            active_products=len(self.admission.active),
            order_only_products=len(self.admission.order_only),
            accept_since_ms=self.accept_since_ms,
            level="INFO" if self.admission.allowed else "WARNING",
        )

    async def checked_scope(self, chat, peer=None, *, defer_errors=False):
        try:
            return await self.admission.resolve(chat, peer)
        except ChannelError as exc:
            if isinstance(exc, LoginRequired):
                self.set_state(
                    "NEEDS_VERIFICATION" if "VERIFICATION" in exc.code else "NEEDS_LOGIN", exc.code
                )
                if defer_errors:
                    raise
                return None
            transient = exc.code in {
                "HTTP_REQUEST_FAILED",
                "CONNECTION_CLOSED",
                "MESSAGE_RESULT_UNKNOWN",
                "REQUEST_TOKEN_EXPIRED",
                "ADMISSION_OFFLINE",
                "ADMISSION_OWNERSHIP_UNKNOWN",
            }
            if transient and defer_errors:
                raise
            # 连接中断只阻断本次处理；不能把短暂离线永久变成店主暂停。
            if exc.code.startswith("ADMISSION_") and exc.code not in {
                "ADMISSION_OFFLINE",
                "ADMISSION_OWNERSHIP_UNKNOWN",
            }:
                await asyncio.to_thread(self.store.suspend, self.session.account, chat)
            self.telemetry.emit("xianyu.admission_rejected", code=exc.code, level="WARNING")
            return None

    async def recover_inputs(self):
        """仅重查持久引用；新离线会话先核验元数据，再补收接管起点后的消息。"""
        next_scan = 0
        while True:
            try:
                if self.state == "ONLINE" and self.accept_since_ms is not None:
                    if time.monotonic() >= next_scan:
                        next_scan = time.monotonic() + 60
                        try:
                            await self.discover_new_inputs()
                            self.discovery_failures = 0
                        except ChannelError as exc:
                            self.discovery_failures = getattr(self, "discovery_failures", 0) + 1
                            self.telemetry.emit(
                                "xianyu.discovery_failed",
                                code=exc.code,
                                level="ERROR" if self.discovery_failures >= 3 else "WARNING",
                            )
                    rows = await asyncio.to_thread(self.store.pending_inputs, self.session.account)
                    for row in rows:
                        try:
                            scope = await self.checked_scope(
                                row["chat_id"], row["peer_id"], defer_errors=True
                            )
                            if scope:
                                models = await self.pending_history(scope.chat, row["first_ms"])
                                await self.receive_history(
                                    models,
                                    scope.chat,
                                    process=True,
                                    allow_new=True,
                                    since_ms=row["first_ms"],
                                )
                            await asyncio.to_thread(
                                self.store.finish_input, self.session.account, row["chat_id"]
                            )
                        except ChannelError as exc:
                            await asyncio.to_thread(
                                self.store.finish_input,
                                self.session.account,
                                row["chat_id"],
                                exc.code,
                            )
                            if row["attempts"] >= 4:
                                self.telemetry.emit(
                                    "xianyu.input_recovery_failed", level="ERROR", code=exc.code
                                )
            except asyncio.CancelledError:
                raise
            except Exception:
                self.telemetry.emit(
                    "xianyu.input_recovery_failed", level="ERROR", code="RECOVERY_UNAVAILABLE"
                )
            await asyncio.sleep(5)

    async def pending_history(self, chat, since_ms):
        cursor, models = 9007199254740991, []
        for _ in range(3):
            result = await self.connection.request(
                frame(
                    "/r/MessageManager/listUserMessages",
                    [f"{chat}@goofish", False, cursor, 20, False],
                )
            )
            body = result.get("body", {})
            if not isinstance(body, dict) or not isinstance(body.get("userMessageModels"), list):
                raise ChannelError("HISTORY_RESPONSE_UNKNOWN")
            page = body["userMessageModels"]
            models.extend(page)
            stamps = [m.get("message", {}).get("createAt") for m in page if isinstance(m, dict)]
            stamps = [int(s) for s in stamps if str(s).isdigit()]
            if body.get("hasMore") not in (True, 1, "1") or (stamps and min(stamps) <= since_ms):
                return models
            following = body.get("nextCursor")
            if not str(following).isdigit() or str(following) == str(cursor):
                break
            cursor = following
        raise ChannelError("HISTORY_WINDOW_INCOMPLETE")

    async def discover_new_inputs(self):
        result = await self.connection.request(
            frame("/r/Conversation/listNewest", [self.accept_since_ms, 50])
        )
        rows = result.get("body")
        if not isinstance(rows, list):
            raise ChannelError("HISTORY_RESPONSE_UNKNOWN")
        from .admission import conversation_scope

        for row in rows[:50]:
            try:
                single = row["singleChatUserConversation"]
                conv = single["singleChatConversation"]
                chat = conv["cid"].removesuffix("@goofish")
                scope = conversation_scope(row, self.session.account, chat, self.admission.active)
                # 只自动接管上线之后新建的平台会话，不把老聊天的当前商品反推成历史归属。
                if int(conv.get("createAt", 0)) < self.accept_since_ms:
                    continue
                last = history_message(single.get("lastMessage", {}), self.session.account, chat)
                if (
                    last
                    and last.peer == scope.peer
                    and last.sender_type == "0"
                    and last.created_ms >= self.accept_since_ms
                ):
                    if not await self.checked_scope(chat, scope.peer, defer_errors=True):
                        continue
                    last = replace(
                        last, created_ms=max(int(conv["createAt"]), self.accept_since_ms)
                    )
                    await asyncio.to_thread(
                        self.store.defer, self.session.account, last, "OFFLINE_INPUT"
                    )
            except (ChannelError, KeyError, TypeError, ValueError):
                continue

    async def can_process(self, conversation, *, defer_errors=False):
        if conversation["channel"] != "xianyu":
            return True
        if (
            conversation["account_id"] != self.session.account
            or not conversation.get("channel_scope")
            or conversation["paused"]
            or self.state != "ONLINE"
            or self.connection is None
        ):
            if defer_errors and self.state != "ONLINE":
                raise ChannelError("ADMISSION_OFFLINE")
            return False
        scope = await self.checked_scope(
            conversation["external_chat_id"],
            conversation["external_peer_id"],
            defer_errors=defer_errors,
        )
        matched = bool(scope and await asyncio.to_thread(self.store.scope_matches, scope))
        if scope and not matched:
            await asyncio.to_thread(
                self.store.suspend, self.session.account, conversation["external_chat_id"]
            )
        return matched

    async def recover_conversations(self, connection):
        """仅恢复已经准入的会话；账号全量历史不能触发新接待。"""
        rows = await asyncio.to_thread(
            self.repo.query,
            "SELECT external_chat_id,external_peer_id FROM agent.conversations "
            "WHERE channel='xianyu' AND account_id=%s AND NOT paused "
            "AND deleted_at IS NULL AND channel_scope<>'{}'::jsonb "
            "ORDER BY created_at DESC LIMIT 50",
            (self.session.account,),
        )
        for row in rows:
            scope = await self.checked_scope(row["external_chat_id"], row["external_peer_id"])
            if scope and await asyncio.to_thread(self.store.scope_matches, scope):
                self.payments.discovery_pending.add(scope.chat)
        self.telemetry.emit("xianyu.conversations_checked", count=len(rows))

    async def receive(self, push):
        entries = push["body"]["syncPushPackage"].get("data", [])
        self.telemetry.emit("xianyu.sync_received", entry_count=len(entries))
        for raw in entries:
            try:
                value = decode(raw.get("data"))
                if self.payments:
                    admitted_chats = set()
                    for chat in notification_chats(value):
                        scope = await self.checked_scope(chat)
                        if scope and await asyncio.to_thread(self.store.scope_matches, scope):
                            admitted_chats.add(chat)
                    self.payments.discovery_pending.update(admitted_chats)
                    # 其他商品、购物聊天和官方通知不能给本店产生订单线索或补拉任务。
                    # 无会话引用的通知不猜归属，订单仍可由已准入聊天定期回查发现。
                    if admitted_chats:
                        hints = order_hints(value)
                        await asyncio.to_thread(self.payments.observe, hints)
                        if hints:
                            self.telemetry.emit(
                                "xianyu.order_hint_received", order_count=len(hints)
                            )
                message = incoming(value, self.session.account)
            except ChannelError as exc:
                self.telemetry.emit("xianyu.push_rejected", code=exc.code, level="WARNING")
                continue
            if not message:
                data = value.get("1") if isinstance(value, dict) else None
                if isinstance(data, dict):
                    body = data.get("6", {})
                    body = body.get("3", {}) if isinstance(body, dict) else {}
                    kind = body.get("4") if isinstance(body, dict) else None
                    flag = data.get("7")
                    self.telemetry.emit(
                        "xianyu.event_ignored",
                        level="DEBUG",
                        wire_type=kind if type(kind) is int else None,
                        message_flag=flag if type(flag) is int else None,
                        has_metadata=isinstance(data.get("10"), dict),
                    )
                continue
            await self.accept_message(message)

    async def receive_history(self, models, chat, *, process=False, allow_new=False, since_ms=0):
        # 普通只读历史查询不产生客服回复；只有已准入会话的恢复任务可补收。
        if not process:
            return
        scope = await self.checked_scope(chat, defer_errors=allow_new)
        if not scope or (
            not allow_new and not await asyncio.to_thread(self.store.scope_matches, scope)
        ):
            return
        for model in reversed(models):
            message = history_message(model, self.session.account, chat)
            if message and message.created_ms >= since_ms:
                await self.accept_message(message, recovering=allow_new)

    async def accept_message(self, message, *, recovering=False):
        # 在媒体下载、收件箱写入和唤醒 Agent 之前筛选；正文永不充当准入凭证。
        if (
            message.sender_type != "0"
            or self.accept_since_ms is None
            or not self.accept_since_ms <= message.created_ms <= now_ms() + 300_000
        ):
            self.telemetry.emit(
                "xianyu.admission_rejected", code="ADMISSION_SOURCE_OR_TIME_UNKNOWN"
            )
            return
        try:
            scope = await self.checked_scope(message.chat, message.peer, defer_errors=True)
        except ChannelError as exc:
            if recovering:
                raise
            await asyncio.to_thread(self.store.defer, self.session.account, message, exc.code)
            self.telemetry.emit("xianyu.input_deferred", code=exc.code)
            return
        if not scope:
            return
        if message.listing_id is not None and message.listing_id != scope.listing:
            await asyncio.to_thread(self.store.suspend, self.session.account, message.chat)
            self.telemetry.emit(
                "xianyu.admission_rejected", code="ADMISSION_MESSAGE_PRODUCT_MISMATCH"
            )
            return
        try:
            cid = await asyncio.to_thread(
                self.store.admit, scope, message.created_ms, self.accept_since_ms
            )
        except ChannelError as exc:
            self.telemetry.emit("xianyu.admission_rejected", code=exc.code, level="WARNING")
            return
        if cid is None:
            return
        # 推送与历史共享去重键；图片也在去重之后获取。
        external = "xianyu:" + message.external_id
        exists = await asyncio.to_thread(
            self.repo.query,
            "SELECT seq FROM agent.inbox WHERE conversation_id=%s AND external_id=%s",
            (cid, external),
            one=True,
        )
        if exists:
            return
        media_ids = []
        for url in message.images:
            data = await self.session.download_image(url)
            media = await asyncio.to_thread(self.media.save, cid, data)
            media_ids.append(media["id"])
        row = await asyncio.to_thread(
            self.repo.receive, cid, external, message.text, media_ids=media_ids
        )
        if row:
            if self.payments:
                self.payments.discovery_pending.add(message.chat)
            self.telemetry.emit(
                "xianyu.input_received",
                conversation_id=cid,
                input_seq=row["seq"],
                image_count=len(media_ids),
            )
            self.service.wake(cid)

    async def send_loop(self):
        while True:
            if not self.sending or self.state != "ONLINE":
                await asyncio.sleep(2)
                continue
            try:
                row = await self.write(self.store.claim, self.session.account)
            except asyncio.CancelledError:
                await asyncio.to_thread(self.store.recover, self.session.account)
                raise
            if not row:
                await asyncio.sleep(1)
                continue
            parts = row["delivery"] or [{"kind": "text", "state": "pending"}] + [
                {"kind": "image", "media_id": x["id"], "state": "pending"} for x in row["images"]
            ]
            try:
                for index, part in enumerate(parts):
                    if part["state"] == "sent":
                        continue
                    if not await asyncio.to_thread(self.store.before_part, row):
                        break
                    conversation = await asyncio.to_thread(
                        self.repo.conversation, row["conversation_id"]
                    )
                    if not await self.can_process(conversation, defer_errors=True):
                        raise ChannelError("ADMISSION_SEND_BLOCKED")
                    if row.get("checkout_ids"):
                        if self.payments is None:
                            raise ChannelError("PAYMENT_NOT_VERIFIED")
                        await self.payments.verify_for_send(row)
                    if part["kind"] == "text":
                        content = {"type": "text", "text": row["content"]}
                    else:
                        image, path = await asyncio.to_thread(
                            self.media.get, row["conversation_id"], part["media_id"]
                        )
                        url = await self.session.upload(path)
                        content = {
                            "type": "image",
                            "url": url,
                            "width": image["width"],
                            "height": image["height"],
                        }
                    if not await self.can_process(conversation, defer_errors=True):
                        raise ChannelError("ADMISSION_SEND_BLOCKED")
                    # 耗时查询/图片上传之后再次核对新输入，旧回复不能越过客户新要求。
                    if not await asyncio.to_thread(self.store.before_part, row):
                        break
                    ident = str(uuid5(row["id"], f"part:{index}"))
                    # 稳定消息 UUID 用于业务去重；RPC 编号必须遵循平台数字格式。
                    request = frame(
                        "/r/MessageSend/sendByReceiverScope",
                        message_body(
                            self.session.account,
                            row["external_chat_id"],
                            row["external_peer_id"],
                            content,
                            ident,
                        ),
                    )
                    # 发送意图先落库；宕机恢复将 sending 标为 unknown，禁止盲目重发。
                    part.update(
                        state="sending", request_id=request["headers"]["mid"], message_uuid=ident
                    )
                    await self.write(self.store.record, row["id"], parts, "sending")
                    result = await self.connection.request(request)
                    part.update(state="sent", accepted_at=time.time())
                    body = result.get("body", {})
                    # 本地 UUID 与平台 messageId 分开，不将回退 UUID 当平台凭据。
                    if isinstance(body, dict) and isinstance(body.get("messageId"), str):
                        part["platform_message_id"] = body["messageId"]
                    await self.write(
                        self.store.record,
                        row["id"],
                        parts,
                        "sent" if index == len(parts) - 1 else "sending",
                    )
                    self.telemetry.emit(
                        "xianyu.part_accepted",
                        conversation_id=row["conversation_id"],
                        outbox_id=str(row["id"]),
                        part=index,
                    )
                    await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                if not all(p["state"] == "sent" for p in parts):
                    await asyncio.shield(
                        asyncio.to_thread(self.store.record, row["id"], parts, "unknown")
                    )
                raise
            except Exception as exc:
                if (
                    isinstance(exc, ChannelError)
                    and not exc.uncertain
                    and exc.code
                    in {
                        "ADMISSION_OFFLINE",
                        "HTTP_REQUEST_FAILED",
                        "CONNECTION_CLOSED",
                        "REQUEST_TOKEN_EXPIRED",
                        "ADMISSION_OWNERSHIP_UNKNOWN",
                        "LOGIN_REQUIRED",
                        "LOGIN_EXPIRED",
                        "ACCOUNT_VERIFICATION_REQUIRED",
                    }
                    and not any(p["state"] == "sending" for p in parts)
                    and row.get("send_attempts", 0) < 4
                ):
                    await asyncio.to_thread(self.store.retry_output, row["id"], parts)
                    self.telemetry.emit(
                        "xianyu.send_retry_scheduled", level="WARNING", code=exc.code
                    )
                    continue
                unknown = not isinstance(exc, ChannelError) or exc.uncertain
                state = "unknown" if unknown else "failed"
                await asyncio.to_thread(self.store.record, row["id"], parts, state)
                self.telemetry.emit(
                    "xianyu.send_failed",
                    conversation_id=row["conversation_id"],
                    outbox_id=str(row["id"]),
                    state=state,
                    code=exc.code if isinstance(exc, ChannelError) else "SEND_FAILED",
                    level="ERROR",
                )

    async def close(self):
        if self.input_task:
            self.input_task.cancel()
            await asyncio.gather(self.input_task, return_exceptions=True)
        if self.payment_task:
            self.payment_task.cancel()
            await asyncio.gather(self.payment_task, return_exceptions=True)
        if self.login_task:
            self.login_task.cancel()
            await asyncio.gather(self.login_task, return_exceptions=True)
        await self.stop_connection()
        await self.session.close()
        if self.lock_conn:
            await asyncio.to_thread(self.repo.unlock, self.lock_conn, "channel:xianyu:primary")
            self.lock_conn = None

    @staticmethod
    async def write(function, *args):
        # to_thread 的线程不会因协程取消而停止；等待提交完再处理取消，避免
        # 后来的 unknown 被先前尚未完成的 sending 写入覆盖。
        task = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise


def enabled():
    return os.getenv("BOOKFINDER_XIANYU_ENABLED", "0") == "1"
