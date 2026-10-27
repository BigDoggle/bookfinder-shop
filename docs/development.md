# 本地开发

当前已接通搜索、任务准备、后台下载、断点恢复、文件发布、内容验收、状态查询和文件复用。下载和自动检查完成后进入 `NEEDS_REVIEW`；经内容验收后才进入 `SUCCEEDED`。当前正式下载来源为 Z-Library，文件检查支持 PDF；libgen-mcp 只接入搜索，Anna 浏览器下载尚未迁入正式模块。Agent 测试聊天入口、PG 会话记忆和后台通知已实现，使用方式见下文；网盘发布和模拟购物交付已接通，真实店铺及支付适配后续接入。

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

## Agent 聊天调试台

入口为 `bookfinder-console` 或 `python -m bookfinder_shop.agent.web`。安装 `pip install -e ".[dev,experiments]"` 后，设置 `BOOKFINDER_DATABASE_URL` 和 `API_KEY_DEEPSEEK` 再启动。会话表位于 `agent`，官方检查点位于 `agent_checkpoints`；请使用本地开发库，不将开发控制台连接到正式库做清理测试。业务规则见[Agent 设计](design/agent-design.md)。

| 配置 | 作用 / 默认值 |
| --- | --- |
| `API_KEY_DEEPSEEK` | 当前环境的模型 Key；本地与服务器分别配置，不回退到其他环境 |
| `DEEPSEEK_MODEL` | 默认 `deepseek-flash` |
| `DEEPSEEK_BASE_URL` | 默认 DeepSeek 官方 HTTPS 接口 |
| `BOOKFINDER_DATABASE_URL` | 当前环境的专用数据库连接串 |
| `BOOKFINDER_STORAGE_ROOT` | 默认 `var/bookfinder`；与负责下载的 worker 保持一致 |
| `BOOKFINDER_LOG_ROOT` | 默认 `var/logs/agent` |
| `BOOKFINDER_LOG_LEVEL` | 默认 `INFO` |
| `BOOKFINDER_CONSOLE_TOKEN` | 远程调试台的访问令牌；默认仅允许本机访问 |
| `BOOKFINDER_SIMULATED_PAYMENT` | 默认 `0`；`1` 允许店主在调试栏模拟付款，本机启动器默认开启，不代表真实收款 |
| `BOOKFINDER_RUN_WORKER` | `1` 启用同进程后台下载；默认关闭，可复用独立 worker |
| `BOOKFINDER_INPUT_TOKENS` | 输入预算，默认 32000；按模型实际能力配置 |
| `BOOKFINDER_AGENT_CONCURRENCY` | 不同会话并发上限，默认 4 |
| `BOOKFINDER_MAX_MODEL_CALLS` / `BOOKFINDER_MAX_TOOL_CALLS` | 单轮上限默认 12 / 24，摘要模型调用也计数 |
| `BOOKFINDER_RUN_TIMEOUT` | 单轮总时限，默认 180 秒 |

成本保护目前是调用次数、累计 token 和执行时限，不是按美元计价的账户硬限额。业务上下文有独立大小上限；模型每轮最多加载最近 20 个事项视图，历史仍可回读。对话期间可继续发消息，不设置固定等待窗口。

### 本机 Windows 启动

当前机器已建立独立 WSL `12/bookfinder` 开发集群，端口 55432，数据库 `bookfinder_agent_dev`，未使用云端数据库。凭据由 DPAPI 保存在 `.local/agent-database.dpapi`，仅当前 Windows 用户能解密；不要复制成服务器配置。此环境使用 PostgreSQL 12，正式及 CI 仍使用 PostgreSQL 16。

```powershell
.\scripts\start_agent_local.ps1
```

访问 `http://127.0.0.1:8765`。启动器沿用现有 `API_KEY_DEEPSEEK`，载入本机已有书库配置及 MCP 路径，开启开发库的后台下载 worker，并保持 WSL 驻留。关闭控制台时停止接新工作，下载 worker 完成本次尝试后退出。再次启动会恢复历史和待处理输入；不把这套 WSL 配置当成通用云端部署脚本。

其他机器使用自己的 PostgreSQL 连接串，或显式准备同名 WSL 开发集群后运行 `scripts/setup_agent_local.py` 初始化开发角色并加密保存配置；该脚本不会安装 PostgreSQL 或创建 WSL 集群。已有加密配置不覆盖，文件丢失时不要在仍有其他使用者的环境中重置开发角色密码。

