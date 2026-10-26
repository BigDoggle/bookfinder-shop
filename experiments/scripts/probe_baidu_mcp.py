"""用本人应用 OAuth 令牌核对百度官方托管 MCP 的实际工具能力。"""

import argparse
import asyncio
import json
import logging
import re
import secrets
import string
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

from mcp import ClientSession
from mcp.client.sse import sse_client
from probe_baidu_netdisk import secure_json

ROOT = Path(__file__).resolve().parents[2]


def parse_result(result):
    if result.structuredContent:
        return result.structuredContent
    values = []
    for block in result.content:
        if getattr(block, "type", None) == "text":
            try:
                values.append(json.loads(block.text))
            except ValueError:
                pass
    return values[0] if len(values) == 1 else values


def find_value(value, names):
    if isinstance(value, dict):
        for key in names:
            if value.get(key):
                return value[key]
        for child in value.values():
            result = find_value(child, names)
            if result:
                return result
    if isinstance(value, list):
        for child in value:
            result = find_value(child, names)
            if result:
                return result
    return None


async def main(action, *, root_file=False):
    # SSE 入口按官方格式携带令牌；禁止 HTTP SDK 记录含令牌的请求 URL。
    logging.disable(logging.CRITICAL)
    auth = secure_json("baidu-netdisk-oauth.dpapi")
    record_name = "root-upload-result.json" if root_file else "upload-result.json"
    url = "https://mcp-pan.baidu.com/sse?" + urlencode({"access_token": auth["access_token"]})
    async with asyncio.timeout(70), sse_client(url, timeout=20, sse_read_timeout=35) as streams:
        async with ClientSession(*streams, read_timeout_seconds=timedelta(seconds=30)) as client:
            await client.initialize()
            response = await client.list_tools()
            tools = [
                {
                    "name": tool.name,
                    "required": tool.inputSchema.get("required", []),
                    "parameters": {
                        name: {k: v for k, v in prop.items() if k in {"type", "description"}}
                        for name, prop in tool.inputSchema.get("properties", {}).items()
                        if "token" not in name.lower()
                    },
                }
                for tool in response.tools
            ]
            folder = ROOT / "var/runs/baidu-netdisk"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "mcp-tools.json").write_text(
                json.dumps(tools, ensure_ascii=False, indent=2), encoding="utf8"
            )
            print(
                json.dumps(
                    {"mcp_initialized": True, "tool_names": [tool["name"] for tool in tools]}
                )
            )
            if action == "check":
                upload = json.loads((folder / record_name).read_text("utf8"))
                for name, arguments in [
                    ("get_quota", {}),
                    ("file_meta", {"fsids": [upload["fs_id"]]}),
                ]:
                    result = await client.call_tool(name, arguments)
                    text = " ".join(getattr(block, "text", "") for block in result.content)
                    codes = re.findall(r'"errno"\s*:\s*(-?\d+)', text)
                    print(
                        json.dumps(
                            {
                                "tool": name,
                                "tool_error": result.isError,
                                "error_codes": [int(code) for code in codes],
                            }
                        )
                    )
            if action == "share":
                if "file_sharelink_set" not in [tool.name for tool in response.tools]:
                    raise RuntimeError("SHARE_TOOL_NOT_AVAILABLE")
                upload = json.loads((folder / record_name).read_text("utf8"))
                pwd = "".join(
                    secrets.choice(string.ascii_lowercase + string.digits) for _ in range(4)
                )
                result = await client.call_tool(
                    "file_sharelink_set",
                    {
                        "fsid_list": json.dumps([str(upload["fs_id"])]),
                        "period": 1,
                        "pwd": pwd,
                        "remark": "Self-generated API validation",
                    },
                )
                value = parse_result(result)
                # 调试错误也不回显令牌、提取码或请求 URL。
                raw_text = " ".join(getattr(block, "text", "") for block in result.content)
                safe_error = re.sub(
                    r"https?://\S+",
                    "[url omitted]",
                    raw_text.replace(auth["access_token"], "[redacted]").replace(pwd, "[redacted]"),
                )[:250]
                link = find_value(value, ["short_url", "shorturl", "link", "share_url"])
                if (
                    result.isError
                    or not isinstance(link, str)
                    or not link.startswith(("https://pan.baidu.com/", "http://pan.baidu.com/"))
                ):
                    print(
                        json.dumps(
                            {
                                "share_created": False,
                                "tool_error": result.isError,
                                "error_code": find_value(value, ["errno", "error_code", "code"]),
                                "response_keys": list(value) if isinstance(value, dict) else [],
                                "detail": safe_error,
                            }
                        )
                    )
                    return 1
                secure_json(
                    "baidu-root-share.dpapi" if root_file else "baidu-netdisk-share.dpapi",
                    {
                        "link": link.replace("http://", "https://", 1),
                        "pwd": pwd,
                        "period": 1,
                        "fs_id": upload["fs_id"],
                    },
                )
                print(
                    json.dumps(
                        {
                            "share_created": True,
                            "period_days": 1,
                            "password_protected": True,
                            "share_saved_encrypted": True,
                        }
                    )
                )


if __name__ == "__main__":
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("action", nargs="?", default="list", choices=["list", "share", "check"])
        parser.add_argument("--root-file", action="store_true", help="只验证已上传的根目录测试文件")
        args = parser.parse_args()
        raise SystemExit(asyncio.run(main(args.action, root_file=args.root_file)) or 0)
    except Exception as exc:
        print(json.dumps({"status": "failed", "error_type": type(exc).__name__}))
        raise SystemExit(1) from None
