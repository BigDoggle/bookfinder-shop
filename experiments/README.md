# 独立实验

- [异步任务验证](async_subagents/README.md)使用可控的 Worker 验证独立上下文和任务通知。
- `scripts/browser_book_sources.mjs` 和 `scripts/anna_browser_probe.mjs` 用于书目查询研究。
- `scripts/audit_libgen_mcp.mjs` 枚举 MCP 工具，可选择查询书目。Node.js 依赖在当前目录用 `npm ci` 安装。
- `feishu_notify/send_test.py` 用于显式测试告警。默认回归不发送外部消息。
- `agent_eval/memory.py` 提供独立的记忆评测样例和输入观测。
