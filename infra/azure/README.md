# Azure 单机发布

发布与回退入口为 `deploy.py`，服务模板为 `bookfinder-worker.service`。完整用法、前置条件、版本目录和故障恢复见 [单机版本发布](../../docs/deployment.md)，不要手工把带占位符的模板直接复制到 systemd。

云资源、首次下载与正式发布验收见 [Azure 实例验证](../../docs/research/azure-instance-validation.md)。正式服务使用 `/opt/bookfinder/current` 指向的版本目录；首次部署目录已保留为回退目标。后续发布以服务器部署状态和对应 Actions 结果为准。

来源与数据库配置放在 `/etc/bookfinder/worker.env`，root 所有、权限 600，不放入源码或发布包。管理员凭据只在开发机 DPAPI 配置中加密保存。应用使用 `sslmode=verify-full`、系统 CA 和 `sslcertmode=disable`；后者只关闭未使用的客户端证书探测，不关闭服务器身份验证。

本机 SSH 连通性尚未解决，可使用 Azure 官方 Run Command 管理：

```sh
systemctl is-active bookfinder-worker
systemctl show bookfinder-worker -p NRestarts -p MemoryCurrent
journalctl -u bookfinder-worker --since '15 minutes ago' --no-pager
```

不要输出配置文件、启用凭据与完整下载 URL 的调试日志，或把数据库管理员用于常驻服务。新版本同进程运行 Agent、下载 worker 和仅监听本机的聊天调试台；模型密钥使用独立的正式 Key。Agent 日志在 `/var/lib/bookfinder/logs/agent` 按大小轮转。官方网盘上传与分享已在店主管理入口启用，配置及授权边界见发布文档。店铺入口、支付核验、客户自动交付、外部告警与业务磁盘清理尚未实现；网盘链接须核验付款后交付。

## 正式工作台入口

正式页面为 `https://74.176.208.69/`。Caddy 2.11.7 作为独立 systemd 服务监听公网 80/443，反向代理到 `127.0.0.1:8765`，应用端口和数据库不直接对公网开放；HTTP 自动转为 HTTPS。Azure NSG 的 `AllowBookfinderWeb` 仅放行 TCP 80/443，保留现有 SSH 来源限制。

配置模板见 [Caddyfile](Caddyfile)，将 `@PUBLIC_ADDRESS@` 替换为实际公网 IP 后安装到 `/etc/caddy/Caddyfile`，使用 `caddy validate --config /etc/caddy/Caddyfile` 校验，再 `systemctl reload caddy`。Caddy 使用[官方稳定版软件源](https://caddyserver.com/docs/install#debian-ubuntu-raspbian)，证书由 Let's Encrypt `shortlived` profile 签发并由 Caddy 自动管理续期；IP 经 Azure NAT 转发，需设置 `default_sni`，使不发送 SNI 的 IP 客户端也能匹配公网证书。证书与私钥由 Caddy 保存在其系统数据目录，不进项目发布包。

图片 POST `/api/conversations/*/images` 的反向代理请求体上限为 10485760 字节，与应用单张 10MiB 上限一致；其余入口维持 64KB。图片上传需同步应用版本和 Caddyfile，发布应用代码不会自动重载独立的 Caddy 配置。模板修改后应先备份现有配置、校验候选配置，再原子替换并 reload；失败恢复原配置。公网 `/healthz` 继续返回 404。

前端页面可直接打开，会话、消息和调试 API 仍须认证。工作台口令为 `BOOKFINDER_CONSOLE_TOKEN`，不是 DeepSeek API Key。登录成功默认签发 30 天 HttpOnly Cookie，再次打开工作台且认证成功时续期；关闭浏览器后仍可恢复。过期、主动退出、更换浏览器或清除 Cookie 后需要重新连接，更换服务器口令会使旧登录失效。固定口令不保存至浏览器普通存储；本机加密副本在 `.local/console-production.dpapi`，可使用 PowerShell 7 运行 `scripts/show_console_access.ps1` 在遮挡窗口复制，不在终端或聊天中输出。`/healthz` 不经公网反向代理，仅供本机发布检查。

2026-10-25 已从开发机验证 HTTPS 证书信任、页面 200、无令牌 API 401、公网探针 404，并在浏览器登录后读取到正式环境既有找书会话。此验证不表示证书已经经历一次实际自动续期，也不替代外部可用性告警。
