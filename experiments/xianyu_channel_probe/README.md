# 闲鱼通道源码离线验证

目的：检查上游示例是否能直接承担常驻客服通道，复现影响本项目的控制流和回执问题。

运行前将下列仓库放在本项目忽略目录，版本见 docs/research/evidence/xianyu-repositories.json：

- var/references/cv-cat--XianYuApis
- var/references/DoLovya--pyxianyu

在项目根目录执行：

```powershell
.venv/Scripts/python.exe experiments/xianyu_channel_probe/probe_sources.py
```

探针只用标准库，通过 AST 加载选定方法，不导入上游业务模块、执行 JS 或启动脚本入口。网络、消息解码和部分回执对象被替换，所有消息均为合成输入；不登录、不联网、不发送消息，也不读取凭据。

输出到 docs/research/evidence/xianyu-offline-probe.json。verified 表示预期行为已复现，其中包含明确的问题反例；不表示图文收发、解码兼容、登录续期或云端部署已通过。

完整结论和下一步见 [闲鱼接入调研](../../docs/research/xianyu-integration.md)。本目录不是正式通道实现。
