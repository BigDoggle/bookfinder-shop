"""内部回复协议只选择真实候选和图片；买家只看文字与图片。"""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Presentation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: UUID
    revision: int = Field(ge=1)
    candidate_id: UUID
    image_ids: list[UUID] = Field(default_factory=list, max_length=2)


class CustomerReply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=4000, description="发给用户的普通客服文字")
    presentations: list[Presentation] = Field(
        default_factory=list, max_length=3, description="仅列本次实际向用户介绍或确认的候选"
    )

    @field_validator("text")
    @classmethod
    def meaningful_text(cls, value):
        if not value.strip():
            raise ValueError("回复不能为空")
        return value.strip()
