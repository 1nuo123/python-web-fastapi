# 生产环境 Docker 一键部署与长期运维指南

日常发布从第 4 节开始。遇到故障，先在服务器后端仓库执行 `bash deploy/production.sh status` 和 `bash deploy/production.sh releases`，再按第 5 节选恢复目标。

| 当前情况 | 应采取的操作 |
| --- | --- |
| SSH 断开、发布结果不明 | `bash deploy/production.sh deploy-log --follow` 查看原任务，结合锁状态判断，先不要重复发布 |
| 拉取或备份失败，容器仍运行原版本 | 排除故障后重新执行预检输出的更新命令 |
| 已切换容器，新版未通过验收，台账尚未更新 | 确认数据库兼容后执行 `bash deploy/production.sh rollback current` |
| 新版已登记成功，之后发现应用回归 | 确认数据库兼容后执行 `bash deploy/production.sh rollback`，默认目标是 `previous` |
| 数据库也需要恢复 | 先核对备份时间和镜像，按第 5.2 节停写恢复，再按该备份的 `.metadata` 启动应用 |

## 1. 运行边界

生产使用单机 Docker Compose。两仓的 GitHub Actions 分别构建镜像，服务器拉取后按 `@sha256` 启动。`deploy/production.sh` 统一管理部署、备份和恢复，`deploy/run-production-ip.sh` 只转发到 `deploy`。服务器无需安装 Node、Python 或常驻发布代理。

只有 Caddy 发布宿主机端口。Caddy、FastAPI 和 Nuxt 通过内部网络 `fastapi-web-production-edge` 通信，子网固定为 `172.30.0.0/24`，必须与后端可信代理配置一致。PostgreSQL、Redis 和 RabbitMQ 使用后端项目的私有网络。单机切换可能短暂中断连接，涉及不兼容迁移时应事先安排停写窗口。

## 2. 镜像与资源档位

两仓的 `.github/workflows/production-image.yml` 在推送 `main` 时预检 Compose 并发布对应提交的镜像。后端还执行生产密钥边界检查。镜像包含 OCI 提交标签、Provenance 和 SBOM。

| 镜像 | 使用者 |
| --- | --- |
| `ghcr.io/1nuo123/python-web-fastapi:<commit-sha>` | `migration`、`app`、`task-worker` |
| `ghcr.io/1nuo123/typescript-web-nuxt:<commit-sha>` | `frontend` |

`main` 标签会移动。日常部署使用两仓各自的提交 SHA，拉取失败即停止；显式指定的 Digest 优先复用本机缓存。生产覆盖已启用常驻 worker，无需设置 `COMPOSE_PROFILES`。

后端 `.env.production.local` 中的 `PRODUCTION_RESOURCE_PROFILE` 控制整个栈。命令行同名变量可临时覆盖。长期变更应修改后端文件并重新部署，前端旧文件中的同名值无需同步。

| 档位 | 资源安排 |
| --- | --- |
| `standard`（默认，建议 4 GiB 及以上） | app 和 worker 各 1 GiB，前端 512 MiB，Caddy 256 MiB。数据服务按主机实际负载留量 |
| `small`（2 核 2 GiB 小规格资源档位） | 七个常驻容器上限合计 **1,120 MiB**。PostgreSQL 160、Redis 64、RabbitMQ 160、app 320、worker 192、前端 160、Caddy 64 MiB。一次性迁移另有 256 MiB 上限 |

`small` 在两仓追加 `compose.production.small.yml`，在网关追加 `deploy/caddy/compose.small.yml`。内存上限不代表稳定负载，出现 OOM 时结合 `docker stats --no-stream` 和服务日志判断。

## 3. 首次服务器准备

### 3.1 账号与依赖

