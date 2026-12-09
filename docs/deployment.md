# 单机版本发布

本地开发，云端只有一个正式环境。构建与更新由版本脚本负责，GitHub Actions 调用同一套脚本；是否已发布到 GitHub 与实际运行结果需分别验收。

正式站点运行在 Azure VM，由现有 Caddy 入口服务 `books.bigdoggy.cn`。网页会话和 LangGraph 检查点均使用 VM 本地的 SQLite。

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
| `.github/workflows/check.yml` | 分支、标签和 PR 的检查与构建，也供正式发布复用 |
| `.github/workflows/release.yml` | 推送 `main` 时自动发布，以及 `main` 的手动验证、发布、回退与恢复 |
| `scripts/publish_azure.py`、`scripts/azure_release_vm.py` | 启动 Azure 发布命令，由 VM 下载 GitHub Actions 产物并校验后安装 |
| `scripts/migrate_web_sqlite.py` | 将旧网页会话、任务和检查点一次性迁入 SQLite |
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

服务使用 Linux x64、Python 3.12、SQLite 3.39 或以上版本和 systemd。`/etc/bookfinder/worker.env` 由 root 持有，权限为 600，配置独立的正式 `API_KEY_DEEPSEEK` 与 `BOOKFINDER_SQLITE_PATH=/var/lib/bookfinder/sqlite/web.sqlite3`。SQLite 目录由 `bookfinder` 用户写入。首次启动会初始化业务库与同目录的检查点库。

手动安装时，将控制器与发布包传到服务器。流水线使用 Azure Managed Run Command 启动一个发布命令，VM 用本次 GitHub Actions 的只读令牌下载产物，并按照构建结果校验发布包、控制器和提交号。令牌通过 Azure 受保护参数交给下载进程。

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

`bookfinder-worker.service` 保留原服务名，运行只提供检索的网页 Agent。网页只监听 `127.0.0.1:8765`，由 Caddy 接收 HTTPS。发布标识中的组件决定检查项目：网页检查 HTTP 的进程和版本，旧版下载 worker 继续检查心跳。正式模型与书源调用在发布后单独验收。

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
/var/lib/bookfinder/sqlite/web.sqlite3              网页业务库
/var/lib/bookfinder/sqlite/web.sqlite3.checkpoints  LangGraph 检查点库
```

发布与回退共用持久目录。备份时使用 SQLite 备份接口或停写后的完整快照，一起保留两个数据库、访客文件和签名文件。代码回退无法撤销数据库变更。

旧环境迁移时，先停写 PostgreSQL 网页服务，使用新版本的 Python 环境执行 `scripts/migrate_web_sqlite.py <空目录>`。脚本在只读事务内复制网页记录和检查点，并校验完整性。将结果交给 `bookfinder` 用户后切换到 `BOOKFINDER_SQLITE_PATH`。原 PostgreSQL 数据可用于迁移验收，历史渠道和下载表由其原入口维护。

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

推送 `main` 会触发 `Production release`。检查和构建成功后，GitHub Actions 通过 Azure OIDC 发布该提交并核对服务健康状态。较大实验或暂不能发布的改动使用其他分支。

其他分支、标签推送和 PR 运行 `Check and build`。这套流程安装锁定依赖、检查代码、运行测试并构建发布包，产物保留 7 天。`Production release` 复用同一套流程。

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

## 历史网盘验证

公开网页只回复来源链接，发布时不需要百度网盘授权。旧版正式环境的独立网盘测试见[网盘接入调研](research/baidu-netdisk.md)。
