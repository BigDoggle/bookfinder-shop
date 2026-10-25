# Azure 实例与下载链路验证

基础设施与下载验证：2026-10-24；正式发布与运行复查：2026-10-25。本文汇总地域选择依据和自有 Azure 实例上的验证结果。

## 当前结论

日本东部已实际创建虚拟机，正式书源适配器的登录、搜索、文件取址、完整 PDF 下载和断点续传验证通过。托管 PostgreSQL 已创建，TLS 连接、业务表初始化通过，下载 worker 已通过 GitHub Actions 正式发布，并通过运行健康复查。Agent、店铺消息入口和网盘交付尚未上线，不能把基础设施与发布验证视为完整商铺服务上线。

## 地域与规格选择依据

创建前核查时，学生订阅允许日本东部、韩国中部、马来西亚西部、印度中部和阿联酋北部；香港和新加坡不在该次白名单内。日本东部的 x64 `Standard_B2ats_v2` 在可用区 2 未列出订阅限制，地域与系列 vCPU 配额足够；`Standard_B1s` 则返回 `NotAvailableForSubscription`。最终容量以本次实际创建成功为依据，不把旧配额作为未来创建保证。

Globalping 的日本与韩国 Microsoft 网络探针均能到达 Z-Library EAPI、Anna 和百度网盘入口，但 Z-Library 首页返回浏览器验证页，Anna 搜索受到防护拦截。其他地域样本并非 Azure 实例，因此只用于初筛，不能代替真实登录、下载或上传验证。原始公开探针记录在 `var/runs/deployment-research/network/`，创建前的规格与配额响应在同级 `availability/`。

已注册 `Microsoft.Compute` 和 `Microsoft.DBforPostgreSQL`。PostgreSQL 显式选择 B1ms、32GB，避免接口默认 B2s；免费权益、订阅限制、配额和现场容量分别核查，费用按实际配套资源核算。

## 实际创建的资源

| 项目 | 配置 |
| --- | --- |
| 资源组 | `rg-bookfinder-jpe` |
| 虚拟机 | `vm-bookfinder-jpe`，日本东部，可用区 2 |
| 计算规格 | `Standard_B2ats_v2`，x64，2 vCPU / 1GiB |
| 系统 | Ubuntu 24.04 LTS，镜像 `24.04.202610210` |
| 系统盘 | 64GiB，Premium SSD LRS，已回查为 P6 |
| 公网地址 | 一个 Standard 静态 IPv4 |
| 网络 | 一个 VNet、子网、NIC、NSG；SSH 仅允许登记的单个出口 IP |
| 数据库 | PostgreSQL 16、Burstable B1ms、32GB Premium SSD P4；禁用高可用、异地备份和存储自动扩容，备份保留 7 天 |

没有创建 NAT Gateway、Bastion、负载均衡或额外数据盘。1GiB 内存实例已配置 2GiB 交换文件，应对安装峰值；交换文件不能代替物理内存容量。

## 费用核对

使用微软 Retail Prices API 查询日本东部的公开价格：

- Linux B2ats_v2 常规零售价为 0.0123 USD/小时；当前订阅已有对应的每月 750 小时免费权益。
- P6 LRS 磁盘常规零售价为 11.7399 USD/月；当前订阅已有 P6 磁盘免费用量权益。
- Standard 静态公网 IPv4 为 0.005 USD/小时，按 730 小时约 3.65 USD/月。保守按需要消耗学生赠送额度计算，不把此前看到的通用公网 IP 免费计量项直接套到 Standard SKU。

这是配置前的估算，不是已经出账的金额。免费权益有期限和用量上限，公网流量、备份超量和其他服务需另行核算；账单需要在计量数据更新后复核。虚拟机关机不会自动释放公网 IP 或磁盘。

价格来源：[微软 Retail Prices API](https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices)。原始价格响应在 `var/runs/deployment-research/pricing/`。

## 真实下载结果

