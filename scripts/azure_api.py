"""使用 Azure CLI 现有登录调用管理接口；令牌只保留在内存。"""

import json
import os
import subprocess
import time

import requests


class AzureError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code
        super().__init__(f"Azure 请求失败：HTTP {status} / {code}")


class AzureAPI:
    def __init__(self, subscription, cli=None):
        self.subscription = subscription
        self.cli = cli or os.environ.get("AZURE_CLI", "az")
        self._token, self._expires = None, 0
        self.session = requests.Session()

    def token(self):
        if self._expires < time.time() + 120:
            process = subprocess.run(
                [
                    self.cli,
                    "account",
                    "get-access-token",
                    "--subscription",
                    self.subscription,
                    "--resource",
                    "https://management.azure.com/",
                    "--output",
                    "json",
                    "--only-show-errors",
                ],
                capture_output=True,
                timeout=40,
            )
            if process.returncode:
                raise AzureError(401, "CLI_LOGIN_REQUIRED")
            value = json.loads(process.stdout)
            self._token = value["accessToken"]
            self._expires = int(value.get("expires_on", time.time() + 900))
        return self._token

    def request(self, method, path, body=None):
        if not path.startswith("/") or path.startswith("//") or "://" in path:
            raise ValueError("仅允许 Azure 管理接口相对路径")
        # 只自动重试读取。写请求超时后由调用方查询状态，不能盲目重新执行远端脚本。
        for attempt in range(3 if method == "GET" else 1):
            try:
                response = self.session.request(
                    method,
                    "https://management.azure.com" + path,
                    json=body,
                    headers={"Authorization": "Bearer " + self.token()},
                    allow_redirects=False,
                    timeout=(15, 60),
                )
                if 200 <= response.status_code < 300:
                    return response.json() if response.content else {}
                try:
                    code = response.json().get("error", {}).get("code", "HTTP_ERROR")
                except ValueError:
                    code = "HTTP_ERROR"
                if (
                    method == "GET"
                    and response.status_code in {429, 500, 502, 503, 504}
                    and attempt < 2
                ):
                    time.sleep(2**attempt)
                    continue
                raise AzureError(response.status_code, code)
            except requests.RequestException:
                if method == "GET" and attempt < 2:
                    time.sleep(2**attempt)
                    continue
                raise AzureError(0, "NETWORK_RESULT_UNKNOWN") from None

    def optional(self, path):
        try:
            return self.request("GET", path)
        except AzureError as exc:
            if exc.status == 404:
                return None
            raise
