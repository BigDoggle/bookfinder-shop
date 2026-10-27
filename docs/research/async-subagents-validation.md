# 官方异步子 Agent 轻量验证

日期：2026-10-27。结论：在本地官方 Agent Server 上，主/子 Agent 的独立线程、后台执行、完成后主动唤醒及任务管理机制可行；可继续做项目接入验证，尚不代表已经具备生产上线条件。

## 验证方式

实验位于 [experiments/async_subagents](../../experiments/async_subagents/README.md)，不修改正式服务或其依赖环境。主、子 graph 注册在同一个真实 Agent Server，通过官方 ASGI transport 调用；子任务显式采用 isolated 模式。

版本：Deep Agents 0.7.28、LangGraph 1.2.17、SDK 0.4.9、CLI 0.4.40、Agent API 0.16.7、开发运行时 0.36.7。Deep Agents / LangGraph / SDK 与现有项目一致，其余为独立实验新增依赖。独立环境 `pip check` 通过。

模型使用本地可控替身，按场景调用官方 start/update/cancel 工具；耗时业务使用异步等待与自制结果。SDK、任务线程、运行队列、检查点、官方通知中间件及父会话自动运行均为真实实现，没有替换通知函数或手动调用主 Agent 伪造主动回复。未使用真实密钥、用户资料、PDF、外部书库或支付。

## 实测结果

最终六项检查全部通过，完整结果与线程编号见[机器可读证据](evidence/async-subagents-validation.json)。

| 场景 | 核验事实 |
| --- | --- |
| 独立上下文、空闲唤醒与继续聊天 | 父子 thread_id 不同；子 Agent 仅收到任务描述，未收到主会话专属标记；任务执行期间主会话能回复其他消息；无新用户输入时自动产生父会话 run 并处理结果；后续聊天不重复处理该通知。 |
| 主客服忙碌 | 子任务在主模型执行期间结束，主客服在本轮后续边界接收并处理一次结果。 |
| 两本并行 | 两个独立子任务同时处于 busy，主 Agent 收到并处理两个结果；允许多个通知进入同一模型响应。 |
| 修改要求 | update 保持同一个子任务 thread，旧 run 为 interrupted，新 run 返回新要求的结果。 |
| 取消任务 | 官方工具将任务标为 cancelled，原 run 为 interrupted；原任务耗时窗口结束后未收到成功通知。 |
| 子模型异常 | 刻意触发模型异常，主会话自动收到并处理 error 通知。此项不等于所有工具与基础设施异常均已覆盖。 |

## 对接设计的约束

- isolated 隔离的是启动聊天输入，不是自动实现跨用户权限隔离。运行 context、资源引用与 task_id 仍需应用授权检查。
- update 是中断旧 run 并启动新 run，不是向正在生成的模型请求直接插入内容。已发生的下载或发布副作用不会自动撤销，业务工具必须幂等并核对需求版本。
- 主客服应处理本轮所有未消费的任务事件，不能只读取最后一条通知。两个通知不要求机械生成两条客户回复。
- run 成功不等于书籍匹配、内容验收通过或付款完成；最终客服回复继续走既有事实校验与 outbox。
- 下载 worker 不会因启用异步子 Agent 就自动恢复子任务。下载结果到子任务、子任务结论到主客服，是两段不同的事件桥接。

## 尚未验证

本次只使用 `langgraph dev` 开发内存运行时，没有测试生产 PostgreSQL/队列下的重启恢复、通知与业务事务间崩溃窗口、持续压力或服务器费用。没有测试 interrupt 等待外部下载结果再恢复、真实 DeepSeek 分派与核验、图片引用权限或实际找书交付。因此暂不整体替换当前正式调度，也不将开发服务器当作生产部署方案。

下一阶段沿现有工具接入一条完整任务：启动子 Agent → 安排文件准备 → 保存状态并等待 → worker 事件恢复子任务 → 核对实际 PDF → 主客服主动发送确认图；同时验证需求变更、重复事件与恢复。采用 Agent Server 的生产依赖、许可及资源预算仍需核对。

## 官方依据

- [异步子 Agent](https://docs.langchain.com/oss/python/deepagents/async-subagents)：isolated、任务工具、同部署通知及 Beta 标记。
- [本地开发与测试](https://docs.langchain.com/langsmith/local-dev-testing)：dev 内存运行时与 PostgreSQL 生产相近测试环境的区别。
- [CLI](https://docs.langchain.com/langsmith/cli)：图注册、开发启动和部署工具。

上述机制以本次锁定版本和实测为准；实验源码只通过公开接口配置，不修改第三方库。