复用项目当前正式的 `ZLibraryAdapter`、`ZLibraryDownloadSource` 和 `HTTPDownloader`。应用代码从当前工作区打包，不包含 `.local`、Git 历史或本机凭据；文件清单和指纹保存在运行证据目录。

| 项目 | 结果 |
| --- | --- |
| 样本 | 天津大学《化工原理》第四版下册，ISBN 9787040604245 |
| 登录、搜索、取址 | 成功，找到一个精确 ISBN 的 PDF 候选 |
| 首次文件响应 | HTTP 200 |
| 主动中断位置 | 已持久保存 4,718,592 字节 |
| 恢复方式 | 重新建立下载工作区、重新登录取址，按检查点继续 |
| 续传响应 | HTTP 206，从 4,718,592 字节继续，正式下载器核对范围和强 ETag |
| 最终大小 | 72,212,956 字节 |
| PDF 页数 | 393 |
| SHA-256 | `da6f4e53698e607847e592c94b7fa4f1c2844766b704d7eab98cebfc6abbab18` |
| 内容依据 | 与此前本地已验收样本的 SHA-256 完全相同 |

这是受控中断与重新取址测试，没有模拟虚拟机断电或数据库丢失。文件保留在云主机 `/home/bookfinder/bookfinder-validation/download/content.partial`，其清单标记 `received_complete=true`；本次独立探针尚未把它登记成业务数据库中的文件资产。

同一虚拟机匿名请求：Anna 首页、百度网盘首页、GitHub、PyPI 返回 200；Docker Registry、OpenAI 与 DeepSeek 的模型列表入口返回预期的 401。它们只证明入口网络可达，不证明 Anna 搜索下载、网盘上传分享或模型认证调用成功。

## 管理连接与凭据

本机 SSH 在握手前断开，调整安全组出口白名单后仍未连通，根因未确认。443 上的临时 SSH 测试也未成功，其临时 NSG 规则与额外监听配置已经撤销。本次通过 Azure 官方 Run Command 完成安装与验证，不需要开放所有来源 IP。

书库凭据从现有 Windows DPAPI 配置读取，经云主机一次性公钥加密后传输，远端解密结果直接送入验证进程，不保存明文账号配置。测试完成后，一次性私钥和密文文件已由退出清理逻辑移除。数据库随机密码在本机以 DPAPI 保存，不写入源码、文档或日志。

SSH 管理连通性仍需单独修复。Run Command 可用于当前管理，但没有因此验证未来对外 HTTPS 服务的访问。

## 数据库与常驻进程

托管 PostgreSQL 已返回 `Ready`。防火墙仅允许应用虚拟机当前公网 IP，没有启用“所有 Azure 服务可访问”。应用账号 `bookfinder_app` 已通过 `sslmode=verify-full` 连接，实际会话 TLS 开启；业务 schema 已建立 `download_jobs`、`file_assets` 两张表。

管理员账号用于初始化，随机密码以开发机 DPAPI 保存；云端常驻 worker 使用独立应用账号。书源与应用数据库配置保存在 root 所有、权限 600 的 `/etc/bookfinder/worker.env`，不在源码或命令行中。数据库初始化的一次性传输密钥和密文会在初始化脚本退出时清理。

常驻服务为 `bookfinder-worker.service`，非 root 用户运行、开机启动、失败重启。正式代码由 `/opt/bookfinder/current` 指向版本目录，业务文件位于 `/var/lib/bookfinder/files`。首次部署使用的 `/opt/bookfinder/app` 和原虚拟环境保留为回退目标，不手工删除。管理方式和当前未实现范围见 [运行说明](../../infra/azure/README.md)。基础设施验证未向该 worker 提交真实业务作业；前述下载由独立探针完成。

