"""出错后立刻发飞书私信。日志先落盘；发送失败不改变业务结果。"""

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
import uuid

from .telemetry import sanitize

logger = logging.getLogger("bookfinder.alerts")
TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
SEND_URL = "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=open_id"
_FIELDS = (
    "event",
    "time",
    "level",
    "conversation_id",
    "run_id",
    "item_id",
    "job_id",
    "checkout_id",
    "code",
    "error_type",
    "route",
    "tool",
    "logger",
    "message",
)


class FeishuError(RuntimeError):
    def __init__(self, stage, code, msg):
        super().__init__(f"{stage} code={code} msg={msg}")
        self.stage, self.code = stage, code


class FeishuClient:
    def __init__(self, app_id, app_secret, receive_id, opener=urllib.request.urlopen):
        self.app_id, self.app_secret, self.receive_id = app_id, app_secret, receive_id
        self.opener = opener

    @classmethod
    def from_env(cls, opener=urllib.request.urlopen):
        names = ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_RECEIVE_ID")
        values = {name: os.getenv(name, "").strip() for name in names}
        if not any(values.values()):
            return None
        if not all(values.values()):
            raise ValueError("飞书告警配置不完整")
        return cls(
            values["FEISHU_APP_ID"],
            values["FEISHU_APP_SECRET"],
            values["FEISHU_RECEIVE_ID"],
            opener,
        )

    def send_text(self, text, *, message_uuid=None):
        token_body = self._post(
            TOKEN_URL,
            {"app_id": self.app_id, "app_secret": self.app_secret},
        )
        token = token_body.get("tenant_access_token")
        if token_body.get("code") != 0 or not token:
            raise FeishuError("token_failed", token_body.get("code"), token_body.get("msg"))
        send_body = self._post(
            SEND_URL,
            {
                "receive_id": self.receive_id,
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
                "uuid": message_uuid or str(uuid.uuid4()),
            },
            token,
        )
        message_id = (send_body.get("data") or {}).get("message_id")
        if send_body.get("code") != 0 or not message_id:
            raise FeishuError("send_failed", send_body.get("code"), send_body.get("msg"))
        return message_id

    def _post(self, url, payload, token=None):
        data = json.dumps(payload, ensure_ascii=False).encode()
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(url, data=data, headers=headers)
        try:
            with self.opener(request, timeout=8) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
        return json.loads(raw.decode())


def alert_text(row):
    row = sanitize(row)
    lines = ["找书服务告警"]
    labels = {
        "event": "事件",
        "time": "时间",
        "conversation_id": "会话",
        "run_id": "运行",
        "item_id": "事项",
        "job_id": "任务",
        "checkout_id": "结算",
        "code": "代码",
        "error_type": "异常",
        "route": "路径",
        "tool": "工具",
        "logger": "记录器",
        "message": "说明",
    }
    frames = row.get("frames") or []
    last = frames[-1] if frames else None
    for key in _FIELDS:
        value = row.get(key)
        if value in (None, "", []):
            continue
        if key == "level":
            continue
        text = str(value).replace("\n", " ")
        if len(text) > 300:
            text = text[:299] + "…"
        lines.append(f"{labels.get(key, key)}：{text}")
    if isinstance(last, dict) and last.get("file"):
        lines.append(f"位置：{last.get('file')} {last.get('function')} {last.get('line')}")
    body = "\n".join(lines)
    return body[:1500]


class FeishuAlerter:
    def __init__(self, client, *, sync=False, interval=900, clock=time.monotonic, directory=None):
        self.client, self.sync, self.interval, self.clock = client, sync, interval, clock
        self._recent = {}
        self._lock = threading.Lock()
        self.queue = None
        if directory is not None:
            from .alert_queue import AlertQueue

            self.queue = AlertQueue(directory, client.send_text, interval=interval)

    @classmethod
    def from_env(cls, opener=urllib.request.urlopen, *, directory=None):
        client = FeishuClient.from_env(opener)
        return cls(client, directory=directory) if client else None

    def notify(self, row):
        key = (
            row.get("event"),
            row.get("conversation_id"),
            row.get("error_type"),
            row.get("code"),
            row.get("job_id") or row.get("item_id") or row.get("checkout_id"),
            (row.get("message") or "")[:180],
        )
        if self.queue is not None:
            return self.queue.put(key, alert_text(row))
        now = self.clock()
        with self._lock:
            expired = [item for item, seen in self._recent.items() if now - seen >= self.interval]
            for item in expired:
                del self._recent[item]
            if key in self._recent:
                return False
            self._recent[key] = now
        text = alert_text(row)
        if self.sync:
            self._send(text)
        else:
            threading.Thread(
                target=self._send, args=(text,), daemon=True, name="feishu-alert"
            ).start()
        return True

    def close(self):
        if self.queue:
            self.queue.close()

    def _send(self, text):
        try:
            self.client.send_text(text)
        except Exception as exc:
            # 告警通道自己的失败只进独立日志，避免再触发一条飞书消息。
            logger.warning("飞书告警发送失败 type=%s detail=%s", type(exc).__name__, exc)
