"""验证官方异步子 Agent 的运行机制；模型可控，不访问任何外部 API。"""

import asyncio
import json
from typing import Any

from deepagents import create_deep_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool


@tool
async def prepare_fixture(marker: str, revision: int = 1, delay: float = 3) -> str:
    """模拟耗时准备，仅返回测试标记，不下载文件、不访问书库。"""
    await asyncio.sleep(delay)
    return json.dumps({"marker": marker, "revision": revision})


class ProbeModel(BaseChatModel):
    """只替代模型决策，不替代官方工具、SDK、调度与通知中间件。"""

    role: str

    @property
    def _llm_type(self) -> str:
        return "async-subagents-probe"

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise RuntimeError("本验证仅允许异步模型入口")

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        last = messages[-1]
        humans = [m for m in messages if isinstance(m, HumanMessage)]
        if self.role == "worker":
            request = json.loads(humans[-1].text)
            if isinstance(last, ToolMessage):
                if request.get("fail"):
                    raise RuntimeError("PROBE_EXPECTED_FAILURE")
                reply = AIMessage(
                    content=json.dumps(
                        {
                            "result": json.loads(last.text),
                            "received_human_messages": [m.text for m in humans],
                        }
                    )
                )
            else:
                reply = self.call(
                    "prepare_fixture",
                    {k: request[k] for k in ("marker", "revision", "delay") if k in request},
                )
        elif isinstance(last, ToolMessage):
            reply = AIMessage(content="ACK: " + last.text)
        elif last.additional_kwargs.get("deepagents_notification"):
            # 一次模型调用可能同时收到多个任务事件，不能只处理最后一条。
            pending = []
            for message in reversed(messages):
                if isinstance(message, AIMessage):
                    break
                if event := message.additional_kwargs.get("deepagents_notification"):
                    pending.append({"event": event, "content": message.content})
            reply = AIMessage(content="NOTICES: " + json.dumps(list(reversed(pending))))
        elif last.text.startswith("START:"):
            reply = self.call(
                "start_async_task",
                {
                    "description": last.text.removeprefix("START:"),
                    "subagent_type": "book_worker",
                },
            )
        elif last.text.startswith("UPDATE:"):
            args = json.loads(last.text.removeprefix("UPDATE:"))
            reply = self.call("update_async_task", args)
        elif last.text.startswith("CANCEL:"):
            reply = self.call(
                "cancel_async_task",
                {
                    "task_id": last.text.removeprefix("CANCEL:"),
                },
            )
        else:
            if last.text == "BUSY":
                await asyncio.sleep(5)
            reply = AIMessage(content="CHAT: " + last.text)
        return ChatResult(generations=[ChatGeneration(message=reply)])

    @staticmethod
    def call(name: str, args: dict[str, Any]) -> AIMessage:
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": name,
                    "args": args,
                    "id": "probe-" + name,
                }
            ],
        )


# 显式 isolated：只发送任务描述，不能 fork 主客服的完整历史。
supervisor = create_deep_agent(
    model=ProbeModel(role="supervisor"),
    system_prompt="仅验证任务通信，不联系客户、不操作真实资源。",
    subagents=[
        {
            "name": "book_worker",
            "description": "准备一个测试产物并报告结果。",
            "graph_id": "book_worker",
            "mode": "isolated",
        }
    ],
)
book_worker = create_deep_agent(
    model=ProbeModel(role="worker"),
    system_prompt="仅处理收到的测试任务。",
    tools=[prepare_fixture],
    subagents=[],
)
