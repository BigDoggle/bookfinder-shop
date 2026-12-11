<h1 align="center"><img src="docs/assets/bookfinder-banner.png" alt="Bookfinder · 找书助手" width="100%"></h1>

<p align="center">发来书名、ISBN 或一张封面，在对话里核对版本，找到对应的书源链接。</p>

<p align="center">
  <a href="https://docs.python.org/zh-cn/3.12/"><img alt="Python 3.12" src="docs/assets/badge-python.svg"></a>
  <a href="docs/design/agent-design.md"><img alt="Agent 框架为 Deep Agents" src="docs/assets/badge-agent.svg"></a>
  <a href="https://sqlite.org/"><img alt="数据库为 SQLite" src="docs/assets/badge-sqlite.svg"></a>
</p>

<p align="center">
  <strong><a href="https://books.bigdoggy.cn/">在线体验 ↗</a></strong> ·
  <a href="#本地运行">本地运行</a> ·
  <a href="docs/README.md">项目文档</a>
</p>

![真实找书对话：左侧是两本教材的版次、ISBN 和书源入口，右侧是各自的任务卡](docs/assets/book-search-chat.png)

<p align="center"><em>一次查找《Linear Algebra Done Right》英文第四版和同济《高等数学》第七版上册。</em></p>

## 可以怎样找书

- **只有封面也可以开始。** 拍下手里的教材发到对话里。遇到同名书或多个版次，助手会结合图片核对，必要时再问你是哪一本。
- **可以边找边补充。** 想起老师要求的版次或分册，直接在原对话里补一句就行。
- **几本书可以一起找。** 右侧每张任务卡对应一本书。点开卡片可以看进展，找到后从回复中的链接打开书源页面。

网页免登录。所有访客共用一份对话历史。除了找书，也可以在同一对话里请助手检索公开网页或整理资料。

## 系统架构

![网页工作台与 Router 交换消息。Router 向可并行运行的 Worker 派发自然语言委托，接收任务回报。Worker 按需调用检索和阅读工具，两层 Agent 共用模型服务和 SQLite 存储。](docs/assets/router-workers.png)

网页服务在同一进程内运行 Router 和 Worker。两者都由 Deep Agents 构建，使用 DeepSeek。**同一段对话由 Router 按顺序处理，其中的独立任务可以交给多个 Worker 并行执行。**

| 模块 | 职责 |
| --- | --- |
| 网页工作台 | 接收文字和图片，在聊天区展示 Router 的答复，在任务卡中展示工具执行进度。 |
| Router | 持有会话上下文，处理简单问答。需要派工时，用自然语言说明目标，选取相关消息和附件。收到补充要求时可以更新原任务。 |
| Worker | 每个任务有独立的上下文，开启模型推理，按需检索书源、搜索和读取网页。结果、待确认的问题及遇到的限制都以自然语言报回 Router。 |
| SQLite | 业务库存储任务队列、修订版本和会话收件箱。独立的检查点库保存 Agent 的执行位置和上下文，供后续恢复。 |

**后台任务怎样回到对话里？** Worker 完成一次任务回报时，服务在同一数据库事务中保存结果，并将事件写入对应会话的收件箱。Router 读取事件，结合用户的最新消息决定答复、追问或继续派工。用户在执行期间修改要求后，旧版本的回报会被过滤。服务重启后，从尚未处理的事件继续。[Agent 设计](docs/design/agent-design.md) · [书源检索与核对](docs/design/book-finding.md)

## 本地运行

以下命令适用于 Windows PowerShell。请先安装 **Python 3.12**，并在当前终端环境中配置模型密钥 `API_KEY_DEEPSEEK`。

```powershell
git clone https://github.com/BigDoggle/bookfinder-shop.git
cd bookfinder-shop
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\scripts\start_agent_local.ps1
```

启动后打开 [localhost:8765](http://localhost:8765/)。默认使用本地 SQLite。要复现截图中的书源检索，请按开发说明配置相应书源。[书源配置与测试命令](docs/development.md#书源)

## 开发与部署

- [产品范围](docs/product/prd.md) · 输入方式、任务流程和书籍入口
- [开发说明](docs/development.md) · 本地配置、书源接入和测试
- [部署说明](docs/deployment.md) · GitHub Actions 自动发布至 Azure、健康检查与回退