使用同一 Linux 部署账号执行手工操作和定时备份。该账号需要 Docker、两仓工作区及 `/var/backups/fastapi-web` 的访问权限。准备 Bash、Git、curl、OpenSSL、flock、tar、GNU coreutils、awk 和 Docker Compose v2，另备好常见的 `xargs` 工具。Compose 需支持 `!reset`、`up --wait` 与 `run --env-from-file`。两个仓库的 Actions 需要 `contents: read` 和 `packages: write`。

两个私有仓库各配置只读 Deploy Key。下方克隆命令使用部署账号的 `~/.ssh/config` 中的 `github-backend`、`github-frontend` 两个 Host，均指向 `github.com`，分别使用对应的 IdentityFile 和 `IdentitiesOnly yes`。已有可访问两仓的 Git 凭证时也可使用实际克隆地址。

GHCR 使用能读取两个包的账号登录一次。令牌只需 `read:packages`，不要写入项目环境文件或命令行参数。

```bash
read -r -p 'GHCR user: ' ghcr_user
read -r -s -p 'GHCR read-only token: ' ghcr_token
printf '\n'
printf '%s' "$ghcr_token" | docker login ghcr.io --username "$ghcr_user" --password-stdin
unset ghcr_token
```

### 3.2 正式域名与 HTTPS 启用

让 `nuotop.xyz` 的 DNS 记录指向服务器，放行 TCP 80、TCP 443 和 UDP 443。Caddy 自动签发和续期证书。使用 Cloudflare Origin Rule 回源 8443 时，需另行放行对应来源的 TCP 8443，在后端环境文件设置 `CADDY_CLOUDFLARE_ORIGIN_HTTPS_PORT=8443`，保留 `CADDY_HTTPS_PORT=443`。更换域名时同步检查 `PRODUCTION_SITE_ADDRESS`、`stream_runtime_production.toml` 的浏览器来源与 Agent 的 `-PublicOrigin`。

```bash
install -d -m 755 /opt/web
cd /opt/web
git clone git@github-backend:1nuo123/python-web-fastapi.git
git clone git@github-frontend:1nuo123/typescript-web-nuxt.git
cd /opt/web/python-web-fastapi
```

### 3.3 初始化一次

先确认两仓当前提交的 CI 镜像已经发布。标准主机执行下列命令。

```bash
PRODUCTION_CODEX_FEATURE_ENABLED=true bash deploy/production.sh bootstrap
```

2 GiB 主机改用小规格命令。

```bash
PRODUCTION_RESOURCE_PROFILE=small PRODUCTION_CODEX_FEATURE_ENABLED=true bash deploy/production.sh bootstrap
```

脚本生成两个仓库各自的 `.env.production.local` 和后端 `.env.initial-admin.local`，权限均为 `600`。随后创建网络、执行迁移、调用 `src.cli.create_initial_admin` 并检查全栈。初始密码仅保存在一次性文件中，操作日志只显示其路径。确认管理员可登录并将凭据存入密码管理器后，删除一次性文件。

```bash
rm -f /opt/web/python-web-fastapi/.env.initial-admin.local
```

若首次初始化因镜像、网络或证书失败，修复原因后可复用三份原文件重跑 `bootstrap`。已有管理员的密码不会重置。文件不齐时先找回原文件，已有站点直接走 `update`。两仓运行环境文件应另行加密保管，数据库备份不含这些文件。

## 4. 日常发布

### 4.1 本机检查与推送

在 Windows 后端仓库执行。需要 Git、Windows PowerShell 5.1 或更高版本、Python 3.11+ 和 Docker Compose。前端默认位于同级 `typescript-web-nuxt`，其它目录用 `-FrontendRoot` 指定。

```powershell
Set-Location E:\python_web_fastapi\work
powershell -ExecutionPolicy Bypass -File .\deploy\local-release-check.ps1
```