页面支持新建/恢复会话、运行中连续发送、暂停/恢复自动处理、事项查看及手动刷新状态。聊天仅呈现普通文字和真实图片，由客服判断用户原话是否确认，程序只核对该消息属于本会话且候选在最近一次展示中，不追加全部候选或确认按钮。支持选图、粘贴、拖拽、预览移除、纯图片及图文发送。宽屏展示会话列表和独立调试栏；窄屏通过“调试信息”展开。调试栏仍包含内部工具结果，供店主使用。

正文验收仍可使用现有 `bookfinder inspect-job` / `review` 管理入口。找书子 Agent 没有验收工具；文件下载完成后它抽样看页，运行层核对实际打开的页码，再把通过结论记为 `page_sample` 验收。未完成抽查的 `NEEDS_REVIEW` 不会变成可交付。网盘分享已有店主管理入口与后台准备，支持模拟付款后的聊天交付；真实支付核验及平台消息回执尚未实现。

### 图片与 PDF 页面核对

`agent/media.py` 管理受控图片，`agent/render_page.py` 在独立子进程渲染真实 PDF 页面，`agent/replies.py` 定义内部回复协议；图片数据保存在当前存储根目录的 media/，agent.media 表只记录引用及来源，inbox.media_ids 和 outbox.images 记录输入/输出附件。启动幂等增表加列，兼容已有文字消息；回退不删除这些数据。

当前 deepseek-flash 接收图片。Harness 在调用模型时按引用临时附加图像，检查点和历史只存引用；用 view_images 回看旧图。找书子 Agent 也会在自己的模型请求里看到刚打开的页图，但不读取主会话收件箱。inspect_book_pages 只能读取当前事项候选实际关联的 PDF，允许完整但待验收的文件，看页本身不会批准验收。它返回总页数；每次最多 3 页，页码可以落在全书任何位置，同一文件最多 12 个不同页。渲染缓存、进程超时、资源与并发限制见设计。

update_book_request 让“上册”等补充进入业务要求并重核已有候选；同济大学版使用 institution 线索，作者人名不做模糊替代。最终通过 CustomerReply 选择本次真正展示的候选及图片，发送层校验后只向页面输出普通文字和图片，结构化协议不会暴露给用户。

`tests/test_agent_media.py` 验证图片接口认证/归属、纯图片、检查点无 Base64、历史图回读、实际 PDF 渲染与缓存、选第三页、版本变更、自然确认、上传并发及限额。显式设置 BOOKFINDER_LIVE_VISION=1 后可在一次性测试库运行真实 DeepSeek 视觉验收；仅使用自制三页 PDF，不访问书库或改变正文验收。实际已经通过该视觉样本，脱敏证据见 [图文验收记录](research/evidence/agent-media-validation.json)，原始样本结果位于 var/runs/agent-media/。2026-10-26 已通过 Actions 发布到正式环境，并完成图片上传、认证读取、真实模型识字及浏览器历史展示验收，见[正式图文验收记录](research/evidence/agent-media-production.json)。正式运行版本以服务器部署状态及对应 Actions 结果为准。

图片发送还依赖 HTTPS 入口的上传限制及页面 CSP：专用图片 POST 入口允许 10MiB，其他请求仍限制 64KB；图片预览需允许 blob: 图片来源。上传与普通 API 共用响应处理，空正文、HTML 错误页、401、413 和断网均转为可读提示并保留待发送内容。2026-10-26 已完成本地与正式大图修复验收，记录见[图片上传修复](research/evidence/image-upload-fix.json)。运行 `node --test tests/frontend-http.test.cjs` 验证代理错误处理；Caddy 配置须按 [Azure 运行说明](../infra/azure/README.md) 单独同步，不能只发布应用。

### 会话管理与购物模拟

会话列表“⋯”可重命名或删除；“历史 → 已删除”可恢复。恢复后保持暂停，需点击“恢复自动处理”。删除不清理共享 PDF、网盘文件或其他会话任务；已删除会话不能继续收消息、上传图片或提交旧回复。

后台结果检查使用两个独立事实：已验收资源的 file_id 用于交付，待验收 PDF 的 review_file_ready 用于唤醒封面确认。后者核对任务关联、资产状态和实际文件大小/哈希，不仅凭100%进度判断；不授予交付权限。

