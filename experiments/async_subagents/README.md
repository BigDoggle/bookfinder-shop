# 异步子 Agent 轻量验证

使用真实 Deep Agents、官方本地 Agent Server、SDK 和 ASGI 同部署调用，验证启动、独立上下文、主动通知、并行、更新、取消和异常。只有模型决策与耗时业务是可控替身；不调用模型 API、不访问书库、网盘、支付或正式数据库。

从项目根目录在独立环境运行，不改变正式依赖：

```powershell
.venv/Scripts/python.exe -m venv var/venvs/async-subagents
var/venvs/async-subagents/Scripts/python.exe -m pip install -r experiments/async_subagents/requirements.txt
var/venvs/async-subagents/Scripts/python.exe experiments/async_subagents/verify.py
```

`graphs.py` 定义主/子 Agent 与本地可控模型；`langgraph.json` 将两个 graph 注册到同一服务器；`verify.py` 自动选择回环端口，启动服务器、检查六个场景并终止本次进程树。运行副本、开发状态、日志和版本报告保存在 `var/runs/async-subagents/<UTC时间>/`，不散落到源文件目录。服务器只监听 127.0.0.1，不打开 Studio 或浏览器；关闭模型追踪和 CLI 使用统计，不向子进程传递常见密钥、令牌与数据库配置。

验证模型直接调用官方任务工具；不能因此宣称真实模型已学会可靠分派任务。通知断言同时检查模型收到的事件与实际生成的响应；多个事件可以由一轮模型响应共同处理。测试端观察服务器状态不等于 Agent 轮询业务任务。

实验使用开发内存运行时，不验证生产 PostgreSQL 恢复、重启续跑、持续高并发、付费许可或实际交付。正式接入前还需验证 worker 结果事件如何恢复子任务、需求版本与 outbox 去重，并核对服务器许可与资源开销。结论见[验证报告](../../docs/research/async-subagents-validation.md)。
