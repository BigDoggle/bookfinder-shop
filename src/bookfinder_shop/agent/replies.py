"""网页回复协议及旧检查点的任务引用兼容。"""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema


class Presentation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: UUID
    revision: int = Field(ge=1)
    candidate_id: UUID
    image_ids: list[UUID] = Field(default_factory=list, max_length=2)


class CustomerReply(BaseModel):
    """结束本轮处理并提交网页回复，或决定本轮不发送。

    已有足够信息回答当前问题，或需要向用户追问时使用；不要为了继续使用工具而扩大查询。
    回查得到的原文足以回答且无冲突时，直接提交答案。text 是客户可见文字。
    """

    model_config = ConfigDict(extra="forbid")
    text: str = Field(default="", max_length=4000, description="发给用户的回复正文；不发送时留空")
    send: bool = Field(
        default=True,
        description="结合上下文决定是否向客户发送消息；用户致谢、表情或自然收尾时也可以为 false",
    )
    # 读取旧检查点时保留任务关联。新 Router 的工具定义不再包含逐本引用。
    presentations: SkipJsonSchema[list[Presentation]] = Field(default_factory=list, max_length=3)

    @model_validator(mode="before")
    @classmethod
    def discard_silent_draft(cls, value):
        # 一旦 Router 选择静默，正文和引用都不会进入用户对话。
        if isinstance(value, dict) and value.get("send") is False:
            return {"send": False}
        return value

    @model_validator(mode="after")
    def meaningful_text(self):
        self.text = self.text.strip()
        if self.send and not self.text:
            raise ValueError("回复不能为空")
        return self


class TaskResultReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: UUID
    revision: int = Field(ge=1)


class WebReply(CustomerReply):
    """Router 完成本轮发言，引用提供任务卡片的对话定位点。"""

    model_config = ConfigDict(title="CustomerReply")
    text: str = Field(default="", max_length=8000, description="发给用户的完整正文；静默时留空")
    task_results: list[TaskResultReference] = Field(
        default_factory=list,
        max_length=5,
        description="本次转达的已回报任务与版本；确认接单、说明正在处理时省略",
    )
