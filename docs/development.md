# 本地开发

项目提供网页找书助手，使用 DeepSeek 与现有书源检索。网页的单机部署使用 SQLite，历史下载与验收命令使用原 PostgreSQL 业务库。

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

已有专用应用数据库时，将连接串放入环境变量 `BOOKFINDER_DATABASE_URL`，运行 `bookfinder init-db`。当前按顺序执行 `001_initial.sql` 和 `002_publications.sql`，幂等创建下载、文件资产和网盘发布表。未来结构调整仍需明确迁移，不会任意升级旧字段。不要把真实连接串写入 Git。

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

## 网页找书助手

入口为 `bookfinder-console` 或 `python -m bookfinder_shop.agent.web`。安装 `pip install -e ".[dev,experiments]"` 后，设置 `API_KEY_DEEPSEEK` 与本地 `BOOKFINDER_SQLITE_PATH` 即可启动。检查点保存在 SQLite 业务库相邻的文件中。业务规则见[Agent 设计](design/agent-design.md)。

| 配置 | 作用 / 默认值 |
| --- | --- |
| `API_KEY_DEEPSEEK` | 当前环境的模型 Key；本地与服务器分别配置，不回退到其他环境 |
| `DEEPSEEK_MODEL` | 默认 `deepseek-flash` |
| `DEEPSEEK_BASE_URL` | 默认 DeepSeek 官方 HTTPS 接口 |
| `BOOKFINDER_SQLITE_PATH` | 网页业务库路径，开发时可用本地 `var/agent/web.sqlite3` |
| `BOOKFINDER_DATABASE_URL` | 未配置 SQLite 时可连接旧开发库，沿用原会话记录 |
| `BOOKFINDER_STORAGE_ROOT` | 默认 `var/bookfinder`，保存访客图片和访客会话签名密钥 |
| `BOOKFINDER_LOG_ROOT` | 默认 `var/logs/agent` |
| `BOOKFINDER_LOG_LEVEL` | 默认 `INFO` |
| `BOOKFINDER_INPUT_TOKENS` | 输入预算，默认 32000；按模型实际能力配置 |
| `BOOKFINDER_AGENT_CONCURRENCY` | 不同会话并发上限，默认 4 |
| `BOOKFINDER_MAX_MODEL_CALLS` / `BOOKFINDER_MAX_TOOL_CALLS` | 单轮上限默认 12 / 24，摘要模型调用也计数 |
| `BOOKFINDER_RUN_TIMEOUT` | 单轮总时限，默认 180 秒 |
| `FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `FEISHU_RECEIVE_ID` | 三项都存在时，错误日志写入后向该用户发飞书私信；都缺省则不发送。只配一部分会在启动日志记为配置不完整。密钥不进入 Git、日志或告警正文 |

成本保护目前是调用次数、累计 token 和执行时限，不是按美元计价的账户硬限额。业务上下文有独立大小上限；模型每轮最多加载最近 20 个事项视图，历史仍可回读。对话期间可继续发消息，不设置固定等待窗口。

### 本机 Windows 启动

直接使用 SQLite 时，在 PowerShell 设置 `$env:BOOKFINDER_SQLITE_PATH = Join-Path $PWD 'var/agent/web.sqlite3'` 后运行 `bookfinder-console`。验证两个书源时，将 `ZLIBRARY_LOGIN_FILE` 指向本机已有的加密配置，将 `LIBGEN_MCP_EXECUTABLE` 指向已安装的书源工具。网页从 MCP 结果中提取安娜书库的原生记录。只要书籍入口时不会用普通网页补位。通用任务仍可按需联网。书库详情页本身不能证明整本 PDF 已经下载或验证。

如需读取原本机历史，可用下方启动器连接独立 WSL `12/bookfinder` 开发集群，端口 55432，数据库 `bookfinder_agent_dev`，凭据由当前 Windows 用户的 DPAPI 保护。

```powershell
.\scripts\start_agent_local.ps1
```

访问 http://127.0.0.1:8765。启动器沿用 API_KEY_DEEPSEEK，载入本机已有书库配置及 MCP 路径。再次启动会恢复历史和待处理输入。

其他机器使用自己的 PostgreSQL 连接串，或显式准备同名 WSL 开发集群后运行 `scripts/setup_agent_local.py` 初始化开发角色并加密保存配置；该脚本不会安装 PostgreSQL 或创建 WSL 集群。已有加密配置不覆盖，文件丢失时不要在仍有其他使用者的环境中重置开发角色密码。

页面支持新建、改名、删除和恢复对话，也可在处理期间继续发送消息。输入支持选图、粘贴、拖拽、预览和移除，可单独发图。访客可上传封面帮助确定书名和版次。

Router 关闭推理，统一 Worker 开启推理。Router 用一次 `submit_task` 委托一个独立目标，可选多条原话与图片。Worker 自主选用书源检索、网页搜索和页面读取。普通工具动作只更新任务卡。回报进入相应会话的收件箱，是否引用原稿、整合回答、补查或静默由 Router 决定。会话与后台任务并发上限分别使用 `BOOKFINDER_AGENT_CONCURRENCY`。

网页工具复用当前环境的 `API_KEY_DEEPSEEK` 以及 `DEEPSEEK_BASE_URL` 指定的服务。兼容网关需要支持 `/v1/tools/search` 和 `/v1/tools/fetch`。接口的费用按成功请求计算，见[官方说明](https://api-docs.deepseek.com/zh-cn/guides/search/)。不向访问者请求额外的搜索密钥。

### 摘要预算与恢复验证

主客服的 `DurableSummary` 通过 `memory.py` 中的 `BudgetedSummary` 扩展 Deep Agents 0.7.28。预算按每次完整请求计算，摘要和近期历史共享剩余空间；大输入先外置，完整归档成功后才生成摘要。摘要输出上限独立配置到调用参数，空白、截断、过长或未缩小的结果不能成为检查点，成品摘要不做字符串截断。摘要与接口溢出共用一次恢复额度，失败记录分项估算与原因，不记录对话正文。固定内容已经超预算时明确停止；低窗口不能靠测试替身缺少模型 profile 绕过检查。具体规则见 [Agent 设计](design/agent-design.md)。

`tests/test_agent_memory.py` 覆盖摘要输入采样、截断/过长拒收、一次恢复、归档失败、长文本与工具结果外置、待处理整批消息保护、并发隔离、日志脱敏、历史用量不重复计数、DeepSeek 实际输出上限字段、普通文字回复适配及真实图的检查点恢复；`tests/test_agent_eval_memory.py` 校验评测前置条件、证据脱敏及判分。2026-11-29 异步等待修改后，在一次性 PostgreSQL 测试库运行 test_agent.py、test_agent_flow.py、test_agent_eval_memory.py，共 57 项，56 项通过、1 项真实客服验收跳过。

第一类记忆样例按摘要可见、归档回查及重建服务后回查拆分并运行真实 DeepSeek。最新整组 24 次中 21 次通过、3 次执行失败；用户已认可当前结果，残余失败保留为已知限制，不要求全部通过。完整输入输出、样例边界和复现命令见[记忆评测复核](research/agent-memory-evaluation.md)。本轮没有启动真实闲鱼收发，也未部署。

### 图片与会话

agent/media.py 管理当前会话的图片，数据存放于存储根目录的 media/，检查点只保存引用。DeepSeek 调用时按需附图。图片接口与聊天接口都核对访客和会话的归属。Caddy 配置允许图片上传及前端 blob: 预览，调整时按 [Azure 运行说明](../infra/azure/README.md) 同步。

会话改名后保留自定义名称。删除立即暂停处理并可以恢复。恢复后可在页面继续。独立网盘 CLI 的历史验证及配置见[发布设计](design/delivery.md)和[网盘调研](research/baidu-netdisk.md)。

### 日志与问题定位

日志为 `BOOKFINDER_LOG_ROOT/events.jsonl`，按 10 MB 轮转，最多保留 5 个旧文件。通过 `conversation_id`、`run_id`、工具调用编号、事项编号和任务编号关联，记录输入接收、吸收、模型调用与用量、工具结果与耗时、摘要/归档、回复提交、重试和异常。

不记录用户消息正文、模型提示词、推理、密钥、密码、Cookie 或下载签名地址。异常保存类型、HTTP 状态、SQLSTATE 及文件/函数/行号，不记录可能携带连接串的异常原文和局部变量。模型 Key 和数据库连接串也不放进可被工具序列化的 RunContext。文件目录应仅允许运营人员访问，日志中的书目与内部编号同样不适合公开。

页面展示聊天和简短状态。排查模型和书源检索问题时，使用服务端滚动日志。执行失败会有限重试，连续三次失败后停止自动调度；修复后可以发送新消息继续。

### 远程访问与测试

任何访客都可以使用网页找书。正式服务通过 Caddy 提供 HTTPS，应用继续监听回环地址。首次访问自动签发匿名访客 Cookie，重新打开页面续期 30 天。同一浏览器保留会话，清除 Cookie 或换浏览器会进入新的会话空间。签名密钥保存在服务文件目录，部署和回退时需要保留。实际入口及证书配置见[Azure 运行说明](../infra/azure/README.md)。

本机完整测试使用一次性独立数据库，名字固定以 `bookfinder_test_agent_` 开头：

```powershell
.\.venv\Scripts\python.exe scripts/test_agent_local.py
```

需要 WSL 开发集群正在运行，可在控制台运行期间执行。脚本只删除自己本次创建的测试库，不清理开发库。无本机 WSL 时仍可用现有 `scripts/test_postgres.py`，或向测试进程注入专用 `BOOKFINDER_TEST_DSN`。测试替身模型不消耗真实 Key，真实 DeepSeek 联调记录保存在被忽略的 `var/runs/agent-live`。

仅验证 Router 与 Worker 时运行 `python -m unittest discover -s tests -p test_web_lookup.py -v`。测试通过真实 HTTP 路由、Deep Agents 和 SQLite 验证规划派工、不同任务并行、补充和取消、图片传递、重启和结果去重。设置独立 PostgreSQL 测试库时还会运行对应的旧库回归。模型和书源用可控替身注入延迟及失败。前端 Markdown 和书源按钮用 `node --test tests/frontend-http.test.cjs` 验证。

`python -m unittest discover -s tests -p test_worker_research.py -v` 使用模拟 HTTP 验证推理字段跨工具轮次回传、来源等级与任务修订隔离。要用当前环境的真实 DeepSeek Key 通过本地网页接口检查两项并发、找书下册修订及行程引用，可手动运行 `python scripts/verify_web_worker.py`。脚本使用临时 SQLite、关闭飞书告警；真实调用会产生模型和网页工具费用，不作为 CI 的通过条件。

### 历史渠道资料

闲鱼连接器、交易代码和离线测试留作历史和回归依据。设计入口见[文档导航](README.md)。
