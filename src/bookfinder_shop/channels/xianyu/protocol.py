"""仅处理通信数据；签名与消息结构参考固定版本的 XianYuApis。"""

import base64
import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass

import msgpack


class ChannelError(Exception):
    """错误只携带受控代码，原始响应可能含登录凭据，不能直接记录。"""

    def __init__(self, code, *, uncertain=False):
        super().__init__(code)
        self.code, self.uncertain = code, uncertain


class LoginRequired(ChannelError):
    pass


def check_api(value):
    ret = str((value.get("ret") or [""])[0])
    if "FAIL_BIZ_PC_NOT_SUPPORT_PUBLISH_OR_EDIT" in ret:
        raise ChannelError("LISTING_APP_REQUIRED")
    if "USER_VALIDATE" in ret or "RGV587" in ret:
        raise LoginRequired("ACCOUNT_VERIFICATION_REQUIRED")
    if any(x in ret for x in ("SESSION_EXPIRED", "ILLEGAL_ACCESS", "USER_NOT_LOGIN")):
        raise LoginRequired("LOGIN_EXPIRED")
    if any(x in ret for x in ("TOKEN_EXOIRED", "TOKEN_EXPIRED", "TOKEN_EMPTY", "令牌过期")):
        raise ChannelError("REQUEST_TOKEN_EXPIRED")
    if ret and not ret.startswith("SUCCESS") and "调用成功" not in ret:
        raise ChannelError("PLATFORM_REQUEST_REJECTED")
    return value


def sign(timestamp, cookie_token, data):
    return hashlib.md5(f"{cookie_token}&{timestamp}&34839810&{data}".encode()).hexdigest()


_mid_lock = threading.Lock()
_mid_time = 0
_mid_sequence = 0


def request_mid():
    """使用平台支持的数字编号加空格后缀；同进程同毫秒内不重复。"""
    global _mid_time, _mid_sequence
    with _mid_lock:
        stamp = max(now_ms(), _mid_time)
        _mid_sequence = _mid_sequence + 1 if stamp == _mid_time else 0
        if _mid_sequence >= 1000:
            stamp += 1
            _mid_sequence = 0
        _mid_time = stamp
        return f"{_mid_sequence:03d}{stamp} 0"


def frame(lwp, body=None, *, mid=None, headers=None):
    value = {"lwp": lwp, "headers": {"mid": mid or request_mid(), **(headers or {})}}
    if body is not None:
        value["body"] = body
    return value


def message_body(account, chat, peer, message, message_uuid):
    if message["type"] == "text":
        payload = {"contentType": 1, "text": {"text": message["text"]}}
    else:
        payload = {
            "contentType": 2,
            "image": {
                "pics": [
                    {
                        "type": 0,
                        "url": message["url"],
                        "width": message["width"],
                        "height": message["height"],
                    }
                ]
            },
        }
    return [
        {
            "uuid": message_uuid,
            "cid": f"{chat}@goofish",
            "conversationType": 1,
            "content": {
                "contentType": 101,
                "custom": {
                    "type": 1 if message["type"] == "text" else 2,
                    "data": base64.b64encode(json.dumps(payload).encode()).decode(),
                },
            },
            "redPointPolicy": 0,
            "extension": {"extJson": "{}"},
            "ctx": {"appVersion": "1.0", "platform": "web"},
            "mtags": {},
            "msgReadStatusSetting": 1,
        },
        {"actualReceivers": [f"{peer}@goofish", f"{account}@goofish"]},
    ]


def decode(value):
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or len(value) > 4 * 1024**2:
        raise ChannelError("INVALID_PUSH_DATA")
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        pass
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4))
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError):
            # 数字 map key 转成字符串，与上游 JS 解码的字段路径一致。
            return json.loads(json.dumps(msgpack.unpackb(raw, raw=False, strict_map_key=False)))
    except Exception as exc:
        raise ChannelError("UNSUPPORTED_PUSH_ENCODING") from exc


@dataclass(frozen=True)
class Incoming:
    chat: str
    peer: str
    external_id: str
    text: str
    images: tuple[str, ...] = ()
    created_ms: int = 0
    sender_type: str = ""
    listing_id: str | None = None


