# Bookfinder Shop

找书代办服务的项目工作区。目标是让客服 Agent 理解需求，调用独立的找书模块，确认版本并准备可阅读的文件，再由订单与交付模块完成后续业务。

当前处于**研究完成、正式实现起步**阶段。已有书源实验和下载样本；`src` 目前仅为项目骨架，尚未接通店铺、支付或网盘。

## 从这里开始

- [找书模块设计](docs/design/book-finding.md)：本阶段实现依据。
- [产品需求](docs/product/prd.md)：整体业务边界。
- [文档导航](docs/README.md)：研究依据和后续设计入口。
- [实验说明](experiments/README.md)：现有脚本的用途与复现方式。

## 目录约定

```text
docs/                  产品、模块设计、研究结论与验证证据
src/bookfinder_shop/   正式业务代码；不直接复制实验脚本作为服务
tests/                 正式模块测试
experiments/           保留的书源、下载和文件核验实验
var/                   本机文件、第三方参考源码、工具、临时数据和日志（不入库）
.local/                本机加密凭据（不入库）
```

已下载的图书保存在 `var/artifacts/pdf`、`var/artifacts/epub`。目录整理和产物位置见[整理记录](docs/research/workspace-cleanup.md)。

## 本地环境

使用 Python 3.12 或更高版本，在项目根目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[experiments]"
.\.venv\Scripts\python.exe -m unittest discover -s experiments/scripts -p "test_*.py"
```

MCP 实验额外需要 Node.js 24，在 `experiments` 中安装其锁定的 npm 依赖，详见实验说明。配置和凭据不写入源码；现有 DPAPI 配置仅供当前 Windows 用户的本地实验使用。
