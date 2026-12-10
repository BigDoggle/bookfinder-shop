# Bookfinder Shop

网页找书助手。访客直接输入书名、ISBN 或上传封面。Agent 根据书名、版次与分册检索，并在对话里给出匹配的来源链接。

网页使用 DeepSeek 和现有书源搜索，支持用 SQLite 在单机保存访客对话与执行进度。访客免登录，按浏览器保留独立对话。使用与验证方式见[开发说明](docs/development.md#网页找书助手)。

## 从这里开始

- [找书模块设计](docs/design/book-finding.md)：本阶段实现依据。
- [Agent 模块设计](docs/design/agent-design.md)：Harness、Memory、工具、运行中追加输入与回复规则；实现范围见开发说明。
- [产品需求](docs/product/prd.md)：整体业务边界。
- [文档导航](docs/README.md)：研究依据和后续设计入口。
- [实验说明](experiments/README.md)：现有脚本的用途与复现方式。
- [开发说明](docs/development.md)：正式模块的安装、运行和测试。
- [部署说明](docs/deployment.md)：GitHub Actions 检查、正式发布、回退和恢复。

## 目录约定

```text
docs/                  产品、模块设计、研究结论与验证证据
src/bookfinder_shop/   正式业务代码；不直接复制实验脚本作为服务
tests/                 正式模块测试
scripts/               构建、发布、配置和专项验证入口
infra/azure/           服务器部署控制器和 systemd 模板
requirements/          构建与运行依赖锁
.github/workflows/     自动检查和 Azure 发布工作流
experiments/           书源检索、异步任务和告警实验
var/                   本机文件、第三方参考源码、工具、临时数据和日志（不入库）
.local/                本机加密凭据（不入库）
```

## 本地运行

使用 Python 3.12 创建虚拟环境，安装项目后启动网页。

```powershell
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"
./scripts/start_agent_local.ps1
```

模型密钥、可选书源和测试命令见[开发说明](docs/development.md)。
