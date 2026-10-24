# Azure 学生订阅资源核查

核查日期：2026-10-24。通过已登录的 Azure CLI 查询当前学生订阅，未创建虚拟机、数据库或其他业务资源，未升级付费订阅。

## 结论

下一步创建验证实例时，优先考虑日本东部（`japaneast`）的 `Standard_B2ats_v2`，选择当前未列出限制的可用区 2。数据库考虑同地域 PostgreSQL Flexible Server，Burstable 层级、`Standard_B1ms`、32GB 存储。

本页记录创建前的规格与配额核查。后续已实际创建日本东部虚拟机并验证下载，最新进展见 [Azure 实例验证](azure-instance-validation.md)；公共探针结果见 [Azure 网络初筛](azure-network-check.md)。

## 已完成的订阅操作

经用户授权，注册了以下资源提供程序；回查状态均为 `Registered`：

- `Microsoft.Compute`：启用虚拟机服务。
- `Microsoft.DBforPostgreSQL`：启用托管 PostgreSQL 服务。

注册服务不等于创建实例。当前查询复用 Azure CLI 登录缓存，无需为每次查询重新登录。

## 虚拟机规格与配额

| 检查项 | 日本东部 | 韩国中部 |
| --- | --- | --- |
| 订阅地域策略 | 允许 | 允许 |
| 地域总 vCPU：已用 / 上限 | 0 / 6 | 0 / 6 |
| Standard BS 系列 vCPU：已用 / 上限 | 0 / 4 | 0 / 4 |
| Standard Basv2 系列 vCPU：已用 / 上限 | 0 / 10 | 0 / 10 |
| Standard Bpsv2 系列 vCPU：已用 / 上限 | 0 / 10 | 0 / 10 |
| `Standard_B1s` | 地域级 `NotAvailableForSubscription`，不可作为候选 | 未取得规格限制结果 |
| `Standard_B2ats_v2` | 仅列出可用区 1、3 的订阅限制，可用区 2 未列出限制 | 未取得规格限制结果 |
| `Standard_B2pts_v2` | 未列出订阅限制，列出的可用区为 3 | 未取得规格限制结果 |

每台候选 B2 虚拟机需要 2 个 vCPU，地域总配额和对应系列配额均满足一台的需求。系列上限不能突破地域总上限。

`B2ats_v2` 是 x64 / AMD，`B2pts_v2` 是 ARM64；两者本次接口返回均为 **2 vCPU、1GiB 内存**。优先 x64 可减少依赖兼容性验证，但 1GiB 内存对应用、worker 和浏览器自动化仍较紧张，部署后需要实测，不能只看 CPU 数量。

韩国中部的规格列表查询超时，直接 ARM REST 查询也未取得结果。这里记录为“未确认”，不能解释为没有规格或没有容量。日本东部已有有效结果，不需要为这次核查改成付费规格。

## 托管 PostgreSQL

日本东部、韩国中部的 capabilities 接口均返回：

- Burstable 层级包含 `Standard_B1ms`，1 vCore、2GiB 内存。
- 支持 32GB 存储，列出了 PostgreSQL 16。
- 地域、层级及 B1ms 规格的 `status`、`reason` 未返回限制说明；地域 `restricted` 为 null。

这确认了接口中存在目标规格，尚未验证实际创建、数据库连接和现场容量。以后创建时必须明确选择 B1ms；接口返回的 Burstable 默认规格为 B2s，不能直接接受默认值。存储类型、高可用和备份选项也需显式核对，不能仅凭 32GB 容量就认定所有配置都免费。

## 免费范围与下一步

当前订阅控制台已显示上述虚拟机与 PostgreSQL 的免费用量权益。免费权益、配额、规格限制和现场容量是四件事：有免费权益不代表任意规格都能创建，也不代表配套资源全部免费。

创建前还需核对系统盘、公网 IP、出站流量和数据库配置的费用。完成配置与费用确认后，再创建一台日本东部验证实例，测试真实下载、续传、模型调用及网盘交付。

本次有效查询证据位于 `var/runs/deployment-research/availability/`：日本东部的 VM SKU 列表、两地 VM 配额及 PostgreSQL capabilities。未取得韩国 VM SKU 的有效结果，不生成成功记录。

参考：[资源提供程序注册说明](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/resource-providers-and-types)、[VM 配额说明](https://learn.microsoft.com/en-us/azure/virtual-machines/quotas)。