启动复查发现两项部署配置问题：严格 umask 导致虚拟环境目录不可被运行用户访问；libpq 默认客户端证书路径又与 `ProtectHome=true` 冲突。已将代码读取与执行权授予应用组，并显式配置 `sslcertmode=disable`；服务器验证仍为 `verify-full`，秘密配置权限保持不变。最终进程验收应依据修复后持续运行检查，不能只采信首次启动的 active 状态。

修复后两次回查为同一进程，`active/running`、`NRestarts=0`，空闲内存约 42MiB。此时两张业务表均为 0 条记录，没有伪造已执行的业务任务；空闲内存不代表下载、PDF 检查或后续 Agent 的峰值内存。

## 正式发布验收

2026-10-25，用户手动触发 [Production release](https://github.com/BigDoggle/bookfinder-shop/actions/runs/40167292107)，选择 `deploy`。检查和构建通过，72 项正式测试及 17 项实验边界测试全部成功；PostgreSQL 测试使用 CI 临时数据库。

GitHub OIDC 登录、发布包传输与校验、候选预检和正式切换成功。发布版本为 `gh-1ef0ab37d3b0-40167292107-1`，对应提交 `1ef0ab37d3b0352e0796cbda3a801df9d6ebbcd7`，原布局记录为上一版本。

发布后独立回查确认该版本实际运行：worker 为 `active/running`、自动重启次数为 0，版本与进程心跳匹配、数据库连接和必需字段检查通过、文件目录可写，没有未完成发布事务。本次未重新执行真实找书任务，也未实际执行回退；后续线上状态需重新查询，不能用本次记录代替持续监控。发布与恢复操作见 [部署说明](../deployment.md)。

## Agent 正式发布与真实调用验收

2026-10-25，[PR #3](https://github.com/BigDoggle/bookfinder-shop/pull/3) 合并后，先执行 [verify](https://github.com/BigDoggle/bookfinder-shop/actions/runs/40176671977)，再执行 [deploy](https://github.com/BigDoggle/bookfinder-shop/actions/runs/40187815417)。两者成功；发布阶段的 Linux / PostgreSQL 16 CI 通过 92 项测试和 17 项实验边界测试。实际运行版本为 `gh-6a236aa4227c-40187815417-1`，代码提交为 `6a236aa4227c8d46bf55790e5b97c9f5fdb2b454`。

服务沿用 `bookfinder-worker.service` 名称，在同一进程运行 Agent、页面与下载 worker。正式 DeepSeek Key 独立于本地 Key，通过本机遮挡输入、DPAPI 加密保存和一次性 RSA 信封传输写入服务器 root/600 配置；没有进入 Git 或 Actions 变量。应用账号创建 `agent` 和 `agent_checkpoints`，未使用数据库管理员常驻运行，也未向 public 开放建表权限。

真实验收通过：DeepSeek 回复、重复消息去重、调用搜索工具查询 ISBN `9787040604245` 并获得 Z-Library 的《化工原理》第四版下册 PDF 候选。随后主动重启服务，在同一会话询问重启前的验收编号，模型正确回忆；该会话已有持久检查点。此次明确只查书目，没有提交新下载或订单，不能据此宣称 PDF 全链路重新验收。

复查为 `active`、自动重启 0 次，服务当前约 164 MiB、重启后峰值约 184 MiB；主机可用内存约 496 MiB。Agent 日志未发现错误事件或配置凭据原文。该快照只代表限量验收，未做并发压测。页面和 API 仅监听 `127.0.0.1:8765`，API 需要控制台令牌，尚未开放外部 HTTPS 入口。支付核验及百度网盘交付仍待实现，后续仅在核验付款后发送链接。详见[Agent 正式验收摘要](evidence/agent-production-validation.json)。

## 证据

本机 `var/runs/deployment-research/` 下保留价格响应、实例配置、源文件清单和 `cloud-download-report.json`；云端保留脱敏报告和下载检查点。敏感配置位于被 Git 忽略的 `.local`，不要随应用源码上传。

可随项目保存的脱敏结果见 [云端验收摘要](evidence/azure-live-validation.json)。
