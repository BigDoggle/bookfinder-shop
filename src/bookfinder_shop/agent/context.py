"""可注入工具的运行上下文只含标识与预算，绝不携带模型 Key 或数据库连接串。"""

from dataclasses import dataclass


@dataclass
class RunContext:
    cid: str
    run_id: str
    model: str
    max_model_calls: int = 12
    max_tool_calls: int = 24
    token_budget: int = 256000
    seen_seq: int = 0
    # main 吸收用户收件箱；finder 只相信已保存的事项版本。
    actor: str = "main"
    finding_item_id: str | None = None
    finding_revision: int | None = None
    source_seqs: tuple[int, ...] = ()
    book_link_only: bool = False
    model_calls: int = 0
    tool_calls: int = 0
    total_tokens: int = 0

    @classmethod
    def create(cls, cid, run_id, settings):
        return cls(
            str(cid),
            run_id,
            settings.model,
            settings.max_model_calls,
            settings.max_tool_calls,
            settings.input_tokens * 8,
        )