默认只读本机 Git 和缓存的 `origin/main`，未提交及未跟踪文件会告警。脚本核对两仓、生产密钥边界、Agent 两份 TOML 的发布字段，以及后端、前端、网关各两组 Compose 组合。按需提交本次改动并推送对应仓库的 `main`。然后执行严格预检。

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy\local-release-check.ps1 -StrictClean -WaitCi
```

`-StrictClean` 或 `-WaitCi` 会拒绝未提交及未跟踪文件。`-WaitCi` 在等待前后核对 GitHub 两仓的真实 `main` 和本机 HEAD，检查两次构建分别匹配对应提交，共用默认 900 秒时限。`-CheckCi` 只查询一次，构建尚未完成也返回非零。脚本可使用已登录的 `gh` 或 GitHub REST API。私有仓库需要读取 Contents 和 Actions 的权限，可由 `GITHUB_TOKEN` 或 `GH_TOKEN` 提供。

### 4.2 服务器更新

**优先复制严格预检成功后输出的整条 SSH 端命令**。`update` 后附带后端、前端两个 SHA，服务器会在拉取镜像和切换前核对。若 `main` 已前移，重新预检。直接运行下列简写会选择服务器这次 fetch 看到的两个最新 `main`。

```bash
cd /opt/web/python-web-fastapi && bash deploy/production.sh update
```

1. 先取得排他锁，再创建操作日志。检查运行文件、空间、两仓工作区和快进条件。预先拉取两份精确提交镜像，解析并固定 Digest。
2. 对运行中的 PostgreSQL 执行 `pg_dump -Fc`，以 `pg_restore --list` 读取目录，记录摘要、Alembic 版本和现有应用镜像。存在 Caddy 证书卷时也归档并核对目录。数据库不可用或归档失败时停止。
3. 两仓快进到本次选定的提交，重入新版脚本。合并 Compose 配置、验证 Caddyfile 后启动后端，等待迁移成功再启动 app 和 worker，随后部署前端和网关。
4. 七个常驻服务全部 healthy、本次迁移以 0 退出，且 `/health/live`、`/health/ready`、`/` 都直接返回 HTTP 2xx 后，脚本再核对三个应用容器的实际镜像引用与目标 Digest，全部一致才登记发布。默认域名通过本机回环地址访问 Caddy 并校验证书。公网 DNS、CDN、防火墙和登录链路需要从外部确认。

首次升级旧站点时保留原 RabbitMQ 容器。脚本会读取其主机名并写入后端 `RABBITMQ_HOSTNAME`，避免节点目录改变。如果只剩数据卷，应先根据原节点记录恢复主机名。Caddyfile 内容摘要保存在容器标签里，首次引入标签或内容变化时 Compose 会重建网关，现有 WebSocket 可能断开。

### 4.3 查看结果与断线续查

```bash
cd /opt/web/python-web-fastapi
bash deploy/production.sh deploy-log
bash deploy/production.sh status
```

发布会忽略 SIGHUP 并将输出保存在 `/var/backups/fastapi-web/logs/`。重连后可执行 `bash deploy/production.sh deploy-log --follow`，看到 `DEPLOY_EXIT_CODE` 后按 Ctrl+C 结束跟随。退出码 0 表示该次命令完成。没有结束标记时核对锁、日志和容器，主机重启或进程被强制终止仍可能中断发布。

`status` 显示 Git 提交、容器镜像、台账、最近备份、健康表和资源信息。容器缺失、不健康或网关探测失败会返回非零。Git 快进、数据库迁移和容器切换分步完成，失败时可能只完成前几步。确认当前运行镜像与台账后再行动。

## 5. 应用回滚和数据库恢复

### 5.1 应用回滚

```bash
bash deploy/production.sh releases
```

`current` 是最后一次验收通过的版本，`previous` 是上一个不同的镜像组合。重复部署相同 Digest 不会覆盖 `previous`。台账位于 `/var/backups/fastapi-web/releases/`。较早镜像缺少 OCI 提交标签时，提交显示为 `unknown`，仍可按 Digest 识别。

根据文首表格选择 `rollback current` 或 `rollback`，也可指定 `releases` 输出的 `release-<timestamp>`。第一次发布可能没有 `previous`。若旧版尚未建立台账，可检查更新前备份的 `.metadata` 是否有两个有效 Digest。

回滚仅适用于已确认兼容的数据库。脚本按镜像 Digest 切换 app、worker 和前端，跳过旧镜像的迁移命令，复用当前 Git 工作区、Compose、环境文件与网关配置。回滚也需要通过七服务和网关检查。缓存齐全时无需重新拉取应用镜像，耗时取决于容器启动和健康检查。后续 `stop` / `start` 沿用已有应用容器。

### 5.2 数据库恢复

**恢复会覆盖备份时点之后的数据。** 先确认恢复点、业务停写窗口、磁盘余量、镜像可用性和可接受的数据损失。台账里的 `pre_update_backup` 来自该次更新**之前**。恢复目标以备份自己的 `.metadata` 为准，不能用台账相邻关系猜测。

```bash
cd /opt/web/python-web-fastapi
ls -1t /var/backups/fastapi-web/*.dump
read -r -p '选择要恢复的 dump 绝对路径: ' dump
cat "$dump.metadata"
```

核对 `backend_image`、`frontend_image` 和 `alembic_version`。仅使用可信来源的文件。旧备份若缺少镜像 Digest，应先在 `releases` 中确定兼容的记录。确认后单独执行恢复。

```bash
bash deploy/production.sh restore "$dump" --yes
```

脚本要求同名 `.sha256`，直接核对指定 dump 的内容，再读取归档目录并完整解码。停掉网关、前端和写入服务后另存 `pre-restore-*.dump`，终止目标库残余连接，执行 `pg_restore --clean --if-exists --exit-on-error --single-transaction`。任一步失败先查 `deploy-log`。停写之后服务保持停止，便于核对恢复结果。

恢复成功、元数据有匹配的 Digest 时，用脚本打印的命令恢复应用并巡检。

```bash
bash deploy/production.sh rollback "$dump.metadata"
bash deploy/production.sh status
```

该操作只恢复 PostgreSQL 归档中的对象。库中仅存在于新版本的对象、Redis 缓存、RabbitMQ 队列和证书卷需要单独核对。重新放流前应确认未消费任务与恢复时点一致。需要撤销本次恢复时，先核对日志里的 `pre-restore` 路径和元数据，再按同一流程处理。

## 6. 日常运维与空间管理

在后端仓库使用 `bash deploy/production.sh <命令>`。完整参数见 `help`。

| 命令 | 用途 |
| --- | --- |
| `doctor` / `config` | 检查依赖、空间、文件权限、网络和 Caddyfile / 仅检查部署配置 |
| `deploy` | 部署已检出的提交，也可显式传入 `BACKEND_IMAGE` 与 `FRONTEND_IMAGE`。会执行迁移，已有生产数据库卷时先做备份 |
| `reload-caddy` | 校验后强制重建网关，重新绑定当前文件并等待就绪 |
| `logs [组]` / `follow <组>` | 查看最近 200 行或跟踪一个服务组，组名为 `backend`、`frontend` 或 `caddy` |
| `stop` / `start` | 保留数据卷停机，按原容器启动且不发起迁移 |
| `backup [目录]` | 创建数据库备份和现有证书卷归档。自选目录由操作者管理保留周期 |
| `prune` | 只回收两个项目仓库中未受保护的旧提交标签，并轮转本项目备份和日志 |

手动备份使用 `bash deploy/production.sh backup`。空间不足时按需运行 `bash deploy/production.sh prune`。

默认根目录为 `/var/backups/fastapi-web`。如改用 `PRODUCTION_BACKUP_ROOT`，所有运维命令和定时任务都应使用同一路径。`PRODUCTION_BACKUP_KEEP_COUNT` 默认保留最近 10 套常规备份，`prune` 对恢复前备份单独保留 10 套。`PRODUCTION_RELEASE_KEEP_COUNT` 默认保留 20 条历史记录和 20 份操作日志，另保护 current 和 previous 台账。备份会独立轮转，历史台账中的路径可能已过期。

`prune` 保护运行中及已停止容器使用的镜像、current 和 previous 引用的镜像。它不会清理其他项目的容器、主机全局构建缓存或数据卷。若仍空间不足，使用 `df -h` 和 `docker system df` 定位占用。`PRODUCTION_MIN_FREE_DISK_MIB` 默认要求 Docker 数据目录与备份目录各有 2,048 MiB 可用，大库恢复还需要额外预留数据库和 WAL 空间。

可选的低峰备份任务使用同一部署账号的 crontab，保留失败输出并定期检查最近备份时间。

```cron
30 3 * * * cd /opt/web/python-web-fastapi && bash deploy/production.sh backup
```

定期将 dump、摘要、元数据、证书归档和发布台账加密复制到异机。证书卷含私钥。生产环境禁止用 `docker compose down -v`、`docker volume prune`、`docker system prune --volumes`、`up --build`、`git reset --hard` 或强推处理更新故障。

## 7. Codex Remote 发布门禁

正式对外通道要求 **Authenticode 签名、TUF 发布元数据** 和公共发布仓库的发布审批。具体要求见 [Windows Codex Remote Agent 正式发布](project_manual/04_infrastructure/codex_agent_production_release.md)。

内部体验通道 `agent_release_distribution_mode = "internal"` 关闭自动更新。先按第 4 节发布兼容的服务端与前端，再按内部发布流程构建 MSI、`internal-release.json` 和 `SHA256SUMS.json`，公开对应版本的 GitHub Release 并复核下载摘要。随后在后端仓库同步同一份清单。

```powershell
$version = Read-Host '已发布的内部版本号，不带 v'
.venv\Scripts\python.exe -m src.cli.sync_codex_agent_internal_release_metadata `
  --manifest "../codex-remote-agent-releases/releases/$version/internal-release.json" `
  --config config/runtime/codex_control_runtime/codex_control_runtime_base.toml `
  --config config/runtime/codex_control_runtime/codex_control_runtime_production.toml
```

提交并推送元数据后重新执行第 4 节。登录后核对网站 `/api/codex/agent-release/current` 的版本、模式与摘要，以及下载页和设备连接。

## 8. 故障定位

| 现象 | 操作 |
| --- | --- |
| `manifest unknown` 或 GHCR 502 | 本机执行 `local-release-check.ps1 -CheckCi` 检查构建，再检查服务器 GHCR 登录和网络。拉取失败时先核对原服务是否仍正常 |
| `Another production operation` | 已有发布、备份或维护任务占锁。结合 `status` 与 `deploy-log` 判断，手动备份和停机不更新发布日志 |
| 迁移失败或就绪超时 | 检查 `logs backend`、`logs frontend`、`logs caddy` 和台账。按第 5 节判断能否只回滚应用 |
| 修改 Caddyfile 后入口异常 | 核对站点地址与挂载文件，修复后使用 `reload-caddy`。应用回滚不会撤销网关配置 |
| 找不到管理员一次性文件 | 已完成初始化的站点使用既有凭据。初始化中断时恢复原文件，切勿重新生成整套密钥 |

## 9. 维护范围

变更部署方式时，同步核对两仓镜像工作流、Compose 文件、Dockerfile 和环境示例。涉及启动参数、检查或备份时，核对 `deploy/production.sh`、`deploy/prepare-production-env.sh`、`deploy/local-release-check.ps1`、`deploy/caddy/` 和 `noxfile.py` 的相关入口。当前流程以本页为准，[更新速查](docker更新.md) 与项目手册只保留必要入口。
