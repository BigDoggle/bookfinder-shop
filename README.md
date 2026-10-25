# Bookfinder Shop

找书代办服务的项目工作区。目标是让客服 Agent 理解需求，调用独立的找书模块，确认版本并准备可阅读的文件，再由订单与交付模块完成后续业务。

找书模块已接通候选搜索、任务合并、后台下载、断点恢复、文件发布、内容验收和文件复用，并用《化工原理》第四版上下册完成真实验证。当前正式下载支持 Z-Library PDF，libgen-mcp 提供补充搜索；已新增 DeepSeek 客服 Agent 与聊天调试台；店铺、支付和网盘尚未接入。使用与验证方式见[开发说明](docs/development.md)。

## 从这里开始

- [找书模块设计](docs/design/book-finding.md)：本阶段实现依据。
- [Agent 模块设计](docs/design/agent-design.md)：Harness、Memory、工具、运行中追加输入与客服规则；实现范围见开发说明。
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
.github/workflows/     自动检查和手动发布工作流
experiments/           保留的书源、下载和文件核验实验
var/                   本机文件、第三方参考源码、工具、临时数据和日志（不入库）
.local/                本机加密凭据（不入库）
```

历史样本保存在 `var/artifacts/pdf`、`var/artifacts/epub`，文件清单见[样本验证结论](docs/research/source-validation.md)。正式模块的文件根目录由 `--storage-root` 配置，云端使用 `/var/lib/bookfinder/files`。

## 本地环境

使用 Python 3.12 或更高版本，在项目根目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[experiments]"
.\.venv\Scripts\python.exe -m unittest discover -s experiments/scripts -p "test_*.py"
```

MCP 实验额外需要 Node.js 24，在 `experiments` 中安装其锁定的 npm 依赖，详见实验说明。配置和凭据不写入源码；现有 DPAPI 配置仅供当前 Windows 用户的本地实验使用。