主客服在要求明确时调用 `delegate_finding`，只保存事项并排队找书子 Agent，调用立即返回。子 Agent 使用事项自己的 thread，不读取主会话聊天。是不是这本书、要不要追问、页图是不是封面或正文，由子 Agent 判断。程序只核对不能伪造的事实：结论指向的事项、需求版本和候选必须已经落库；核对时读工具写完后的事项，不用领取任务时的空候选。它安排下载后返回 `waiting_file`，此时不唤醒主客服。文件还不能看页时，即使结论写成 `ready_to_confirm`，也改回 `waiting_file`。下载要几分钟，何时续跑由运行层调度，不占用模型空等。文件进入可核对状态后，运行层用同一 thread 续跑。子 Agent 按约 10 页抽样，空白页或广告页再看相邻页；抽查页数不足时结论改为 `blocked`，不记验收。抽查通过后运行层写入内容验收，再把 `ready_to_confirm` 交给主客服。用户确认的是版本，不再另做一轮内容检查。`need_input`、`not_found` 或 `blocked` 也会写入收件箱。工具错误把压缩后的真实原因交回模型；结论格式无效时同一子任务改正一次，仍无效才记为未能完成。没有委托记录的旧事项仍直接把下载结果通知主客服。

购物流程为：发封面确认 → 记录当前版本确认 → 内容验收与分册齐全 → 自动准备网盘分享 → 主动提示付款。模拟付款开启时，聊天输入框上方出现“模拟付款”按钮，调试栏保留同一操作；点击后发送层核验并发送链接。用户确认后的同一条回复先看付款：已付款由发送层发链接，未付款只提醒先拍下再发链接，不另说稍后。内容验收仍用现有 inspect-job/review 管理流程，不能仅凭封面或客户说“是这本”批准正文验收。待验收文件不显示可付款结算。

模拟付款需要 BOOKFINDER_SIMULATED_PAYMENT=1；本地启动器会默认设置，正式环境默认关闭。客户说“付了”不能改变状态，不能作为平台支付结果。结算绑定当前需求版本和文件选择，重复付款按钮不会重复交付；修改版本、取消、删除或文件被拒绝验收时不发送旧链接。分享准备最多自动尝试3次，非可重试或结果不确定的错误停止；先核查官方工具和发布记录，不盲目重建。

新增代码为 agent/shopping.py（结算协调）与 agent/reply_policy.py（对外表达检查）。agent.checkouts 只存结算关联与时间/重试状态，真实链接继续由文件发布层持有；付款后附加的客户消息保存在受控 outbox，日志不记录链接和提取码。检查点和模型历史不保存发送层附加的链接，当前交付事实通过结算视图提供。

新增接口均沿用工作台认证：PATCH/DELETE /api/conversations/{cid}，POST /api/conversations/{cid}/restore，GET /api/conversations?deleted=true，POST /api/conversations/{cid}/checkouts/{checkout_id}/simulate-payment。支付接口只供店主，不注册成模型工具。前端管理/模拟付款按钮位于工作台控制区，客户消息仍只有文字与图片。

测试见 tests/test_agent_flow.py，覆盖软删除、改名、并发模拟付款、版本失效、未验收拒绝、后台事件去重、崩溃恢复、链接只在模拟付款后发送和回复违规改写。BOOKFINDER_LIVE_CUSTOMER_FLOW=1 可对自制样本进行真实模型对话验证；网盘上游使用受控替身，不构成新增实网分享或支付验收。本地验收见[会话管理与购物验证记录](research/evidence/agent-shopping-validation.json)。本次改动尚未提交或部署，正式运行版本不变。

### 百度网盘分享

先通过官方 `baidu-drive` Skill 安装 CLI，并在运行服务的同一个系统用户下用官方 `scripts/login.sh` 人工授权。程序不读取它的配置文件，不自动执行登录、更新、购买或删除。当前实测版本为 Windows / Linux bdpan 3.8.8；Linux 服务账号的安装、独立授权和沙箱运行权限已通过正式环境验收。

当前选用官方 Skill 配套的 `bdpan` CLI，保存位置为“我的应用数据/bdpan/找书商铺/”。本机启动器发现官方可执行文件、且未显式设置网盘开关时自动启用；登录状态由 CLI 检查，不读取授权配置。修改启动配置后需要重启工作台。

```powershell
$env:BOOKFINDER_BDPAN_ENABLED = '1'
$env:BOOKFINDER_BDPAN_BACKEND = 'bdpan'
$env:BOOKFINDER_BDPAN_DIRECTORY = '找书商铺'
# 不在 PATH 时填写已安装的官方 CLI 完整路径。
$env:BOOKFINDER_BDPAN_EXECUTABLE = 'bdpan'
$env:BOOKFINDER_BDPAN_TIMEOUT = '300'
.\scripts\start_agent_local.ps1
```

官方认证文档说明 Token 临近到期由 CLI 自动刷新；我们的已安装版本尚未完成跨自然到期验收。程序不自行读写 Token；刷新失败或用户撤销授权时需重新运行官方登录脚本。目前没有新增定时刷新任务。

社区根目录适配仅保留作显式实验配置，默认不使用。切换目录不会移动或删除已有远端文件。

