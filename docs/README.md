# 文档导航

| 文档 | 用途 |
| --- | --- |
| [产品需求](product/prd.md) | 店铺、客服、订单、找书和交付的整体范围 |
| [找书模块设计](design/book-finding.md) | Agent 与工具的职责、下载恢复与文件复用、字段说明和并发规则 |
| [Agent 模块设计](design/agent-design.md) | Deep Agents 接入、会话与工具边界、Memory、多轮上下文和验收范围；待审阅 |
| [开发说明](development.md) | 当前已实现的范围、运行入口和验证方法 |
| [单机版本发布](deployment.md) | 依赖锁、发布包、候选预检、安全停机、回退与中断恢复 |
| [书源验证](research/source-validation.md) | 已实测的获取方式、样本和限制 |
| [Azure 网络初筛](research/azure-network-check.md) | 候选地域的公开入口与匿名接口实测、来源和验证边界 |
| [Azure 资源核查](research/azure-resource-check.md) | 学生订阅服务注册、VM 配额与规格限制、托管 PostgreSQL 候选 |
| [Azure 实例验证](research/azure-instance-validation.md) | 已创建的资源、费用核对、真实云端下载与续传结果、管理连接限制 |
| [开源项目评估](research/open-source-evaluation.md) | 哪些代码可借鉴、哪些能力尚未成立 |
| [工作区整理记录](research/workspace-cleanup.md) | 目录迁移、保留与删除范围 |

后续按需要新增 `design/shop-channels.md` 和 `design/delivery.md`，分别描述平台接入和文件交付；目前不创建空白设计文档。

设计描述目标行为，研究报告描述已经发生的验证。原始证据在 `research/evidence`，保留当时的时间、版本和错误；历史记录中的“未完成”不覆盖后续验收结果。特别是《国际组织》第二版，最终状态以用户阅读验收通过为准。
