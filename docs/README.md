# 文档导航

| 文档 | 用途 |
| --- | --- |
| [产品需求](product/prd.md) | 店铺、客服、订单、找书和交付的整体范围 |
| [找书模块设计](design/book-finding.md) | Agent 与工具的职责、下载恢复与文件复用、字段说明和并发规则 |
| [Agent 模块设计](design/agent-design.md) | 已确认的 Deep Agents Harness、DeepSeek 配置、Memory、工具、追加输入、通知和落库边界；当前实现见开发说明 |
| [异步子 Agent 验证](research/async-subagents-validation.md) | 独立上下文、后台通知、并行、更新与取消的官方运行机制实测及接入限制 |
| [百度网盘发布设计](design/delivery.md) | 官方应用目录、按书名发布、复用、并发、恢复及付款边界 |
| [开发说明](development.md) | 当前已实现的范围、运行入口和验证方法 |
| [单机版本发布](deployment.md) | 依赖锁、发布包、候选预检、安全停机、回退与中断恢复 |
| [书源验证](research/source-validation.md) | 已实测的获取方式、样本和限制 |
| [百度网盘接入调研](research/baidu-netdisk.md) | 官方 API、MCP、开发者资质与上传分享的待验证项 |
| [Azure 实例验证](research/azure-instance-validation.md) | 地域选择依据、实际资源、费用、云端下载与续传，以及正式发布验收 |
| [开源项目评估](research/open-source-evaluation.md) | 哪些代码可借鉴、哪些能力尚未成立 |

店铺平台接入后续按需要新增 `design/shop-channels.md`，目前不创建空白设计文档。

设计描述目标行为，研究报告描述已经发生的验证。原始证据在 `research/evidence`，保留当时的时间、版本和错误；历史记录中的“未完成”不覆盖后续验收结果。特别是《国际组织》第二版，最终状态以用户阅读验收通过为准。
