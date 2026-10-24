# Azure 单机发布

发布与回退入口为 `deploy.py`，服务模板为 `bookfinder-worker.service`。完整用法、前置条件、版本目录和故障恢复见 [单机版本发布](../../docs/deployment.md)，不要手工把带占位符的模板直接复制到 systemd。

云资源及首次下载验收见 [Azure 实例验证](../../docs/research/azure-instance-validation.md)。本轮只在隔离目录验证新发布流程，没有切换正式 worker；实际服务仍使用首次部署目录，首次标准发布会保留它用于回退。

来源与数据库配置放在 `/etc/bookfinder/worker.env`，root 所有、权限 600，不放入源码或发布包。管理员凭据只在开发机 DPAPI 配置中加密保存。应用使用 `sslmode=verify-full`、系统 CA 和 `sslcertmode=disable`；后者只关闭未使用的客户端证书探测，不关闭服务器身份验证。

本机 SSH 连通性尚未解决，可使用 Azure 官方 Run Command 管理：

```sh
systemctl is-active bookfinder-worker
systemctl show bookfinder-worker -p NRestarts -p MemoryCurrent
journalctl -u bookfinder-worker --since '15 minutes ago' --no-pager
```

不要输出配置文件、启用凭据与完整下载 URL 的调试日志，或把数据库管理员用于常驻服务。当前没有 HTTP API、Agent、店铺入口与网盘交付，也尚未配置外部告警、日志保留和磁盘清理。
