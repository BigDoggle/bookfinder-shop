"""运营调试台的签名登录 Cookie；不把固定口令保存到浏览器存储。"""

import hashlib
import hmac
import secrets
import time

COOKIE_NAME = "bookfinder_console_session"
SESSION_SECONDS = 30 * 24 * 60 * 60


def issue_session(secret, *, now=None):
    expires = int(time.time() if now is None else now) + SESSION_SECONDS
    payload = f"{expires}.{secrets.token_urlsafe(16)}"
    signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return payload + "." + signature


def valid_session(value, secret, *, now=None):
    if not value or not secret or len(value) > 256:
        return False
    try:
        expires, nonce, signature = value.split(".")
        if int(expires) <= (time.time() if now is None else now) or not nonce:
            return False
    except (ValueError, TypeError):
        return False
    expected = hmac.new(secret.encode(), f"{expires}.{nonce}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), signature.encode())


def set_session(response, secret, *, secure):
    response.set_cookie(
        COOKIE_NAME,
        issue_session(secret),
        max_age=SESSION_SECONDS,
        httponly=True,
        secure=secure,
        samesite="strict",
        path="/",
    )