def incoming(value, account):
    """返回用户消息或 None；系统/订单提醒不作为付款事实交给模型。"""
    data = value.get("1")
    if not isinstance(data, dict) or not isinstance(data.get("10"), dict):
        return None
    meta = data["10"]
    peer = str(meta.get("senderUserId", ""))
    chat = str(data.get("2", "")).split("@")[0]
    if not peer or peer == account or not chat:
        return None
    raw_content = data.get("6", {})
    if isinstance(raw_content, dict):
        raw_content = raw_content.get("3", {})
    if isinstance(raw_content, dict) and "4" in raw_content:
        # MessagePack 数字字段包装：4 为消息类型，5 为真正的 JSON 内容。
        if raw_content["4"] not in (1, 2):
            return None
        raw_content = raw_content.get("5")
        if not raw_content:
            raise ChannelError("INVALID_MESSAGE_CONTENT")
    content = decode(raw_content) if raw_content else {}
    content_type = content.get("contentType") if isinstance(content, dict) else None
    # 提醒文字不能代替图片/卡片正文；未知卡片不伪装成普通客户咨询。
    if content_type not in (1, 2):
        return None
    text = str(meta.get("reminderContent", ""))
    images = ()
    if content_type == 1:
        text = str(content.get("text", {}).get("text", text))
    elif content_type == 2:
        images = tuple(
            p["url"]
            for p in content.get("image", {}).get("pics", [])
            if isinstance(p, dict) and isinstance(p.get("url"), str)
        )
        text = ""
        if not images or len(images) > 4:
            raise ChannelError("UNSUPPORTED_IMAGE_MESSAGE")
    tag = meta.get("bizTag", {})
    if isinstance(tag, str):
        try:
            tag = json.loads(tag)
        except ValueError:
            tag = {}
    ident = meta.get("messageId") or (tag.get("messageId") if isinstance(tag, dict) else None)
    if not ident:
        # 只接受消息自身稳定标识，不用文本+当前时间生成会变化的去重键。
        ident = data.get("3")
    if not isinstance(ident, (str, int)) or not str(ident) or not (text or images):
        raise ChannelError("MISSING_MESSAGE_ID_OR_CONTENT")
    stamp = data.get("5")
    stamp = int(stamp) if str(stamp).isdigit() and len(str(stamp)) <= 16 else 0
    return Incoming(
        chat,
        peer,
        str(ident),
        text[:8000],
        images,
        stamp,
        str(meta.get("senderUserType", "")),
        str(meta["itemId"]) if meta.get("itemId") is not None else None,
    )


def notification_chats(value):
    """变更/输入状态包可能只有会话引用，没有消息正文；不把它伪装成客户文本。"""
    found = set()
    if not isinstance(value, dict):
        return found
    one = value.get("1")
    entries = one if isinstance(one, list) else [one]
    for entry in entries[:50]:
        references = (
            [entry]
            if isinstance(entry, str)
            else [entry.get(k) for k in ("1", "2", "cid")]
            if isinstance(entry, dict)
            else []
        )
        for reference in references:
            if isinstance(reference, str) and re.fullmatch(r"[0-9]+@goofish", reference):
                found.add(reference.split("@")[0])
    return found


def history_message(model, account, chat):
    """历史与推送归一成同一消息身份，避免补拉造成重复回复。"""
    message = model.get("message", {})
    if not isinstance(message, dict):
        raise ChannelError("HISTORY_MESSAGE_INVALID")
    if str(message.get("cid", "")).split("@")[0] != chat:
        raise ChannelError("HISTORY_CHAT_MISMATCH")
    content = message.get("content", {})
    if not isinstance(content, dict):
        raise ChannelError("HISTORY_MESSAGE_INVALID")
    if content.get("contentType") == 101:
        custom = content.get("custom", {})
        if not isinstance(custom, dict) or custom.get("type") not in (1, 2):
            return None
        content = decode(custom.get("data"))
    return incoming(
        {
            "1": {
                "2": message["cid"],
                "3": message.get("messageId"),
                "5": message.get("createAt"),
                "6": {"3": content},
                "10": message.get("extension", {}),
            }
        },
        account,
    )


def registration(token, device, user_agent):
    return frame(
        "/reg",
        headers={
            "cache-header": "app-key token ua wv",
            "app-key": "444e9908a51d1cb236a27862abc769c9",
            "token": token,
            "ua": user_agent + " DingTalk(2.1.5) DingWeb/2.1.5",
            "dt": "j",
            "wv": "im:3,au:3,sy:6",
            "sync": "0,0;0;0;",
            "did": device,
        },
    )


def sync_frame(since):
    return frame(
        "/r/SyncStatus/ackDiff",
        [
            {
                "pipeline": "sync",
                "tooLong2Tag": "PNM,1",
                "channel": "sync",
                "topic": "sync",
                "highPts": 0,
                "pts": int(since) * 1000,
                "seq": 0,
                "timestamp": int(since),
            }
        ],
    )


def now_ms():
    return int(time.time() * 1000)
