"""验证两种授权的维护行为；只输出布尔结论，不记录令牌、Cookie 或账号身份。"""

import argparse
import hashlib
import json
import logging
import time
from datetime import UTC, datetime

import portalocker
import requests
from probe_baidu_netdisk import ROOT, oauth, secure_json

from bookfinder_shop.books.baidupcs import BaiduPCSClient
from bookfinder_shop.books.storage import FileStore


def root_session():
    profile = ROOT / ".local/baidupcs-root"
    config = profile / "pcs_config.json"
    client = BaiduPCSClient(ROOT / "var/tools/baidupcs-root/BaiduPCS-Go.exe", profile)

    def fingerprint():
        # 仅计算第三方 CLI 自己配置的比较值，不反序列化凭据，不读取官方 bdpan 配置。
        with config.open("rb") as content:
            return hashlib.file_digest(content, "sha256").digest()

    with FileStore(ROOT / "var/bookfinder").lock("accounts", "bdpan", timeout=3):
        before = fingerprint()
        checks = []
        for _ in range(3):
            client.ensure_login()
            metadata = client.stat("网盘接口验证（自制测试PDF）.pdf")
            checks.append(bool(metadata and metadata["size"] == 780))
        changed = fingerprint() != before
    return {
        "route": "root_cookie_session",
        "authenticated_reads": checks,
        "local_config_content_changed": changed,
        "server_expiration_observed": False,
        "renewal_proven": False,
        "scope": "短时间只读请求；成功不证明服务器延长会话寿命",
    }


def oauth_session():
    results = []
    # 刷新令牌会轮换；串行执行并先保存新值，防止后一次仍读取旧令牌。
    with portalocker.Lock(ROOT / ".local/baidu-oauth-refresh.lock", timeout=3):
        app = secure_json("baidu-netdisk-app.dpapi")
        for _ in range(2):
            previous = secure_json("baidu-netdisk-oauth.dpapi")
            if previous["app_key"] != app["app_key"]:
                raise RuntimeError("APPLICATION_CHANGED")
            refreshed = oauth(
                "/oauth/2.0/token",
                {
                    "grant_type": "refresh_token",
                    "refresh_token": previous["refresh_token"],
                    "client_id": app["app_key"],
                    "client_secret": app["secret_key"],
                },
                post=True,
            )
            if refreshed.get("error") or not refreshed.get("access_token"):
                raise RuntimeError("OAUTH_REFRESH_REJECTED")
            obtained_at = time.time()
            current = {**previous, **refreshed, "obtained_at": obtained_at}
            secure_json("baidu-netdisk-oauth.dpapi", current)
            # 每次使用新令牌做真实的指定根目录读取，不把“刷新 HTTP 200”当成可用。
            response = requests.get(
                "https://pan.baidu.com/rest/2.0/xpan/file",
                params={
                    "method": "list",
                    "access_token": current["access_token"],
                    "dir": "/王大猪/找书商铺",
                    "start": 0,
                    "limit": 1,
                },
                timeout=30,
            )
            value = response.json()
            valid = response.status_code == 200 and value.get("errno") == 0
            old_expiration = previous.get("obtained_at", 0) + previous.get("expires_in", 0)
            results.append(
                {
                    "access_token_changed": current["access_token"] != previous["access_token"],
                    "refresh_token_rotated": current["refresh_token"] != previous["refresh_token"],
                    "expires_in_seconds": current.get("expires_in"),
                    "reported_expiration_extended": obtained_at + current["expires_in"]
                    > old_expiration,
                    "new_token_root_read_succeeded": valid,
                }
            )
            if not valid:
                raise RuntimeError("NEW_OAUTH_TOKEN_NOT_VALIDATED")
    return {
        "route": "own_application_oauth",
        "refreshes": results,
        "scope": "立即连续刷新两次并回读；未模拟30天自然到期，不验证分享准入",
    }


def cookie_warmup():
    """只验证源码中公开的会话 API；不抓取网盘页面，不打印或覆盖原会话。"""
    with FileStore(ROOT / "var/bookfinder").lock("accounts", "bdpan", timeout=3):
        # 这是本项目独立扫码的第三方 CLI 配置，不是禁止读取的官方 bdpan 配置。
        config = json.loads((ROOT / ".local/baidupcs-root/pcs_config.json").read_text("utf-8"))
        active = next(
            user for user in config["baidu_user_list"] if user["uid"] == config["baidu_active_uid"]
        )
        cookies = {}
        for item in active.get("cookies", "").split(";"):
            name, separator, value = item.strip().partition("=")
            if separator:
                cookies[name] = value
        for name in ("BDUSS", "STOKEN", "BAIDUID", "SBOXTKN"):
            if active.get(name.lower()):
                cookies[name] = active[name.lower()]
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Referer": "https://pan.baidu.com/disk/home",
            }
        )
        for name, value in cookies.items():
            session.cookies.set(name, value, domain=".baidu.com", path="/")
        results = []
        candidates = []
        for endpoint, parameters in (
            ("loginStatus", {}),
            ("gettemplatevariable", {"fields": '["bdstoken"]'}),
        ):
            response = session.get(
                "https://pan.baidu.com/api/" + endpoint,
                params={"clienttype": 0, "app_id": 250528, "web": 1, **parameters},
                timeout=30,
                allow_redirects=False,
            )
            value = response.json() if response.status_code == 200 else {}
            main = []
            for cookie in response.cookies:
                if cookie.name in {"BDUSS", "STOKEN"}:
                    main.append(
                        {
                            "name": cookie.name,
                            "value_changed": cookie.value != cookies.get(cookie.name),
                            "expires_at_unix": cookie.expires,
                        }
                    )
                    candidates.append(
                        {
                            "name": cookie.name,
                            "value": cookie.value,
                            "domain": cookie.domain,
                            "path": cookie.path,
                            "expires": cookie.expires,
                        }
                    )
            results.append(
                {
                    "endpoint": endpoint,
                    "http_status": response.status_code,
                    "errno": value.get("errno"),
                    "response_cookie_names": [c.name for c in response.cookies],
                    "main_session_cookies_returned": main,
                    "bdstoken_returned": bool(
                        (value.get("login_info") or {}).get("bdstoken")
                        or (value.get("result") or {}).get("bdstoken")
                    ),
                }
            )
        if candidates:
            # 若发现新主会话，先加密保留候选，不能丢失或盲目覆盖现有已验收登录。
            secure_json("baidu-cookie-renewal-candidate.dpapi", {"cookies": candidates})
        client = BaiduPCSClient(
            ROOT / "var/tools/baidupcs-root/BaiduPCS-Go.exe", ROOT / ".local/baidupcs-root"
        )
        metadata = client.stat("网盘接口验证（自制测试PDF）.pdf")
        return {
            "route": "cookie_api_warmup",
            "checks": results,
            "native_profile_modified": False,
            "root_read_after_warmup": bool(metadata and metadata["size"] == 780),
            "renewal_proven": False,
            "scope": "仅登录状态和网页请求令牌API；不等同于BDUSS/STOKEN续期",
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("root-check", "oauth-refresh", "cookie-warmup"))
    action = parser.parse_args().action
    logging.disable(logging.CRITICAL)
    value = {
        "root-check": root_session,
        "oauth-refresh": oauth_session,
        "cookie-warmup": cookie_warmup,
    }[action]()
    value["checked_at"] = datetime.now(UTC).isoformat()
    destination = ROOT / "var/runs/baidu-netdisk" / (action + "-validation.json")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(value, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"failed": True, "error_type": type(exc).__name__}))
        raise SystemExit(1) from None
