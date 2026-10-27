# 单机版本发布

本地开发，云端只有一个正式环境。构建与更新由版本脚本负责，GitHub Actions 调用同一套脚本；是否已发布到 GitHub 与实际运行结果需分别验收。

## 文件与职责

| 文件 | 作用 |
| --- | --- |
| `scripts/lock_dependencies.py` | 显式更新依赖锁，日常发布不执行 |
| `requirements/runtime.lock` | Linux x64 / Python 3.12 的运行依赖版本和 SHA-256 |
| `requirements/build.in`、`build.lock` | 发布包构建工具及其版本和哈希 |
| `scripts/build_release.py` | 从源码白名单构建 wheel 与发布包，生成外部校验值 |
| `infra/azure/deploy.py` | 服务器端安装、切换、检查、回退和恢复 |
| `infra/azure/bookfinder-worker.service` | 发布时渲染的 systemd 模板，不直接复制安装 |
| `src/bookfinder_shop/runtime.py` | worker 停机处理、心跳与候选版本检查 |
| `.github/workflows/check.yml` | 推送、PR 或手动发布时的检查、独立测试数据库和构建 |
| `.github/workflows/release.yml` | 仅允许 main 的手动验证、发布、回退与恢复 |
| `scripts/publish_azure.py` | 校验构建产物并通过 Managed Run Command 传输、执行、读取结果 |
| `scripts/configure_actions.py` | 首次配置托管身份、OIDC、VM 范围角色与仓库变量 |

## 构建

先提交需要发布的代码；构建默认拒绝未提交的工作区。版本号建议采用日期加 Git 短提交号，例如 `20261024-abc1234`，不能重复使用。

```powershell
.\.venv\Scripts\python.exe scripts/build_release.py 20261024-abc1234
```

产物位于 `var/releases/`，包含 `.tar.gz` 与 `.sha256`。包内只有应用 wheel、运行依赖锁、服务模板和 `release.json`，不包含凭据、Git 历史、数据库、PDF、测试文件或本机虚拟环境。元数据记录提交号、工作区是否有改动、源码指纹和文件校验值。

构建在临时虚拟环境中按 `build.lock` 安装构建工具。运行依赖在服务器的新版本目录中按 `runtime.lock` 安装，两处均启用哈希校验。发布不重新解析依赖版本；声明与锁不符时构建失败。

需要升级依赖时，先安装开发工具 `uv`，再执行 `python scripts/lock_dependencies.py`，检查锁变更并重新测试。运行锁针对正式 Linux 平台，不替代 Windows 开发环境的安装说明。

`--allow-dirty` 仅用于显式构建、安装未提交工作区的验证包，其标记不会抹去，默认正式构建和安装均拒绝此类包。

## 安装

前置条件：Linux x64、Python 3.12、systemd、已有 `bookfinder` 用户和找书业务表，以及 root 所有、权限 600 的 `/etc/bookfinder/worker.env`。配置须包含独立的正式 `API_KEY_DEEPSEEK`。脚本更新应用，不重新申请资源或生成密码。Agent 首次启动会在同一业务数据库创建 `agent`、`agent_checkpoints` 命名空间与表，需要应用角色拥有这些命名空间，或有本库的 CREATE 权限；不使用数据库管理员运行服务，不向 public 开放建表权限。

手动安装时，通过可信方式将控制器与发布包传到服务器。流水线使用 Azure Managed Run Command 传输，不依赖 SSH、公有下载链接或额外存储账号。使用构建时获得的 SHA-256，不以收到的包自行生成的哈希代替。

```sh
sudo python3 /path/to/deploy.py install /tmp/bookfinder-20261024-abc1234.tar.gz --sha256 <构建时的SHA-256>
sudo python3 /path/to/deploy.py status
```

发布顺序：

