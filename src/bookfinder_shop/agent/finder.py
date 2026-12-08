"""找书子任务：独立 thread，只向主客服交回事实。"""

import json
from typing import Literal
from uuid import UUID

from deepagents import (
    GeneralPurposeSubagentProfile,
    HarnessProfile,
    create_deep_agent,
    register_harness_profile,
)
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.structured_output import ToolStrategy
from pydantic import BaseModel, ConfigDict, Field

from .context import RunContext
from .harness import attach_viewed_images, build_model
from .media import MAX_MODEL_IMAGES, MediaStore
from .tools import make_tools

FINDER_PROMPT = """你只负责一个找书事项，不接触客户，不写客服话术。
输入是已保存的要求。可以调整搜索词，候选仍须满足原要求。未知作者或版次保持为空。
明确匹配时搜索并安排准备，然后返回 waiting_file。
prepare_book 只安排后台任务。continuation.action=wait_for_file 时，用 FindingReport 提交
waiting_file 并结束本次执行，不在本次运行中等待下载完成，也不循环调用 get_download。
运行层保留任务、候选和检查点，文件可查看或最终失败后会用同一 thread 恢复你。
mode=resume 时先看输入 files 的最新快照：可读就继续抽查，失败按 error 处理；
仍需等待才再次返回 waiting_file。不要为了返回结论而重新搜索或重复准备已有任务。
存在多个难以区分的版本时返回 need_input，不要把候选都下载。
没有符合要求的结果时返回 not_found。无法继续时返回 blocked。
文件可查看后，调用 inspect_book_pages 读取 page_count，再抽样查看真实页图。
整本不超过 10 页就全部查看。更长的书大约看 10 页，同一文件最多 12 页：
第 1 页，第 2 到第 4 页，再在约 20%、40%、60%、80% 处各看一页，
并在靠近结尾、避开最后几页处看一页。
抽到空白页或广告页是正常的，再看它前面或后面一两页；相邻页正常即可。
每看完一批，用简短事实记下这一批，再看下一批。全部抽完后再下结论。
由你判断是不是要求的书、抽到的正文能否阅读。
判断通过才返回 ready_to_confirm，image_ids 只放封面或书名页，最多 6 个。
checked 最多 8 条，note 最多 500 字。结论格式无效时按反馈缩短后重新提交，
不要重做已完成的搜索和看页。
工具 error.action 为 retry 时，按 message 改正参数或稍后重试一次。
action 为 stop 时不要重复调用；登录、授权和额度问题返回 blocked。
正文对不上、只有试读或无法阅读时返回 not_found 或 blocked，不要让用户确认。
不要索取或转述下载地址。结论只描述核对事实和不确定项。
"""


def sample_covers(page_count, pages):
    """抽查是否已经打开足够的真实页。不判断页的内容。"""
    try:
        viewed = {int(page) for page in pages}
        total = int(page_count)
    except (TypeError, ValueError):
        return False
    if total < 1 or not viewed <= set(range(1, total + 1)):
        return False
    if total <= 10:
        return viewed == set(range(1, total + 1))
    latter = max(5, (total + 1) // 2)
    return (
        len(viewed) >= 8
        and 1 in viewed
        and bool(viewed & {2, 3, 4})
        and any(page >= latter for page in viewed)
    )


class FinderVision(AgentMiddleware):
    """子任务需要看见刚打开的页图，但不读取主会话收件箱。"""

    def __init__(self, media, telemetry):
        self.media, self.telemetry = media, telemetry

    async def awrap_model_call(self, request, handler):
        request = await attach_viewed_images(request, self.media, self.telemetry, MAX_MODEL_IMAGES)
        return await handler(request)


class FindingReport(BaseModel):
    """提交当前阶段结论并结束本次子 Agent 执行。

    waiting_file 是正常交还控制权，任务与检查点保留，文件就绪或最终失败后会恢复执行。
    它不是找书失败，也不需要在提交前反复查询直到文件完成。
    """

    model_config = ConfigDict(extra="forbid")
    item_id: UUID
    revision: int = Field(ge=1)
    category: Literal["waiting_file", "ready_to_confirm", "need_input", "not_found", "blocked"] = (
        Field(
            description=(
                "waiting_file：后台已安排但文件未就绪，正常结束本次执行并等待事件恢复；"
                "ready_to_confirm：已完成真实页图抽查，可交主客服确认；"
                "need_input：识别目标仍有必须向用户澄清的信息；"
                "not_found：没有符合要求的候选；blocked：当前因错误等原因无法继续。"
            )
        )
    )
    candidate_ids: list[str] = Field(default_factory=list, max_length=8)
    image_ids: list[str] = Field(default_factory=list, max_length=6)
    checked: list[str] = Field(default_factory=list, max_length=8)
    uncertain: list[str] = Field(default_factory=list, max_length=8)
    note: str = Field(default="", max_length=500)


def accept_report(item, report):
    """旧版本、错事项或未落库的候选不能成为主客服的结论。"""
    known = {entry["id"] for entry in item["candidates"]}
    stale = report.item_id != item["id"] or report.revision != item["revision"]
    unknown = any(candidate_id not in known for candidate_id in report.candidate_ids)
    if stale or unknown or (report.category == "ready_to_confirm" and not report.candidate_ids):
        return FindingReport(
            item_id=item["id"],
            revision=item["revision"],
            category="blocked",
            note="结论与当前事项不一致",
        )
    return report


def build_finder(settings, repository, books, telemetry, checkpointer, model=None):
    if model is None:
        model = build_model(settings)
    register_harness_profile(
        f"openai:{settings.model}",
        HarnessProfile(
            general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
            excluded_tools=frozenset(
                {"execute", "task", "write_file", "edit_file", "delete", "write_todos"}
            ),
        ),
    )
    names = {"search_books", "prepare_book", "get_download", "inspect_book_pages", "view_images"}
    media = MediaStore(settings.storage_root, repository)
    tools = [tool for tool in make_tools(repository, books, telemetry, media) if tool.name in names]
    return create_deep_agent(
        model=model,
        system_prompt=FINDER_PROMPT,
        tools=tools,
        response_format=ToolStrategy(FindingReport.model_json_schema()),
        checkpointer=checkpointer,
        context_schema=RunContext,
        middleware=[FinderVision(media, telemetry)],
    )


def finder_message(item, mode, files=None):
    body = {
        "item_id": str(item["id"]),
        "revision": item["revision"],
        "expected": item["expected"],
        "mode": mode,
    }
    if files is not None:
        body["files"] = files
    return json.dumps(body, ensure_ascii=False, default=str)
