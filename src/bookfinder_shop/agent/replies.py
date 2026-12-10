"""内部回复协议只选择真实候选和图片；访客只看文字与图片。"""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Presentation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: UUID
    revision: int = Field(ge=1)
    candidate_id: UUID
    image_ids: list[UUID] = Field(default_factory=list, max_length=2)


class CustomerReply(BaseModel):
    """结束本轮处理并提交网页回复，或决定本轮不发送。

    已有足够信息回答当前问题，或需要向用户追问时使用；不要为了继续使用工具而扩大查询。
    回查得到的原文足以回答且无冲突时，直接提交答案。text 是客户可见文字，
    presentations 只在向用户介绍或确认真实候选时填写；普通文字回复传空列表。
    """

    model_config = ConfigDict(extra="forbid")
    text: str = Field(default="", max_length=4000, description="发给用户的回复正文；不发送时留空")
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


class WebReply(CustomerReply):
    """Router 完成本轮发言。引用用来核验任务版本和来源。"""

    model_config = ConfigDict(title="CustomerReply")
    text: str = Field(default="", max_length=8000, description="发给用户的完整正文；静默时留空")
    task_results: list[TaskResultReference] = Field(
        default_factory=list, max_length=5, description="本次答复依据的任务和版本"
    )

    @model_validator(mode="after")
    def check_silent_references(self):
        if not self.send and self.task_results:
            raise ValueError("不发送时不能引用任务结果")
        return self
