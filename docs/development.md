# 本地开发

当前已接通搜索、任务准备、后台下载、断点恢复、文件发布、内容验收、状态查询和文件复用。下载和自动检查完成后进入 `NEEDS_REVIEW`；经内容验收后才进入 `SUCCEEDED`。当前正式下载来源为 Z-Library，文件检查支持 PDF；libgen-mcp 只接入搜索，Anna 浏览器下载尚未迁入正式模块。店铺、Agent 会话和网盘交付另行接入。

## 安装与验证

Python 3.12 及以上，在项目根目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,experiments]"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m unittest discover -s experiments/scripts -p "test_*.py"
.\.venv\Scripts\ruff.exe check src tests scripts
```

普通测试没有账号和网络依赖。数据库集成测试默认跳过，使用已安装的 PostgreSQL 16 或以上程序执行：

```powershell
.\.venv\Scripts\python.exe scripts/test_postgres.py --pg-bin "你的PostgreSQL安装目录/bin"
```

脚本在 `var/tmp/postgres-tests` 初始化独立实例，随机本机端口、随机密码，只监听 `127.0.0.1`。不会连接或修改现有 PostgreSQL 服务。结束后关闭并移除本次实例；启动失败时保留诊断目录。测试用真实本地 HTTP 连接复现断网和 Range 行为；PostgreSQL 集成测试覆盖并发准备、独立进程执行、同账号串行、内容去重、过期执行凭证、发布宕机恢复、验收冲突、文件复用和导出保护。

已有专用应用数据库时，将连接串放入环境变量 `BOOKFINDER_DATABASE_URL`，运行 `bookfinder init-db`。当前只有初始建表文件，可重复执行；它不会自动升级旧表结构。不要把真实连接串写入 Git。

## 搜索

命令不会取下载地址或发起文件下载。配置一个或两个来源即可：

```powershell
.\.venv\Scripts\bookfinder.exe search "化工原理" --edition "第四版" --format pdf `
  --zlibrary-login-file .local/zlibrary-login.dpapi `
  --mcp-executable var/tools/libgen-mcp/libgen-mcp.exe
