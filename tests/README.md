# 正式测试

正式测试覆盖候选匹配、来源故障隔离、有限重试、凭据保护、文件复用和 PostgreSQL 并发任务。运行方法见[开发说明](../docs/development.md)。普通测试离线执行；集成测试使用独立临时数据库。

现有 17 项下载与凭据边界离线测试保留在 `experiments/scripts/test_*.py`，执行方式见根目录 README。后续提炼正式下载组件时，测试随组件迁入本目录。

`test_deploy.py` 在 Linux 上验证真实符号链接、文件锁、预检失败不停止旧服务、切换失败回退、首次迁移回退及发布中断恢复；使用临时目录和替身服务，不操作正式 systemd。Windows 默认跳过这一组。`test_runtime.py` 验证停止后完成当前任务且不再领取，以及 Linux 的真实 SIGTERM 退出行为。
