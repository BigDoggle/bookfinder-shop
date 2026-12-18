# 开发说明

## 网页找书助手

按仓库 README 安装项目。Windows 下执行 `./scripts/start_agent_local.ps1 -Port 8765`，在浏览器打开 `http://127.0.0.1:8765`。需要环境变量 `API_KEY_DEEPSEEK`。启动脚本默认使用 `var/bookfinder/web.sqlite3`，已有本地数据时请把 `BOOKFINDER_SQLITE_PATH` 指向原文件。相邻的 `.checkpoints` 文件保存 Router 和 Worker 的检查点。

其他系统可设置 `BOOKFINDER_SQLITE_PATH` 后运行 `bookfinder-console`。网页使用一个固定的共享工作区，多个浏览器读写同一份历史。页面在浏览器里记住上次打开的对话，聊天内容由服务器保存。

### 书源

Z-Library 使用 `ZLIBRARY_LOGIN_FILE` 或 `ZLIBRARY_ORIGIN`、`ZLIBRARY_EMAIL`、`ZLIBRARY_PASSWORD` 配置。未配置书源时通用聊天和公开网页工具仍可运行。

从 [LibGen MCP 官方发布页](https://github.com/jmrplens/libgen-mcp/releases/tag/v2.2.1) 选择对应平台的程序，核对发布方提供的 SHA-256。将其命名为 `libgen-mcp`（Windows 为 `libgen-mcp.exe`），放在用户或系统的 `PATH` 目录。重新打开终端，在项目目录外执行 `libgen-mcp --version`。网页与命令行共用同一发现逻辑，优先采用显式参数和 `LIBGEN_MCP_EXECUTABLE`，其余情况自动从 `PATH` 查找。安装或更新路径后重启网页服务。

启动事件 `server.started` 记录启用的书源。通过 `lookup.search_completed` 查看各来源的状态、适配器尝试次数、错误类型及剩余冷却时间。核对 Z-Library 实际请求时，在 `book.log` 中看 `action=search`、`action=login` 和冷却跳过的 `skipped=true`。命令行单独检查可用 `bookfinder search --help`。无需把 MCP 二进制、书库账号或凭据放进仓库。

Z-Library 登录状态随服务进程复用。登录限流后优先按响应中的 `Retry-After` 等待，缺少该响应头时默认冷却 300 秒，可用 `ZLIBRARY_LOGIN_COOLDOWN_SECONDS` 设置。

### 测试

```sh
python -m unittest discover -s tests -v
node --test tests/frontend-http.test.cjs
ruff check src tests scripts infra/azure/deploy.py
```

SQLite 回归在临时目录执行，以可控模型和书源验证共享历史、服务重启、并行任务、续问、取消、图片与链接。CI 与本地运行同一套 SQLite 回归，不需要单独启动数据库服务。生产部署与回退见[部署说明](deployment.md)。
