"""匿名访客的签名 Cookie。相同浏览器可以在服务重启后继续原会话。"""

import hashlib
import hmac
import os
import secrets
import time

COOKIE_NAME = "bookfinder_visitor"
SESSION_SECONDS = 30 * 24 * 60 * 60


def visitor_cookie_name(secure):
    # HTTPS Cookie 禁止其他子域名通过 Domain 属性写入。
    return "__Host-" + COOKIE_NAME if secure else COOKIE_NAME


def load_visitor_secret(storage):
    key = storage.root / ".web-session-key"
    with storage.lock("accounts", "web-session-key"):
        if not key.exists():
            # 完整写入后再替换，服务中断不会留下半个签名密钥。
            temporary = key.with_name(key.name + "." + secrets.token_hex(8))
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="ascii") as output:
                    output.write(secrets.token_hex(32))
                    output.flush()
                    os.fsync(output.fileno())
                temporary.replace(key)
            finally:
                temporary.unlink(missing_ok=True)
        value = key.read_text("ascii")
        if len(bytes.fromhex(value)) != 32:
            raise ValueError("INVALID_VISITOR_SECRET")
        return value


def issue_session(secret, *, visitor=None, now=None):
    expires = int(time.time() if now is None else now) + SESSION_SECONDS
    payload = f"{expires}.{visitor or secrets.token_urlsafe(16)}"
    signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return payload + "." + signature


def session_visitor(value, secret, *, now=None):
    if not value or not secret or len(value) > 256:
        return None
    try:
        expires, nonce, signature = value.split(".")
        if int(expires) <= (time.time() if now is None else now) or not nonce:
            return None
    except (ValueError, TypeError):
        return None
    expected = hmac.new(secret.encode(), f"{expires}.{nonce}".encode(), hashlib.sha256).hexdigest()
    return nonce if hmac.compare_digest(expected.encode(), signature.encode()) else None


def set_session(response, secret, *, visitor, secure):
    response.set_cookie(
        visitor_cookie_name(secure),
        issue_session(secret, visitor=visitor),
        max_age=SESSION_SECONDS,
        httponly=True,
        secure=secure,
        samesite="strict",
        path="/",
    )
