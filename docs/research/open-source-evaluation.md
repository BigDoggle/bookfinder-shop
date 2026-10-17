# 开源找书项目评估

评估时间：2026-10-17。不可将项目介绍、静态代码检查和实际下载混为一谈。仓库地址、当时 commit 及本地保留情况见 [参考项目清单](evidence/reference-projects.json)；原始克隆记录保留不变。

| 项目 | 实测或审计结果 | 本项目取舍 |
| --- | --- | --- |
| [jmrplens/libgen-mcp](https://github.com/jmrplens/libgen-mcp) | v2.2.1 二进制 stdio 4 个工具可调用，Legal Reasoning 完整下载成功；检索补充源可配 | 作为聚合适配器，保留源码和二进制 |
| [calibrain/shelfmark](https://github.com/calibrain/shelfmark) | Python 3.14 下 LibGen 模块搜索、解析地址成功，36 项选定单测通过；未验证完整 Web/Docker 运行 | 参考提供器、任务及下载组织，保留源码，不整套搬入 |
| [rookslog/zlibrary-mcp](https://github.com/rookslog/zlibrary-mcp) | 匿名 EAPI 精确检索《国际组织》成功；早期 stdio 有 13 工具，账号下载未由原版完成 | 保留协议参考；继续使用独立适配器，不冒充原项目已验证下载 |
| [billmal071/bookdl](https://github.com/billmal071/bookdl) | v0.8 CLI Liber3 两次 EOF；代码发现 Range 200 追加风险；Anna 快速入口不适用普通检索 | 不选为统一底座，保留证据及 commit，删除工作副本 |
| [JeremiahM37/librarr](https://github.com/JeremiahM37/librarr) | v1.4.1 REST 启动、健康检查和检索请求可用；Anna 403、其他入口 EOF，无目标文件 | 不选为底座；默认外语过滤需留意，删除工作副本 |
| [zu1k/book-searcher](https://github.com/zu1k/book-searcher) | 静态代码显示依赖本地书目索引；未准备数据与 Rust 环境 | 不是现成跨站下载服务；删除工作副本 |
| [yzfly/LightRead](https://github.com/yzfly/LightRead) | 58 项选定离线测试通过，部分公开教材元数据可用；Zlib/Anna 主要是外部网页入口 | 不作为整书下载后端；删除工作副本 |
| [totallynotdavid/books](https://github.com/totallynotdavid/books) | TypeScript 搜索及地址解析实测成功；仅 LibGen，未实现自身传文件 | 可参考解析思路；200 错误页被解析为空，删除工作副本 |

## 为什么不能只用 libgen-mcp

本次源码快照 `cf250200aa46a6852b74e25e13b51afcef0d10c1`；运行二进制为 v2.2.1（构建 commit `8999c32`）。这两个版本的事实分别记录，不视为同一构建。

- Anna 数据包含 Z-Library 来源记录，**不等于直接调用 Z-Library 账号 EAPI**。该项目没有覆盖我们已验证的独立账号下载路线。
- `extra_sources=auto` 只在主要检索为空或失败时补充；`always` 才会主动并行查询补充源，还受服务端启用配置约束。
- Anna 下载使用免密 IPFS 或会员快速地址，不处理网页 `/slow_download/` 免费慢速流程。
- 宣称的多个下载源大部分面向论文，不代表每个都能下载整本教材。ISBN、MD5 等查询会走不同提供器。

因此采用“Z-Library 独立适配器 + libgen-mcp 聚合适配器 + Anna 免费网页补充”，由本项目统一候选、任务、回退和验收。

源码核对入口：`internal/discovery/annas.go`、`internal/libgen/source_annas.go`；位于本机 `var/references/jmrplens--libgen-mcp`。保留的二进制位于 `var/tools/libgen-mcp/libgen-mcp.exe`，发布包 SHA-256 见 [校验记录](evidence/open-source-tests/release-binary-checksums.json)。

第三方代码不并入 `src`；依赖选型和实际复制前检查具体文件许可证。特别是 zlibrary-mcp 根目录 MIT 与其内置 GPL-3.0 组件需要分别判断；LightRead 为 AGPL-3.0。首次整合先通过适配器调用，避免把第三方目录变成本项目隐含依赖。
