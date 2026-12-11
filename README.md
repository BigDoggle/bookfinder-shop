<p align="center"><img src="docs/assets/bookfinder-mark.png" width="60" height="60" alt="Bookfinder 大小眼标志"></p>

# Bookfinder Shop

一个可以看封面、核对版次的网页找书助手。输入书名、ISBN，或发一张封面图，就能在对话里获取匹配的书目和来源链接。

**[在线体验 ↗](https://books.bigdoggy.cn/)** · [本地运行](#本地运行) · [项目文档](docs/README.md)

## 一次找书对话

这次查找的两本教材分别是 Sheldon Axler 的《Linear Algebra Done Right》英文第四版和同济大学数学系的《高等数学》第七版上册。回复列出了两本书的版次和 ISBN，点击底部的书源按钮即可打开对应书目。

![真实找书对话，左侧是用户的教材要求和助手回复，右侧是对应任务的进展](docs/assets/book-search-chat.png)

## 可以怎样找书

- **从手头的线索开始。** 书名、作者、ISBN 或封面都可以作为起点。遇到同名书或多个版本，助手会结合你给的线索核对；需要你做选择时，会在对话里追问。
- **在原对话里补充要求。** 先说“帮我找同济版《高等数学》”，再补一句“第七版，只要上册”。这条补充会回到原来的任务，右侧卡片也会更新。
- **一次找几本。** 不同书目可以并行检索。你可以展开任一卡片查看执行进展，也可以从卡片跳回对应消息。找到后，点击回复中的书籍入口，前往来源页面查看资源。

网页免登录，按浏览器保留会话。除了找书，也可以在同一对话里请助手检索公开网页或整理资料。

## Router 和 Worker 如何配合

用户始终在同一个聊天框与 Router 对话。Router 根据上下文判断，一条新消息是在补充已有要求，还是在提出另一件事。

```mermaid
flowchart LR
    U["用户"] <-->|消息与答复| R["Router"]
    R -->|委托或补充要求| A["Worker · 任务 A"]
    R -->|新的独立任务| B["Worker · 任务 B"]
    A -->|结果或待确认的问题| R
    B -->|结果或待确认的问题| R
```

例如，正在找《高等数学》时，用户说“只要上册”，Router 会把补充交给原 Worker；如果接着说“再帮我找一本《化工原理》”，Router 可以创建另一个任务。每个 Worker 拥有自己的上下文，按需调用书源检索和网页工具。任务进展显示在卡片上，最终由 Router 结合用户最新要求回复。

两层 Agent 都使用 Deep Agents 和 DeepSeek。SQLite 在本机保存对话、任务进度和执行检查点。[Agent 设计](docs/design/agent-design.md) · [书源检索与版次核对](docs/design/book-finding.md)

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