正式服务器已启用官方目录路线：以 `bookfinder` 用户安装并单独授权 bdpan 3.8.8，在受控 `worker.env` 配置 `HOME=/var/lib/bookfinder`，可执行文件位于该用户的 `.local/bin/bdpan`。已在与主服务相同的文件系统沙箱中完成自制 PDF 上传、分享、复用及下载回验；不使用 root 的授权配置或复制 Windows Token。

在工作台“找书事项”中刷新准备状态，成功文件会显示分享按钮；也可打开“网盘分享测试”填写已验收的 `file_id`。结果只在店主弹窗显示，不自动写入客服回复。未启用时按钮禁用，接口返回 503。

命令行使用同一实现，需要 `BOOKFINDER_DATABASE_URL` 和与文件资产一致的存储目录：

```powershell
bookfinder share <file_id> --storage-root var/bookfinder --period 7
# 已在网盘人工核对结果，确认需要重新创建时才执行；不取消远端分享。
bookfinder share-reset <file_id> --storage-root var/bookfinder --checked-remote
```

CLI 成功输出包含分享链接和提取码，不要重定向到公共日志。数据库保存当前分享，剩余有效期超过 5 分钟且期限相同时复用；内容按哈希核验，新上传按书名、版次和分册命名，已发布文件继续定位登记位置。同名不同内容不会覆盖。两条路线及目录变更会分别核验当前文件，不把旧的应用目录链接当成根目录分享。详细字段和异常恢复见[发布设计](design/delivery.md)。

`tests/test_delivery.py` 默认使用 CLI 替身和临时 PostgreSQL 测试并发、恢复和脱敏，不访问网盘。显式设置 `BOOKFINDER_LIVE_BDPAN=1` 并启用已授权 CLI 后，可通过 `scripts/test_agent_local.py` 运行真实自制 PDF 验证；该项会新增测试文件和 7 天分享，不自动删除。应用目录和根目录的脱敏结果分别保存在 `var/runs/baidu-netdisk/service-validation.json`、`service-validation-root.json`，不混淆工具身份。两条路线均已通过分享复用及回下载哈希验证，接收方领取尚未验收。

### 日志与问题定位

日志为 `BOOKFINDER_LOG_ROOT/events.jsonl`，按 10 MB 轮转，最多保留 5 个旧文件。通过 `conversation_id`、`run_id`、工具调用编号、事项编号和任务编号关联，记录输入接收、吸收、模型调用与用量、工具结果与耗时、摘要/归档、回复提交、重试和异常。

不记录用户消息正文、模型提示词、推理、密钥、密码、Cookie 或下载签名地址。异常保存类型、HTTP 状态、SQLSTATE 及文件/函数/行号，不记录可能携带连接串的异常原文和局部变量。模型 Key 和数据库连接串也不放进可被工具序列化的 RunContext。文件目录应仅允许运营人员访问，日志中的书目与内部编号同样不适合公开。

页面调试事件是当前服务进程的有界缓冲；重启前的完整记录查看滚动日志。聊天和事项由 PG 保存，刷新不会丢失。执行失败会有限重试，连续三次失败后停止自动调度；修复原因后可通过暂停/恢复重置，或发送新消息继续。

### 远程访问与测试

远程运行需设置 `BOOKFINDER_CONSOLE_TOKEN`。当前正式服务通过 Caddy 提供 HTTPS 入口，应用保持回环监听；实际入口及证书配置见[Azure 运行说明](../infra/azure/README.md)。其他环境需要直接监听指定地址时，再使用 `--host` 并配置 HTTPS 反向代理。页面“访问设置”填写的是工作台口令，不是 DeepSeek Key。登录成功后默认保持 30 天，再次打开页面并通过状态校验时续期 30 天；后台轮询不续期。固定口令不保存至 localStorage 或 sessionStorage，旧版已有会话口令会自动换取签名 Cookie 后清除。Cookie 为 HttpOnly、SameSite=Strict，HTTPS 下带 Secure，过期由服务端核验。更换服务器口令会使已签发登录失效，“退出登录”清除当前浏览器登录。此控制台是单运营者入口，不是买家多租户登录系统。

本机完整测试使用一次性独立数据库，名字固定以 `bookfinder_test_agent_` 开头：

```powershell
.\.venv\Scripts\python.exe scripts/test_agent_local.py
```

需要 WSL 开发集群正在运行，可在控制台运行期间执行。脚本只删除自己本次创建的测试库，不清理开发库。无本机 WSL 时仍可用现有 `scripts/test_postgres.py`，或向测试进程注入专用 `BOOKFINDER_TEST_DSN`。测试替身模型不消耗真实 Key，真实 DeepSeek 联调记录保存在被忽略的 `var/runs/agent-live`。
