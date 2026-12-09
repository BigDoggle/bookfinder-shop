# 保留的实验

这些脚本用于复核已完成的研究，不是正式 HTTP 服务，也没有店铺接入。原型中针对《化工原理》的固定书目只代表历史样本，正式接口按[模块设计](../docs/design/book-finding.md)重新提炼。

| 文件 | 用途 |
| --- | --- |
| `scripts/local_account_download.py` | 本地窗口输入、DPAPI 凭据和《化工原理》账号下载实验；带已有文件核验与复用 |
| `scripts/open-account-window.ps1` | 打开本地输入窗口，不通过命令行传密码 |
| `scripts/run-saved-account.ps1` | 使用当前 Windows 用户的加密配置运行实验 |
| `scripts/download_public_book.py` | 对已获得的公开下载地址做传输与严格续传核验 |
| `scripts/render_book_validation.py` | 渲染封面、目录和指定页面供内容核验 |
| `scripts/browser_book_sources.mjs` | 高教社同源书目检索与详情原型 |
| `scripts/anna_browser_probe.mjs` | Anna 同源检索原型，不负责创建浏览器或整个慢速下载流程 |
| `scripts/audit_libgen_mcp.mjs` | MCP 工具枚举，以及显式开启的历史样本搜索、下载实验 |
| `scripts/test_*.py` | 17 项离线边界测试，不提交真实凭据 |
| `async_subagents/` | 官方 Agent Server 异步子 Agent 轻量验证；独立依赖与可控模型，不访问真实书库或正式环境 |
| `agent_eval/` | 真实模型评测样例、记忆前置条件及 API 输入输出审阅；书源与交易使用隔离替身，运行说明见[记忆评测复核](../docs/research/agent-memory-evaluation.md) |
| `feishu_notify/send_test.py` | 用环境变量中的应用凭据向指定用户发一条飞书文本，确认主动通知。不读取日志，不决定何时告警 |

在根目录建立 `.venv` 并安装 `.[experiments]`，再用 `.venv/Scripts/python.exe` 执行 Python 脚本。各通用脚本的参数见 `--help`。浏览器模块需要调用方提供已进入对应站点的 `cdp`，不能直接 `node` 执行即完成会话建立。

MCP 实验使用 Node.js 24：在本目录 `npm ci --ignore-scripts --no-audit --no-fund`，然后 `npm run mcp:smoke`。默认仅本地启动并枚举工具，不消耗下载配额。`--search`、`--additional`、`--download` 会请求外部服务，按需执行。新记录写入 `var/runs/mcp`，不会覆盖历史证据。

本机已保留 v2.2.1 Windows 二进制 `var/tools/libgen-mcp/libgen-mcp.exe`。其他机器需从 [官方发布页](https://github.com/jmrplens/libgen-mcp/releases/tag/v2.2.1)取得适用构建，核对 `docs/research/evidence/open-source-tests/release-binary-checksums.json`；脚本当前按 Windows 路径配置。

第三方参考工作副本只保留 libgen-mcp、Shelfmark 和 zlibrary-mcp，位于 `var/references`，不被实验运行隐式加载。其余项目通过研究报告中的仓库 URL 和 `reference-projects.json` 的 commit 定位，需要时按该版本恢复，不保留重复 SDK 和便携运行时。