1. 取得排他锁，检查外部哈希、内部清单、平台和版本号，拒绝覆盖已有版本。
2. 在新版本目录安装独立虚拟环境、固定依赖与应用 wheel，执行 `pip check`；旧服务继续运行。
3. 使用相同用户、配置和文件系统沙箱检查候选版本：数据库连接、必需字段、来源配置格式和数据目录写入权限。预检不登录书库、不占下载额度、不改业务数据。
4. 写入恢复事务，停止旧 worker，确认退出后原子切换 `current`，安装服务模板并启动。
5. 检查数据库、版本心跳和本机 Agent HTTP 探针，核对进程、版本，并要求同一进程和重启计数连续稳定至少 15 秒；失败时恢复之前的程序和服务单元。旧版没有 Agent 标记时沿用旧版健康检查，因此可回退到仅运行下载 worker 的版本。

SIGTERM/SIGINT 使新 worker 停止领取下一项任务，当前任务继续使用原租约执行。systemd 最多等待 900 秒；超过上限可能强停，随后依靠已落盘检查点、文件锁和租约过期规则恢复，不保证每次发布完全不中断下载。

`bookfinder-worker.service` 保留原服务名，运行同一进程中的 Agent、聊天调试台和一个后台下载 worker。调试台只监听 `127.0.0.1:8765`，不开放公网端口；本机探针不消耗模型或下载额度。模型真实调用由发布后有限次数验收单独执行。单独运行多个 CLI worker 时应指定各自的 `--runtime-dir`，避免覆盖同一个心跳文件；下载根目录仍按原设计共享。

## 版本与数据

```text
/opt/bookfinder/
  releases/<版本号>/     发布元数据、wheel、依赖锁、服务模板、venv
  current -> releases/<版本号>
  deployment.json       当前版本与上一版本
  transaction.json      仅在切换或中断恢复期间存在
/etc/bookfinder/worker.env
/var/lib/bookfinder/files/
/var/lib/bookfinder/runtime/
```

配置、数据库、PDF 和续传清单不在版本目录内。发布与回退不会删除它们。发布器不执行业务改表；Agent 启动会执行幂等建表与已声明的兼容字段添加，官方 saver 在 `agent_checkpoints` 中初始化检查点表。以后变更表结构仍需设计兼容迁移，代码回退不能撤销改表。

失败候选和历史版本保留用于排查，不自动清理；重试构建使用新版本号。磁盘清理策略另行实现，不要直接删除当前版本、上一版本或首次迁移使用的探针版本。

## 回退与恢复

```sh
sudo python3 /path/to/deploy.py rollback
sudo python3 /path/to/deploy.py recover
```

`rollback` 用于已完成发布后的手动回退，同时保留刚才运行的版本作为上一版本。自动回退成功时发布命令仍返回失败，便于流水线报告真实结果。

若发布进程被杀或服务器在切换中宕机，事务记录会保留，新发布被拒绝；先执行 `recover` 恢复切换前版本。恢复也失败时不删除事务，保留现场修复。

首次从当前 `/opt/bookfinder/app`、`venv` 布局升级，控制器会保存原 systemd 单元；回退可恢复该单元及原目录。原 worker 没有新版本心跳，首次回退验证进程持续运行和只读数据库预检，后续版本间回退同时验证版本心跳。完成迁移前不要删除原目录。

## 验证依据

发布前在隔离目录验证了固定依赖安装、候选预检、真实 systemd 持续健康检查、停止心跳拒绝及失败恢复。该阶段的历史证据见 [发布脚本验证证据](research/evidence/release-validation.json)。

GitHub Actions 使用每次任务创建、结束即销毁的 PostgreSQL 16 服务运行集成测试，不使用正式数据库。2026-10-25 已完成首次正式发布及服务器健康复查，具体结果见 [Azure 实例验证](research/azure-instance-validation.md)。本地业务验证见 [开发说明](development.md)。

## GitHub Actions 使用

个人维护可直接在 main 开发和提交，通过检查后再发布；较大实验或暂不能发布的改动使用分支。推送 main 运行检查和构建，不自动部署；正式切换仍通过下述手动 release。

工作流需要提交到默认分支 `main`，才会显示手动入口。推送和 PR 执行 `Check and build`：固定依赖安装、代码检查、全部正式测试、保留边界测试、发布包构建和产物上传，产物保留 7 天。

在仓库 Actions 页面选择 `Production release` → `Run workflow`，分支选择 `main`，操作有：

