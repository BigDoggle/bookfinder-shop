"""本地和云端使用相同变量名，秘密只从当前进程读取。"""

import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    api_key: str = field(repr=False)
    model: str = "deepseek-flash"
    base_url: str = "https://api.deepseek.com"
    storage_root: Path = Path("var/bookfinder")
    log_root: Path = Path("var/logs/agent")
    input_tokens: int = 32000
    max_model_calls: int = 12
    max_tool_calls: int = 24
    timeout: float = 180
    concurrency: int = 4
    run_worker: bool = False
    console_token: str = field(default="", repr=False)
    simulated_payment: bool = False

    def __post_init__(self):
        if not 1 <= self.concurrency <= 16:
            raise ValueError("会话并发数必须为 1～16")
        if not 1 <= self.max_model_calls <= 50 or not 1 <= self.max_tool_calls <= 100:
            raise ValueError("模型或工具调用次数超出允许配置范围")
        if not 10 <= self.timeout <= 900:
            raise ValueError("单轮时限必须为 10～900 秒")

    @classmethod
    def from_env(cls):
        dsn, key = os.getenv("BOOKFINDER_DATABASE_URL"), os.getenv("API_KEY_DEEPSEEK")
        if not dsn or not key:
            raise ValueError("需要 BOOKFINDER_DATABASE_URL 和 API_KEY_DEEPSEEK")
        tokens = int(os.getenv("BOOKFINDER_INPUT_TOKENS", "32000"))
        if not 4000 <= tokens <= 200000:
            raise ValueError("输入预算必须在 4000～200000 之间，并符合所选模型限制")
        return cls(
            database_url=dsn,
            api_key=key,
            model=os.getenv("DEEPSEEK_MODEL", "deepseek-flash"),
            base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
            storage_root=Path(os.getenv("BOOKFINDER_STORAGE_ROOT", "var/bookfinder")),
            log_root=Path(os.getenv("BOOKFINDER_LOG_ROOT", "var/logs/agent")),
            input_tokens=tokens,
            max_model_calls=int(os.getenv("BOOKFINDER_MAX_MODEL_CALLS", "12")),
            max_tool_calls=int(os.getenv("BOOKFINDER_MAX_TOOL_CALLS", "24")),
            timeout=float(os.getenv("BOOKFINDER_RUN_TIMEOUT", "180")),
            concurrency=int(os.getenv("BOOKFINDER_AGENT_CONCURRENCY", "4")),
            run_worker=os.getenv("BOOKFINDER_RUN_WORKER", "0") == "1",
            console_token=os.getenv("BOOKFINDER_CONSOLE_TOKEN", ""),
            simulated_payment=os.getenv("BOOKFINDER_SIMULATED_PAYMENT", "0") == "1",
        )
