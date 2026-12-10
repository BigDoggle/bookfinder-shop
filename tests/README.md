# 测试

运行方法见[开发说明](../docs/development.md)。`test_web_lookup.py` 通过真实 HTTP 应用、SQLite 和可控模型验证 Router/Worker 通路。数据库、附件和持久化检查点都在每个用例自己的临时目录中创建，结束后清理。`test_agent_memory.py` 单独验证压缩、归档、预算和检查点，`test_worker_research.py` 核对联网工具的来源与访问限制。

浏览器悬浮、复制和时间样式见 `frontend-message-meta.browser.cjs`。需要本地网页、Playwright 和 Edge（或设置 BROWSER_CHANNEL）。Linux 的 `test_deploy.py` 用临时目录检查版本切换与恢复。