- `verify`：验证 OIDC、权限、产物哈希、传输与既有服务状态，不安装版本或切换 worker。
- `deploy`：发布本次触发时 main 对应的提交。
- `rollback`：调用服务器的上一版本回退。
- `recover`：恢复中断的发布事务。

发布会重新复用检查与构建流程；只有该阶段成功，发布阶段才获准请求 OIDC 令牌。Azure 身份仅信任该仓库 main 分支，无长期客户端密码；GitHub 私有仓库不必依赖环境审批功能。所有正式操作共用一个并发组，不自动取消已经运行的发布。

OIDC 主体前缀从 GitHub 的仓库设置读取。新仓库的默认主体可能含账号和仓库的不可变 ID，不能根据显示名称拼接旧格式；自定义模板或无法读取的设置会停止配置，不猜测、更不关闭不可变主体保护。说明见 [GitHub OIDC 文档](https://docs.github.com/en/actions/reference/security/oidc#immutable-subject-claims)。

首次配置由管理员在本地执行，沿用已登录 Azure CLI 与 Git 的 GitHub 凭据。传入 `--subscription`、`--repository`、`--group`、`--vm`、`--location`；非默认 Azure CLI 路径可通过 `AZURE_CLI` 指定。配置创建用户分配托管身份与联邦凭据，只把自定义角色分配到指定 VM，不授予 GitHub 订阅 Owner/Contributor，也不赋予数据库或网络管理权限。管理员角色定义的可分配范围和实际 VM 角色分配不是同一件事。

仓库使用六个非秘密变量：`AZURE_CLIENT_ID`、`AZURE_TENANT_ID`、`AZURE_SUBSCRIPTION_ID`、`AZURE_RESOURCE_GROUP`、`AZURE_VM_NAME`、`AZURE_LOCATION`。书库密码、数据库密码和 SSH 私钥都不进入 GitHub。

传输同时核对包、控制器和 Git 提交；远端再次核验后才运行。发布器检查脚本真实执行状态、退出码和唯一结果标记，不能把控制面 `Succeeded` 当成脚本成功。写请求网络结果未知时只查询同一命令，不重新提交。执行失败或等待超时保留命令供排查；成功后删除临时命令和传输目录。

手动取消 Actions 不保证已经开始的远端命令停止。此时先检查 VM 上的托管命令和 `transaction.json`，必要时执行恢复；不要盲目重试。回退恢复的控制器锁仍防止同一节点同时切换。

## 百度网盘发布配置

正式环境已安装官方 bdpan 3.8.8，使用运行主服务的 bookfinder 用户通过官方 Skill 的 login.sh 单独授权。HOME 设置为 `/var/lib/bookfinder`，CLI 位于 `/var/lib/bookfinder/.local/bin/bdpan`，官方脚本位于 `/opt/bookfinder/tools/baidu-drive/scripts/`。安装脚本在服务用户可写的目录执行，避免安装器下载时因工作目录不可写失败。脚本按固定官方提交及 SHA-256 核验，不自动更新工具、不读取 Token 配置、不复制本机授权。

`/etc/bookfinder/worker.env` 中启用 `BOOKFINDER_BDPAN_ENABLED=1`、`BOOKFINDER_BDPAN_BACKEND=bdpan`、`BOOKFINDER_BDPAN_DIRECTORY=找书商铺`，可执行文件配置为上述完整路径，超时 300 秒。应用代码发布不覆盖此配置；官方 Token 数据留在服务用户 HOME 下的私有目录，符合当前 ProtectHome 与 ReadWritePaths 沙箱。

授权失效时由店主在服务器以同一用户运行官方 login.sh 完成授权；无交互终端时可由受控的一次性中继连接该脚本的 stdin，保留用户确认，授权码不得出现在命令行、管理脚本或日志明文中。实际用户授权不交给 CI 执行。工具文档声明临期自动刷新，当前没有自建每日刷新任务，未验证跨自然到期行为。

2026-10-26 已通过正式工作台接口与浏览器完成自制 PDF 分享及复用验证，并以相同沙箱回下载核对哈希。详细结果见[网盘接入调研](research/baidu-netdisk.md)。店主管理入口创建分享不代表已经核验付款或发送给客户。
