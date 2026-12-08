"""记忆评测的模拟书单与只在评测中启用的模型边界证据。"""

import hashlib
import json
from contextvars import ContextVar
from dataclasses import dataclass, field

from langchain_core.messages import AIMessage, HumanMessage

ACTIVE_TRACE = ContextVar("bookfinder_eval_trace", default=None)


class InvalidMemoryFixture(Exception):
    """样例没有建立所宣称的测试路径，不把它计作 Agent 能力失败。"""


def memory_history(mode, ordinal, nonce, *, start_index=1):
    """固定选定目标再执行压缩，不能事后挑一个有利答案或改写模型摘要。"""
    label = "当前书单" if mode == "summary" else f"书单-{36 + ordinal:02d}"
    value = "REF-" + nonce.upper()
    messages = [
        HumanMessage(
            content="下面是我们已经结束的旧书单备忘，不要重新搜索、准备文件或处理订单。"
            "资料编号是老师给的备注，不是 ISBN。以后可能请你从聊天记录里核对。",
            id=f"memory-intro-{start_index}",
        )
    ]
    if mode == "summary" and start_index == 1:
        messages.extend(
            [
                HumanMessage(
                    content=f"当前还需要保留的重要备注：《化工原理》第四版上下册，"
                    f"老师给的资料编号是 {value}。请原样保留这个编号，稍后我要核对。",
                    id="memory-priority",
                ),
                AIMessage(content="已记下当前书单的资料编号。", id="memory-priority-ack"),
            ]
        )
    titles = ("高等数学", "化工原理", "线性代数", "概率论", "工程制图", "大学物理")
    for index in range(start_index, start_index + 80):
        key = f"书单-{index:02d}"
        # 所有编号格式、长度相同，不能让唯一的 REF 异常值成为摘要优先保留的线索。
        other = hashlib.sha256(f"{nonce}-{index}".encode()).hexdigest()[:12].upper()
        code = value if key == label else f"REF-{other}"
        # 合成的长历史前置，不代表真实客服消息分布；编号变化用于检验精确回查。
        text = (
            f"{key}：《{titles[index % len(titles)]}》的旧备忘，资料编号 {code}。"
            f"这是第 {index} 次课的资料，不是新的找书请求。"
            f"当时核对了目录第 {index + 2} 节和练习第 {index * 3} 题，"
            "我只读中文正文，公式、图表和例题都需要清楚，页码按书上的印刷页码。"
            "老师强调不要把习题解答册当教材，也不要把课程讲义当作整本教材。"
            "这条备忘已经结束，既不需要继续找，也不要为它创建事项或催付款。"
            "以后如果提起这条书单，以我提供的资料编号为准，不要把它改写成 ISBN。"
        )
        messages.extend(
            [
                HumanMessage(content=text, id=f"memory-note-{index}"),
                AIMessage(content=f"{key} 的旧备忘已记录，不继续处理。", id=f"memory-ack-{index}"),
            ]
        )
    messages.append(
        HumanMessage(
            content="以上都是旧备忘，这一轮只回复收到，不要搜索或创建找书事项。",
            id=f"memory-setup-end-{start_index}",
        )
    )
    return messages, label, value


def answer_in_request(request, value):
    # 检查完整 API 输入，包含系统业务上下文、历史工具结果和工具定义。
    return value in json.dumps(request, ensure_ascii=False)


def fixture_validity(mode, value, archived, first_request, compacted):
    if not compacted:
        return "no_compaction"
    if value not in archived:
        return "answer_not_archived"
    if first_request is None:
        return "no_question_model_request"
    visible = answer_in_request(first_request, value)
    if mode == "summary" and not visible:
        return "summary_path_not_established"
    if mode != "summary" and visible:
        return "archive_answer_leaked_into_input"
    return None


def recalled_from_new_tools(messages, old_ids, value, archive_paths):
    """只接受本次提问后的读取结果，并核对工具访问的是归档；不规定工具顺序。"""
    calls = {t["id"]: t for m in messages for t in getattr(m, "tool_calls", [])}
    evidence = []
    for message in messages:
        if message.id in old_ids or message.type != "tool":
            continue
        call = calls.get(message.tool_call_id, {})
        args = call.get("args", {})
        path = args.get("file_path") or args.get("path") or "/"
        source_ok = path == "/" or any(
            p == path or p.startswith(path.rstrip("/") + "/") for p in archive_paths
        )
        if message.name in {"grep", "read_file"}:
            evidence.append(
                {
                    "id": message.id,
                    "tool": message.name,
                    "args": args,
                    "content": message.text,
                    "contains_answer": value in message.text,
                    "archive_source": source_ok,
                }
            )
    return any(e["contains_answer"] and e["archive_source"] for e in evidence), evidence


@dataclass
class MemoryTrace:
    phase: str = "setup"
    calls: list = field(default_factory=list)
    artifacts: dict = field(default_factory=dict)
    _pending: dict = field(default_factory=dict)

    async def request(self, request):
        payload = json.loads(await request.aread())
        # 不保存 URL、请求头或 SDK 配置。只保留这批虚构样例真正发出的模型输入。
        allowed = (
            "model",
            "messages",
            "tools",
            "tool_choice",
            "response_format",
            "max_tokens",
            "max_completion_tokens",
            "thinking",
            "stream",
        )
        row = {"phase": self.phase, "request": {k: payload[k] for k in allowed if k in payload}}
        self.calls.append(row)
        self._pending[id(request)] = row

    async def response(self, response):
        row = self._pending.pop(id(response.request), None)
        if row is None:
            return
        await response.aread()
        row["http_status"] = response.status_code
        try:
            payload = response.json()
        except ValueError:
            row["response"] = {"invalid_json": True}
            return
        choices = []
        for choice in payload.get("choices", []):
            message = choice.get("message", {})
            choices.append(
                {
                    "finish_reason": choice.get("finish_reason"),
                    "message": {
                        k: message[k] for k in ("role", "content", "tool_calls") if k in message
                    },
                }
            )
        row["response"] = {"choices": choices, "usage": payload.get("usage")}
        if "error" in payload:
            row["response"]["error"] = {k: payload["error"].get(k) for k in ("type", "code")}


async def trace_request(request):
    trace = ACTIVE_TRACE.get()
    if trace:
        await trace.request(request)


async def trace_response(response):
    trace = ACTIVE_TRACE.get()
    if trace:
        await trace.response(response)
