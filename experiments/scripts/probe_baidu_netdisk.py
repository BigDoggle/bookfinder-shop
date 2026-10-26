"""百度网盘官方 OAuth 探索；秘密只在当前用户的 DPAPI 配置中传递。"""

import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests

ROOT = Path(__file__).resolve().parents[2]
LOCAL = ROOT / ".local"


def secure_json(name, value=None):
    path = LOCAL / name
    if value is None:
        command = (
            "$s=[Console]::In.ReadToEnd()|ConvertTo-SecureString; "
            "$p=[Runtime.InteropServices.Marshal]::SecureStringToBSTR($s); "
            "try {[Runtime.InteropServices.Marshal]::PtrToStringBSTR($p)} "
            "finally {[Runtime.InteropServices.Marshal]::ZeroFreeBSTR($p)}"
        )
        payload = path.read_bytes()
    else:
        command = (
            "$v=[Console]::In.ReadToEnd(); "
            "ConvertTo-SecureString -String $v -AsPlainText -Force | ConvertFrom-SecureString"
        )
        payload = json.dumps(value).encode()
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", command],
        input=payload,
        capture_output=True,
        timeout=20,
        env={
            **os.environ,
            "PSModulePath": os.path.join(
                os.environ["SystemRoot"], "System32/WindowsPowerShell/v1.0/Modules"
            ),
        },
    )
    if result.returncode:
        raise RuntimeError("DPAPI_OPERATION_FAILED")
    if value is None:
        return json.loads(result.stdout)
    LOCAL.mkdir(exist_ok=True)
    temporary = path.with_suffix(".temporary.dpapi")
    temporary.write_bytes(result.stdout.strip())
    temporary.replace(path)


def oauth(path, params, *, post=False):
    url = "https://openapi.baidu.com" + path
    # 令牌交换使用 POST，不把 SecretKey 放在请求 URL 中；不输出异常原文。
    response = (
        requests.post(url, data=params, timeout=30)
        if post
        else requests.get(url, params=params, timeout=30)
    )
    value = response.json()
    if value.get("error"):
        code = value["error"]
        if not isinstance(code, str) or not re.fullmatch(r"[a-z_]{1,64}", code):
            code = "UNKNOWN_OAUTH_ERROR"
        return {"error": code}
    response.raise_for_status()
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["authorize", "token", "refresh"])
    args = parser.parse_args()
    app = secure_json("baidu-netdisk-app.dpapi")
    if args.action == "authorize":
        value = oauth(
            "/oauth/2.0/device/code",
            {
                "response_type": "device_code",
                "client_id": app["app_key"],
                "scope": "basic,netdisk",
            },
        )
        if value.get("error"):
            print(json.dumps(value))
            return 1
        parts = urlsplit(value["verification_url"])
        if parts.hostname != "openapi.baidu.com":
            raise RuntimeError("UNEXPECTED_AUTHORIZATION_DESTINATION")
        value["verification_url"] = urlunsplit(parts._replace(scheme="https"))
        value["started_at"], value["app_key"] = time.time(), app["app_key"]
        secure_json("baidu-netdisk-device.dpapi", value)
        print(json.dumps({"authorization_ready": True, "expires_in": value["expires_in"]}))
    elif args.action == "refresh":
        saved = secure_json("baidu-netdisk-oauth.dpapi")
        if saved["app_key"] != app["app_key"]:
            raise RuntimeError("APPLICATION_CHANGED")
        value = oauth(
            "/oauth/2.0/token",
            {
                "grant_type": "refresh_token",
                "refresh_token": saved["refresh_token"],
                "client_id": app["app_key"],
                "client_secret": app["secret_key"],
            },
            post=True,
        )
        if value.get("error"):
            print(json.dumps(value))
            return 1
        if not value.get("access_token"):
            raise RuntimeError("TOKEN_NOT_RETURNED")
        secure_json("baidu-netdisk-oauth.dpapi", {**saved, **value, "obtained_at": time.time()})
        print(
            json.dumps(
                {
                    "refreshed": True,
                    "expires_in": value.get("expires_in"),
                    "refresh_rotated": bool(
                        value.get("refresh_token")
                        and value["refresh_token"] != saved["refresh_token"]
                    ),
                }
            )
        )
    else:
        device = secure_json("baidu-netdisk-device.dpapi")
        if device["app_key"] != app["app_key"]:
            raise RuntimeError("APPLICATION_CHANGED")
        if time.time() >= device["started_at"] + device["expires_in"]:
            raise RuntimeError("DEVICE_CODE_EXPIRED")
        value = oauth(
            "/oauth/2.0/token",
            {
                "grant_type": "device_token",
                "code": device["device_code"],
                "client_id": app["app_key"],
                "client_secret": app["secret_key"],
            },
            post=True,
        )
        if value.get("error"):
            print(json.dumps(value))
            return 0 if value["error"] == "authorization_pending" else 1
        if not value.get("access_token"):
            raise RuntimeError("TOKEN_NOT_RETURNED")
        value["obtained_at"], value["app_key"] = time.time(), app["app_key"]
        secure_json("baidu-netdisk-oauth.dpapi", value)
        print(
            json.dumps(
                {
                    "authorized": True,
                    "expires_in": value.get("expires_in"),
                    "refresh_available": bool(value.get("refresh_token")),
                }
            )
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(json.dumps({"status": "failed", "error_type": type(exc).__name__}))
        raise SystemExit(1) from None
