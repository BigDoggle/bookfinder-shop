"""内部回复协议只选择真实候选和图片；买家只看文字与图片。"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Presentation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: UUID
    revision: int = Field(ge=1)
    candidate_id: UUID
    image_ids: list[UUID] = Field(default_factory=list, max_length=2)


class CustomerReply(BaseModel):
    """结束本轮处理并提交客服回复，或决定本轮不发送。

    已有足够信息回答当前问题，或需要向用户追问时使用；不要为了继续使用工具而扩大查询。
    回查得到的原文足以回答且无冲突时，直接提交答案。text 是客户可见文字，
    presentations 只在向用户介绍或确认真实候选时填写；普通文字回复传空列表。
    """

    model_config = ConfigDict(extra="forbid")
    text: str = Field(
        default="", max_length=4000, description="发给用户的普通客服文字；不发送时留空"
    )
    send: bool = Field(
        default=True,
        description="结合上下文决定是否向客户发送消息；用户致谢、表情或自然收尾时也可以为 false",
    )
    presentations: list[Presentation] = Field(
        default_factory=list, max_length=3, description="仅列本次实际向用户介绍或确认的候选"
    )

    @model_validator(mode="after")
    def meaningful_text(self):
        self.text = self.text.strip()
        if self.send and not self.text:
            raise ValueError("回复不能为空")
        if not self.send and (self.text or self.presentations):
            raise ValueError("不发送时文字和图片必须为空")
        return self


class TaskResultReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: UUID
    revision: int = Field(ge=1)

    mode: Literal["quote", "summarize"] = Field(
        default="quote", description="附上原稿或使用 Router 自己的整合正文"
    )


class WebReply(CustomerReply):
    """由 Router 决定发言、采用原稿、综合或者静默。"""

    model_config = ConfigDict(title="CustomerReply")
    text: str = Field(default="", max_length=8000)
    task_results: list[TaskResultReference] = Field(
        default_factory=list, max_length=5, description="本次采用的任务和版本"
    )

    @model_validator(mode="before")
    @classmethod
    def normalize_shared_mode(cls, data):
        # 模型偶尔在外层重复填写所有引用共有的 mode。只归一化等价写法，任务和版本仍逐条核验。
        if isinstance(data, dict) and (mode := data.get("mode")) in ("quote", "summarize"):
            refs = data.get("task_results")
            if (
                isinstance(refs, list)
                and refs
                and all(isinstance(ref, dict) and ref.get("mode", mode) == mode for ref in refs)
            ):
                return {
                    **{key: value for key, value in data.items() if key != "mode"},
                    "task_results": [{**ref, "mode": mode} for ref in refs],
                }
        return data

    @model_validator(mode="after")
    def meaningful_text(self):
        if not self.task_results:
            return super().meaningful_text()
        if not self.send:
            raise ValueError("不发送时不能引用任务结果")
        self.text = self.text.strip()
        if not self.text and any(ref.mode == "summarize" for ref in self.task_results):
            raise ValueError("整合任务时请提供正文")
        return self