```

本机 DPAPI 文件只适用于保存它的 Windows 用户。其他环境通过 `ZLIBRARY_ORIGIN`、`ZLIBRARY_EMAIL`、`ZLIBRARY_PASSWORD` 配置；密码不作为命令行参数。MCP 路径也可用 `LIBGEN_MCP_EXECUTABLE` 配置。第三方程序从官方项目取得，属于本机依赖，不提交其二进制或源码。

输出包含候选、当前条件的匹配结果，以及每个来源的 `OK`、`EMPTY` 或 `FAILED`。同一来源的同一文件去重，不同来源保留为备用渠道。候选信息只来自书目，不能据此宣称整书已检查通过。

同时提供 ISBN 和书名时，先查 ISBN；结果为空且预算还有余量时，再按书名查询。查询回退和网络重试共用总次数及总时间预算，不叠加无限重试。直接调用 `BookTools.search_books` 还会先查询已验收文件；CLI 的独立搜索不要求数据库，只查询已配置的外部来源。

Z-Library 每次检索建立隔离的账号会话，禁止跟随登录跳转。libgen-mcp 使用本机 stdio 进程，只读取结构化结果中的文件列表；其中的提示文字不会作为指令执行，论文或只有元数据的开放获取条目暂不混入整书候选。Anna 网页免费慢速适配器尚未接入正式模块。

## 代码入口

| 文件 | 作用 |
| --- | --- |
| `books/models.py`、`matching.py` | 工具数据结构、明确字段核对与未知信息处理 |
| `books/search.py`、`adapters/` | 来源并行搜索、有限重试与安全错误分类 |
| `books/tools.py` | `search_books`、`prepare_book`、`get_download`，Agent 可以直接调用 |
| `books/repository.py`、`migrations/` | 两张业务表、创建合并、领取与执行凭证校验 |
| `books/worker.py` | 后台领取任务、续租、账号排队、有限重试和发布恢复 |
| `books/transfer.py` | 文件流、持久检查点、强 ETag / If-Range 和范围核对 |
| `books/inspection.py`、`review.py` | PDF 文件检查和独立的内容验收写入 |
| `books/storage.py` | 根据 SHA-256 定位文件，协调读写锁，安全导出 |

## 准备、执行与验收

这些命令共用 `BOOKFINDER_DATABASE_URL` 指向的专用数据库和同一个 `--storage-root`。同一节点可以启动多个 worker 进程，磁盘根目录必须一致。API 仍为 `BookTools`，对外发布为 MCP Server 属于后续包装。

```powershell
bookfinder init-db
bookfinder prepare request.json --storage-root var/bookfinder
bookfinder worker --zlibrary-login-file .local/zlibrary-login.dpapi --storage-root var/bookfinder
bookfinder status <job_id> expected-book.json --storage-root var/bookfinder
bookfinder inspect-job <job_id>
bookfinder review <file_id> review.json --storage-root var/bookfinder
bookfinder export <file_id> 阅读文件.pdf --storage-root var/bookfinder
```

`worker --once` 只领取并执行一个当前可运行任务；默认持续运行，按 Ctrl+C 停止。任务当前状态、已开始的网络尝试次数、最近安全错误保存在数据库。字节进度由 `get_download` 只读磁盘检查点取得，不逐块更新数据库。

`request.json` 包含搜索返回的 `candidate` 与本次明确的 `expected_book`，显式重试时另带 `retry_of_job_id`。`expected-book.json` 仅为本次核对条件，不保存进共享作业。用户确认由 Agent 应用负责，命令不会代替确认。

`inspect-job` 可取得待验收的文件编号和 `asset.updated_at`，不会输出执行凭证。`review.json` 需要以下内容：

```json
{
  "expected_updated_at": "从 inspect-job 取得的 asset.updated_at",
  "verified_metadata": {"title": "实际核对的书名", "edition": "第四版", "format": "pdf"},
  "accepted": true,
  "summary": "核对的页面、版本与正文结论",
  "evidence": ["实际抽查页或其他验收依据的位置"]
}
```

自动检查只证明收到一个大小和指纹可核对、能够解析的 PDF。扫描书的版本和内容可以通过渲染页核对，不能直接复制书库声明为“已验收”。人工或后续 Agent 内容检查提交结论时，必须核对记录版本；旧结论不能覆盖已完成的验收。导出只允许已验收文件，已有不同目标文件不覆盖。

## 恢复和调用边界

常驻 worker 通过 `WorkerRuntime` 处理停止信号和发布心跳；收到停止信号后不再领取新任务，优先完成当前任务。发布、回退与停机上限见 [单机版本发布](deployment.md)。

worker 先领取数据库任务，再取得任务文件锁；心跳续租贯穿排队、下载和检查。租约失效停止执行，数据库发布事务再次核对执行权。账号锁覆盖额度检查、取址和整次文件传输，相同 Z-Library 账号即使配置不同入口也使用同一把锁。

每次网络尝试重新取址，临时地址和账号 Cookie 只在内存中使用。只在强 ETag、总长度和有效 206 范围全部一致时追加；200 从头写，416 或版本变化放弃旧范围，缺少强校验标识时重新取得。网络重试共用任务预算，已有完整文件的本地恢复不增加网络次数。

保存顺序为数据落盘、原子更新清单、检查文件、保存发布检查点、原子移动文件并登记数据库。同一哈希的文件用同一资产锁，只保留一个正式资产。文件已移动但数据库事务未提交时，下一次执行会校验正式文件并补登记，不重新下载。待验收文件不会作为缓存交付；验收通过后，其他符合要求的调用直接返回同一个 `file_id`。

当前覆盖同节点、多进程和程序异常退出；未宣称支持多机器共享盘、对象存储或数据库自身丢失后的自动恢复。空间清理尚未实现，不会自动删除已验收文件或下载片段。

## 真实教材验证

`scripts/validate_chemical.py` 使用已有加密配置验证《化工原理》第四版上下册；通过 `scripts/test_postgres.py --run-script` 在临时数据库执行，文件和报告保留在 `var/runs/chemical-validation`。此操作会实际请求书库文件并占用下载额度，不属于默认测试。脚本先生成抽查页并等待本机 `review.json`，提交基于页面的实际结论后，再验证并发复用与安全导出。

本次上册的实际传输经历进程中断，保留 48,758,784 字节，重新取址后收到匹配的 206 并继续完成。为重启临时测试实例而恢复了其脱敏作业快照；生产数据库丢失恢复不在此次验证范围。上下册已完成阅读抽查和验收，每册的 16 个后续准备调用返回相同文件编号，最终只有两个下载任务、两个正式文件资产。原始报告见运行目录，脱敏摘要见[worker 验证证据](research/evidence/worker-live-validation.json)。
