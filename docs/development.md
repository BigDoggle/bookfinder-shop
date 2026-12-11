# 开发说明

## 网页找书助手

按仓库 README 安装项目。Windows 下执行 `./scripts/start_agent_local.ps1 -Port 8765`，在浏览器打开 `http://127.0.0.1:8765`。需要环境变量 `API_KEY_DEEPSEEK`。启动脚本默认使用 `var/bookfinder/web.sqlite3`，已有本地数据时请把 `BOOKFINDER_SQLITE_PATH` 指向原文件。相邻的 `.checkpoints` 文件保存 Router 和 Worker 的检查点。

其他系统可设置 `BOOKFINDER_SQLITE_PATH` 后运行 `bookfinder-console`。网页使用一个固定的共享工作区，多个浏览器读写同一份历史。页面在浏览器里记住上次打开的对话，聊天内容由服务器保存。

### 书源

Z-Library 使用 `ZLIBRARY_LOGIN_FILE` 或 `ZLIBRARY_ORIGIN`、`ZLIBRARY_EMAIL`、`ZLIBRARY_PASSWORD` 配置。安娜书库通过 LibGen MCP 检索，使用 `LIBGEN_MCP_EXECUTABLE` 指定本机 MCP 可执行文件。未配置书源时通用聊天仍可运行。使用 `bookfinder search --help` 查看独立检索参数。

Z-Library 登录状态随服务进程复用。登录限流后优先按响应中的 `Retry-After` 等待，缺少该响应头时默认冷却 300 秒，可用 `ZLIBRARY_LOGIN_COOLDOWN_SECONDS` 设置。

### 测试

```sh
python -m unittest discover -s tests -v
node --test tests/frontend-http.test.cjs
ruff check src tests scripts infra/azure/deploy.py
```

SQLite 回归在临时目录执行，以可控模型和书源验证共享历史、服务重启、并行任务、续问、取消、图片与链接。CI 与本地运行同一套 SQLite 回归，不需要单独启动数据库服务。生产部署与回退见[部署说明](deployment.md)。
