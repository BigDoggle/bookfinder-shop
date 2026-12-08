"""对固定版本上游方法做离线反例验证；不登录、不联网、不执行仓库入口。"""

import ast
import asyncio
import base64
import copy
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
REF = ROOT / "var" / "references"
CV = REF / "cv-cat--XianYuApis" / "goofish_live.py"
SDK = REF / "DoLovya--pyxianyu" / "src" / "pyxianyu" / "xianyu_live.py"
RESULTS = []


class NullLogger:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None


def load_methods(path, names, extra=None):
    # 只编译指定方法，不执行上游 import、JS、登录、自动回声或商品发布入口。
    tree = ast.parse(path.read_text("utf-8-sig"))
    selected = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            method = copy.deepcopy(node)
            method.returns = None
            for arg in method.args.args + method.args.kwonlyargs:
                arg.annotation = None
            selected.append(method)
    if {n.name for n in selected} != set(names):
        raise ValueError(f"指定方法缺失: {path.name}")
    env = {
        "json": json,
        "asyncio": asyncio,
        "base64": base64,
        "time": time,
        "logger": NullLogger(),
        "generate_mid": lambda: "probe-mid",
        "generate_uuid": lambda: "probe-uuid",
        "make_text": lambda text: {"type": "text", "text": text},
        "decrypt": lambda data: data.removeprefix("encoded:"),
    }
    env.update(extra or {})
    exec(
        compile(
            ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[])), str(path), "exec"
        ),
        env,
    )
    return env


class RecordingSocket:
    def __init__(self):
        self.sent = []

    async def send(self, data):
        self.sent.append(json.loads(data))


def event(sender="buyer", text="找书", *, encoded=True, image=False):
    # 合成结构仅验证方法的控制流，不声称等价于平台完整线报文。
    content = {"contentType": 2, "image": {"pics": [{"url": "https://example.invalid/cover.png"}]}}
    value = {
        "1": {
            "2": "chat-a@goofish",
            "10": {
                "reminderTitle": "测试用户",
                "senderUserId": sender,
                "reminderContent": text,
            },
            "6": {"3": json.dumps(content) if image else ""},
        }
    }
    return {"data": ("encoded:" if encoded else "") + json.dumps(value)}


def push(*events):
    return {"body": {"syncPushPackage": {"data": list(events)}}}


def check(name, condition, observed):
    RESULTS.append({"case": name, "verified": bool(condition), "observed": observed})
    if not condition:
        raise AssertionError(name)


async def probe_cv():
    methods = load_methods(CV, {"handle_message", "send_msg"})

    async def run(packet):
        seen = []

        async def send(ws, cid, toid, message):
            seen.append({"cid": cid, "toid": toid, "message": message})

        self = SimpleNamespace(myid="seller", send_msg=send)
        await methods["handle_message"](self, packet, None)
        return seen

    seen = await run(push(event()))
    check("cv_encoded_text_echo", len(seen) == 1, "编码分支生成一条回声文本")
    seen = await run(push(event(encoded=False)))
    check("cv_plain_json_dropped", not seen, "合法 JSON 分支解析后未进入处理逻辑")
    seen = await run(push(event(text="第一条"), event(text="第二条")))
    check(
        "cv_batch_only_first",
        len(seen) == 1 and "第一条" in seen[0]["message"]["text"],
        "两条合成输入仅处理第一条",
    )
    seen = await run(push(event(sender="seller")))
    check(
        "cv_own_message_not_filtered",
        len(seen) == 1 and seen[0]["toid"] == "seller",
        "未过滤自己的消息",
    )
    seen = await run(push(event(text="[图片]", image=True)))
    check(
        "cv_image_payload_not_forwarded",
        len(seen) == 1 and seen[0]["message"]["type"] == "text",
        "只使用图片提醒文字，没有输出图片引用",
    )
    await run(push({"unexpected": True}))
    check("cv_malformed_swallowed", True, "格式错误被捕获后静默返回，调用者得不到失败信息")

    socket = RecordingSocket()
    self = SimpleNamespace(myid="seller")
    for value in (
        {"type": "text", "text": "亲，是这本吗？"},
        {
            "type": "image",
            "image_url": "https://example.invalid/cover.png",
            "width": 600,
            "height": 800,
        },
    ):
        returned = await methods["send_msg"](self, socket, "chat-a", "buyer", value)
        frame = socket.sent[-1]
        custom = frame["body"][0]["content"]["custom"]
        payload = json.loads(base64.b64decode(custom["data"]))
        check(
            "cv_send_" + value["type"],
            payload["contentType"] == (1 if value["type"] == "text" else 2),
            "生成对应类型的发送结构；未访问平台",
        )
        check(
            "cv_no_receipt_" + value["type"], returned is None, "ws.send 完成即返回，无平台确认结果"
        )


async def probe_sdk():
    def parse_id(body, *, sent_uuid=None):
        # 此处由上游真实 _parse_message_id 覆盖；默认不提供成功回退。
        raise AssertionError("未载入解析方法")

    methods = load_methods(
        SDK,
        {"send_msg", "_parse_message_id", "_wait_for_mid"},
        {
            "SentMessageReceipt": lambda **kw: SimpleNamespace(**kw),
            "_parse_message_id": parse_id,
            "_ack_message": lambda *args: asyncio.sleep(0),
            "LwpTimeout": TimeoutError,
        },
    )

    async def rejected(*args):
        return {"code": 500, "message": "synthetic rejection"}, {}, "probe-mid"

    self = SimpleNamespace(myid="seller", _send_lwp_and_wait=rejected)
    receipt = await methods["send_msg"](
        self, None, "chat-a", "buyer", {"type": "text", "text": "测试"}
    )
    check(
        "sdk_error_receipt_uuid_fallback",
        receipt.status_code == 500 and receipt.parse_path == "sent_uuid_fallback",
        "合成业务错误仍生成回执，本地 uuid 不能当平台成功",
    )

    class SingleReaderSocket:
        def __init__(self):
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.entered.is_set():
                raise RuntimeError("concurrent websocket reader")
            self.entered.set()
            await self.release.wait()
            raise StopAsyncIteration

    socket = SingleReaderSocket()
    first = asyncio.create_task(methods["_wait_for_mid"](None, socket, {}, "m1", timeout_sec=1))
    try:
        await asyncio.wait_for(socket.entered.wait(), 1)
        try:
            await methods["_wait_for_mid"](None, socket, {}, "m2", timeout_sec=1)
        except RuntimeError as exc:
            check(
                "sdk_concurrent_reads_conflict",
                str(exc) == "concurrent websocket reader",
                "两个等待回执操作直接竞争同一连接的读取权",
            )
        else:
            raise AssertionError("未复现并发读取")
    finally:
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)


async def main():
    await probe_cv()
    await probe_sdk()
    versions = {}
    for name in ("cv-cat--XianYuApis", "DoLovya--pyxianyu"):
        versions[name] = subprocess.check_output(
            ["git", "-C", str(REF / name), "rev-parse", "HEAD"], text=True
        ).strip()
    report = {
        "scope": "offline_upstream_method_counterexamples",
        "live_platform_tested": False,
        "decryption": "stubbed; only handler control flow tested",
        "versions": versions,
        "checks": RESULTS,
    }
    target = ROOT / "docs/research/evidence/xianyu-offline-probe.json"
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {"verified": len(RESULTS), "live_platform_tested": False, "report": str(target)},
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
