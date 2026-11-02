# Codex CLI 0.166.0 / Agent 0.1.48 完整上线命令

适用日期：2026-11-02。本文提供命令，未执行提交、推送、部署、覆盖安装或公开发布。线上由用户操作；未使用 skill。

依据：[生产运维指南](E:/python_web_fastapi/work/docs/生产环境Docker一键部署与长期运维指南.md)、[既有连接发布命令](E:/python_web_fastapi/work/docs/project_manual/04_infrastructure/codex_connection_release_commands.md)、[内部 Agent 发布手册](E:/python_web_fastapi/work/docs/project_manual/04_infrastructure/codex_agent_production_release.md)，并核对当前 `deploy/production.sh`、`deploy/run-production-ip.sh` 和元数据同步 CLI。

采用现有生产路径：GitHub Actions 构建 GHCR 镜像，服务器按 Digest 拉取部署。`docs/docker更新.md` 中本地 `--build` 示例不作为本次生产操作入口。已有环境不执行 bootstrap，不重新生成密钥，不卸载已绑定 Agent。

顺序：提交兼容代码 → 等待两个精确 SHA 镜像 → 第一轮服务器更新 → 小范围覆盖安装及业务确认 → 发布内部 MSI → 同步下载元数据并提交 → 等待后端新镜像 → 第二轮服务器更新 → 核对下载 API。

## 1. 本机准备：同一个 PowerShell 7.4+ 会话

若没有 `gh`，先 `winget install --id GitHub.cli --exact --source winget`，然后重新开 PowerShell。已安装直接继续。

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$BackendRoot = 'E:\python_web_fastapi\work'
$FrontendRoot = 'E:\python_web_fastapi\typescript-web-nuxt'
$ReleaseRoot = 'E:\python_web_fastapi\codex-remote-agent-releases'
$BackendRepo = '1nuo123/python-web-fastapi'
$FrontendRepo = '1nuo123/typescript-web-nuxt'
$ReleaseRepo = '1nuo123/codex-remote-agent-releases'
$ReleaseVersion = '0.1.48'
$ReleaseDirectory = Join-Path $ReleaseRoot "releases/$ReleaseVersion"
$Python = Join-Path $BackendRoot '.venv/Scripts/python.exe'
$ExpectedMsiSha256 = '790324b343a0b9694d143cd13f42478f958947699fb43b903f3d0b49b48d6aaa'
gh auth status
# 仅当尚未登录时：gh auth login --hostname github.com --git-protocol https --web

function Wait-ProductionImage([string]$Repository, [string]$Revision) {
    $RunId = ''
    for ($Attempt = 0; $Attempt -lt 30; $Attempt++) {
        $RunId = gh run list --repo $Repository --workflow production-image.yml --branch main --commit $Revision --limit 1 --json databaseId --jq '.[0].databaseId'
        if ($RunId -and $RunId -ne 'null') { break }
        Start-Sleep -Seconds 2
    }
    if (-not $RunId -or $RunId -eq 'null') { throw "未找到 $Repository 的 $Revision 镜像构建。" }
    gh run watch $RunId --repo $Repository --exit-status
}
```

后续若重新开本机终端，重新执行本节变量和函数定义。已完成提交/发布的步骤不要重复创建；先核对原提交、原 tag 和资产摘要后从后续步骤继续。

## 2. 精确提交后端与前端；保留无关工作区修改

当前两个源码仓库均为 main。存在无关文档归档/删除，不使用 `git add .`、`git add -A`、reset 或 force push。下面仅暂存本轮文件；若某文件后来又混入其他工作，先审查对应 diff 再提交。

```powershell
Set-Location $BackendRoot
if ((git branch --show-current).Trim() -ne 'main') { throw '后端分支不是 main。' }
if (@(git diff --cached --name-only).Count -gt 0) { throw '后端已有暂存内容，请先核对归属。' }
git fetch origin main
git merge-base --is-ancestor origin/main HEAD

$BackendFiles = @(
    '.github/workflows/codex-agent-publish.yml'
    'docs/project_manual/04_infrastructure/codex_agent_production_release.md'
    'docs/project_manual/04_infrastructure/codex_host_agent.md'
    'protocol/codex_app_server/README.md'
    'protocol/codex_app_server/THIRD_PARTY_NOTICES.md'
    'protocol/codex_app_server/LICENSE-Codex-0.166.0.txt'
    'protocol/codex_app_server/release.json'
    'protocol/codex_app_server/0.166.0'
    'scripts/codex/acceptance/approval_matrix.py'
    'scripts/codex/acceptance/cli_compatibility.py'
    'scripts/codex/acceptance/cli_history.py'
    'scripts/codex/acceptance/windows_connection.py'
    'scripts/codex/build_development_agent_installer.ps1'
    'scripts/codex/build_internal_production_agent_installer.ps1'
    'scripts/codex/generate_app_server_schema.py'
    'scripts/codex/setup_local_agent.ps1'
    'scripts/codex/verify_compatibility_release.py'
    'src/api/endpoint_codex_agent/route_codex_agent_connect.py'
    'src/application/codex/codex_protocol_mapper.py'
    'src/application/codex/sync_agent_state_usecase.py'
    'src/cli/build_codex_agent_bootstrap.py'
    'src/cli/probe_codex_app_server.py'
    'src/core/codex_contract/app_server_jsonrpc_contract.py'
    'src/core/codex_contract/app_server_schema_manifest_contract.py'
    'src/domain/codex/codex_compatibility_policy.py'
    'src/infrastructure/codex/codex_agent_gateway.py'
    'src/infrastructure/codex_agent/agent_bounded_history_reader.py'
    'src/infrastructure/codex_agent/agent_command_executor.py'
    'src/infrastructure/codex_agent/agent_content_query_handler.py'
    'src/infrastructure/codex_agent/agent_control_channel.py'
    'src/infrastructure/codex_agent/agent_doctor.py'
    'src/infrastructure/codex_agent/agent_workspace_configuration.py'
    'src/infrastructure/codex_agent/app_server_jsonrpc_client.py'
    'src/infrastructure/codex_agent/app_server_manifest_registry.py'
    'src/infrastructure/codex_agent/app_server_process_supervisor.py'
    'src/infrastructure/codex_agent/app_server_protocol_adapter.py'
    'artifacts/codex-connection/upgrade-0.166.0'
)
git add -- @BackendFiles
foreach ($CliVersion in @('0.145.0', '0.162.0', '0.163.0', '0.166.0')) {
    git add -- "artifacts/codex-connection/cli-$CliVersion.json" "artifacts/codex-connection/approvals-$CliVersion.json" "artifacts/codex-connection/approvals-extra-$CliVersion.json"
}
# 只读取已有证据的发布门，不重新运行真实 CLI/审批或单元测试。
& $Python -m scripts.codex.verify_compatibility_release
git diff --cached --stat
git commit -m 'feat(codex): support reviewed CLI 0.166.0 and unify compatibility'
$BackendSha = (git rev-parse HEAD).Trim()
git push origin main

Set-Location $FrontendRoot
if ((git branch --show-current).Trim() -ne 'main') { throw '前端分支不是 main。' }
if (@(git diff --cached --name-only).Count -gt 0) { throw '前端已有暂存内容，请先核对归属。' }
git fetch origin main
git merge-base --is-ancestor origin/main HEAD
git add -- app/composables/useCodexEnrollment.ts app/pages/codex/settings/index.vue app/utils/codex-realtime-write-guard.ts app/utils/codex-host-compatibility.ts
git diff --cached --stat
git commit -m 'fix(codex): show shared host compatibility reasons'
$FrontendSha = (git rev-parse HEAD).Trim()
git push origin main

Wait-ProductionImage $BackendRepo $BackendSha
Wait-ProductionImage $FrontendRepo $FrontendSha
Write-Host "Backend SHA: $BackendSha"
Write-Host "Frontend SHA: $FrontendSha"
```

若 ancestry 检查、提交钩子或 CI 失败，在该阶段处理原因；不能把旧的绿色运行当成本次精确 SHA 的镜像。未迁移的旧 supervisor 单元夹具不代表通过，也不要为了过旧断言回退实现。部署期间不再推进两个 main，以免 update 拉到另一个提交。

## 3. 登录服务器与第一次更新：服务器 Bash

本机 PowerShell：

```powershell
$DeployHost = Read-Host '实际 SSH 地址或 IP'
$DeployUser = Read-Host 'SSH 用户名'
$DeployKey = Join-Path $env:USERPROFILE '.ssh/aliyun_fastapi'
ssh -i $DeployKey "$DeployUser@$DeployHost"
```

以下均在服务器 Bash 执行。路径采用现有运维文档；实际路径不同须替换两处根目录。保留现有 `.env.production.local` 和 resource profile。

若服务器尚未登录 GHCR，先执行一次；已可 pull 时跳过：

```bash
read -r -p 'GHCR username: ' ghcr_user
read -r -s -p 'GHCR read-only token: ' ghcr_token
printf '\n'
printf '%s' "$ghcr_token" | docker login ghcr.io --username "$ghcr_user" --password-stdin
unset ghcr_token
```

更新前记录实际旧镜像，用于后面的组合回滚；记录放在 Git 仓库外，不影响 update 的干净工作区要求。

```bash
set -euo pipefail
cd /opt/web/python-web-fastapi
export PRODUCTION_FRONTEND_ROOT=/opt/web/typescript-web-nuxt
export COMPOSE_PROFILES=task-worker
unset BACKEND_IMAGE FRONTEND_IMAGE

bash deploy/production.sh doctor
read -r -p '本机输出的 Backend SHA: ' expected_backend_sha
read -r -p '本机输出的 Frontend SHA: ' expected_frontend_sha
git fetch origin main
git -C "$PRODUCTION_FRONTEND_ROOT" fetch origin main
test "$(git rev-parse origin/main)" = "$expected_backend_sha"
test "$(git -C "$PRODUCTION_FRONTEND_ROOT" rev-parse origin/main)" = "$expected_frontend_sha"

ops_dir="$HOME/codex-release-0.1.48-$(date +%Y%m%d-%H%M%S)"
install -d -m 700 "$ops_dir"
old_backend_image="$(docker inspect fastapi-web-production-app-1 --format '{{.Config.Image}}')"
old_frontend_image="$(docker inspect typescript-web-production-frontend-1 --format '{{.Config.Image}}')"
case "$old_backend_image" in *@sha256:*) ;; *) echo '旧后端不是 Digest 引用，请先记录已知正常 Digest'; exit 1;; esac
case "$old_frontend_image" in *@sha256:*) ;; *) echo '旧前端不是 Digest 引用，请先记录已知正常 Digest'; exit 1;; esac
printf 'BACKEND_IMAGE=%q\nFRONTEND_IMAGE=%q\n' "$old_backend_image" "$old_frontend_image" > "$ops_dir/rollback-images.env"
chmod 600 "$ops_dir/rollback-images.env"

deploy_log="$ops_dir/deploy-control-plane.log"
nohup bash -c '
  set -uo pipefail
  result=0
  bash deploy/production.sh update || result=$?
  if [ "$result" -eq 0 ]; then bash deploy/production.sh status || result=$?; fi
  if [ "$result" -eq 0 ]; then curl --fail --silent --show-error https://nuotop.xyz/health/ready || result=$?; fi
  printf "\nDEPLOY_EXIT_CODE=%s\n" "$result"
  exit "$result"
' >"$deploy_log" 2>&1 < /dev/null &
printf 'OPS_DIRECTORY=%s\nDEPLOY_LOG=%s\n' "$ops_dir" "$deploy_log"
tail -f "$deploy_log"
```

`update` 自动检查两个目标 CI 镜像、备份 PostgreSQL、fast-forward 两仓、按 Digest 启动 migration/app/task-worker/frontend/Caddy。看到 `DEPLOY_EXIT_CODE=0` 后按 Ctrl+C 退出日志跟随。

SSH 中断后仅重新连接并查看刚才打印的日志路径，不能直接重复启动 update。服务器若有未提交或未跟踪文件，update 会拒绝；先审查归属，不 reset 或盲目 stash。

## 4. 确认实际加载：服务器 Bash

```bash
cd /opt/web/python-web-fastapi
export PRODUCTION_FRONTEND_ROOT=/opt/web/typescript-web-nuxt
export COMPOSE_PROFILES=task-worker
bash deploy/production.sh status
git rev-parse HEAD
git -C "$PRODUCTION_FRONTEND_ROOT" rev-parse HEAD
curl --fail --silent --show-error https://nuotop.xyz/health/live
curl --fail --silent --show-error https://nuotop.xyz/health/ready
docker inspect fastapi-web-production-app-1 --format '{{.Config.Image}}'
docker inspect typescript-web-production-frontend-1 --format '{{.Config.Image}}'
docker inspect fastapi-web-production-migration-1 --format 'status={{.State.Status}} exit={{.State.ExitCode}}'

docker exec -i fastapi-web-production-app-1 python - <<'PY'
import json
from src.infrastructure.codex_agent.app_server_manifest_registry import AppServerManifestRegistry
r = AppServerManifestRegistry()
approved = sorted(m.header.codex_version for m in r.load_manifests() if m.header.review_status.value == 'approved')
recommended = r.recommended_manifest().header.codex_version
print(json.dumps({'approved_versions': approved, 'recommended_cli': recommended}))
if recommended != '0.166.0' or not {'0.145.0', '0.162.0', '0.163.0', '0.166.0'}.issubset(approved):
    raise SystemExit('运行容器未加载本轮档案')
PY
```

核对两个 HEAD 等于本机提交；app/task-worker/frontend/Caddy 为 healthy，migration 成功退出。容器内 Registry 输出证明控制面加载档案，不能替代后续 Agent 实际 CLI 观测或业务执行。

## 5. 小范围覆盖升级：本机 PowerShell，使用原绑定用户

先确保活动任务已正常结束，再运行本节。新包已经构建和验收，不重建 0.1.48，不运行 setup，不先卸载。使用当前绑定用户会话；不要切换成另一位管理员账号。

```powershell
Set-Location $BackendRoot
$Msi = Join-Path $ReleaseDirectory 'CodexRemoteAgent.msi'
$ActualMsiSha256 = (Get-FileHash -LiteralPath $Msi -Algorithm SHA256).Hash.ToLowerInvariant()
if ($ActualMsiSha256 -ne $ExpectedMsiSha256) { throw '安装包不是已验收产物。' }
$AgentRoot = Join-Path $env:LOCALAPPDATA 'CodexRemoteAgent'
$AgentConfig = Join-Path $AgentRoot 'agent.toml'
if (-not (Test-Path -LiteralPath $AgentConfig)) { throw '没有现有绑定配置，本节只适用于覆盖升级。' }

@'
import os
from pathlib import Path
from src.infrastructure.codex_agent.windows_agent_task import WindowsAgentTaskController
p = Path(os.environ['LOCALAPPDATA']) / 'CodexRemoteAgent' / 'agent.toml'
print(WindowsAgentTaskController(config_path=p).stop())
'@ | & $Python -

$ConfigHashBefore = (Get-FileHash -LiteralPath $AgentConfig -Algorithm SHA256).Hash
$KeyHashesBefore = @{}
Get-ChildItem -LiteralPath (Join-Path $AgentRoot 'keys') -Recurse -File | ForEach-Object {
    $KeyHashesBefore[$_.FullName] = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash
}
$BackupParent = Join-Path $env:LOCALAPPDATA 'CodexRemoteAgentBackups'
New-Item -ItemType Directory -Path $BackupParent -Force | Out-Null
$CurrentSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
icacls.exe $BackupParent /inheritance:r /grant:r "*${CurrentSid}:(OI)(CI)F" '*S-1-5-18:(OI)(CI)F' | Out-Null
$BackupRoot = Join-Path $BackupParent ('before-0.1.48-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
Copy-Item -LiteralPath $AgentRoot -Destination $BackupRoot -Recurse
Write-Host "已停止 Agent 并保存同用户备份：$BackupRoot"

$InstallLog = Join-Path $BackupRoot 'upgrade-0.1.48.log'
$InstallArguments = '/i "' + $Msi + '" /qb /norestart /L*v "' + $InstallLog + '"'
$Installer = Start-Process msiexec.exe -ArgumentList $InstallArguments -WindowStyle Hidden -Wait -PassThru
if ($Installer.ExitCode -notin @(0, 3010)) { throw "覆盖安装失败：$($Installer.ExitCode)，查看 $InstallLog；不要卸载重装。" }
if ((Get-FileHash -LiteralPath $AgentConfig -Algorithm SHA256).Hash -ne $ConfigHashBefore) { throw '原配置字节发生变化，先核对备份和实际配置，不重绑。' }
foreach ($Path in $KeyHashesBefore.Keys) {
    if ((Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash -ne $KeyHashesBefore[$Path]) { throw '原设备密钥发生变化，先核对。' }
}
$InstalledExe = Join-Path $AgentRoot 'codex-remote-agent.exe'
if ((Get-Item -LiteralPath $InstalledExe).VersionInfo.FileVersion -ne '0.1.48.0') { throw '实际安装 EXE 不是 0.1.48.0。' }

@'
import os
from pathlib import Path
from src.infrastructure.codex_agent.windows_agent_task import WindowsAgentTaskController
p = Path(os.environ['LOCALAPPDATA']) / 'CodexRemoteAgent' / 'agent.toml'
print(WindowsAgentTaskController(config_path=p).start())
'@ | & $Python -

& $InstalledExe --config $AgentConfig doctor
Get-Content -LiteralPath (Join-Path $AgentRoot 'runtime-status.json')
```

`3010` 表示 Windows 要求后续重启；先记录该事实，不自动重启机器。配置、密钥摘要保留不证明全部任务数据都可消费，还需在正常产品入口确认原 host、工作区和旧历史仍在、CLI 实际版本为 0.166.0、schema 为已审核档案，并完成发送/输出/终态/历史及一次现有审批流程。Doctor 或 online 单独不算业务通过。若权限变化或断连导致结果不明，先查原 operation，不换身份重发。

## 6. 提交发行仓库并公开三个不可变资产：本机 PowerShell

只有上一节真实业务确认后才继续。构建清单的 source_dirty=true 是原始事实，提交代码后也不能改成 false 或替换 source_revision。

```powershell
$Manifest = Get-Content -LiteralPath "$ReleaseDirectory/internal-release.json" -Raw | ConvertFrom-Json
$Sums = Get-Content -LiteralPath "$ReleaseDirectory/SHA256SUMS.json" -Raw | ConvertFrom-Json
if ($Manifest.detail.version -ne '0.1.48' -or $Manifest.detail.automatic_updates_enabled) { throw '发行版本或内部通道不一致。' }
if ($Manifest.detail.artifact_sha256 -ne $ExpectedMsiSha256 -or $Sums.'CodexRemoteAgent.msi' -ne $ExpectedMsiSha256) { throw '清单 MSI 摘要不一致。' }
if ((Get-FileHash -LiteralPath "$ReleaseDirectory/CodexRemoteAgent.msi" -Algorithm SHA256).Hash.ToLowerInvariant() -ne $ExpectedMsiSha256) { throw 'MSI 已变化。' }
if ((Get-FileHash -LiteralPath "$ReleaseDirectory/internal-release.json" -Algorithm SHA256).Hash.ToLowerInvariant() -ne $Sums.'internal-release.json') { throw '清单自身摘要不一致。' }
if ((git -C $ReleaseRoot branch --show-current).Trim() -ne 'master') { throw '发行仓库不是 master。' }
if (@(git -C $ReleaseRoot diff --cached --name-only).Count -gt 0) { throw '发行仓库已有暂存内容，请先核对。' }
git -C $ReleaseRoot fetch origin master
git -C $ReleaseRoot merge-base --is-ancestor origin/master HEAD
git -C $ReleaseRoot add -- releases/0.1.48/CodexRemoteAgent.msi releases/0.1.48/internal-release.json releases/0.1.48/SHA256SUMS.json releases/0.1.48/build-evidence.json releases/0.1.48/source-files.sha256.json
git -C $ReleaseRoot diff --cached --stat
git -C $ReleaseRoot commit -m 'release: internal Codex Remote Agent 0.1.48'
git -C $ReleaseRoot push origin master
$ReleaseCommit = (git -C $ReleaseRoot rev-parse HEAD).Trim()

$ExistingRelease = gh release list --repo $ReleaseRepo --limit 100 --json tagName --jq '.[] | select(.tagName == "v0.1.48") | .tagName'
if ($ExistingRelease) { throw 'v0.1.48 已存在：核对原 tag 和资产后继续，不覆盖或重复创建。' }
$ReleaseNotes = Join-Path $env:TEMP 'codex-agent-0.1.48-notes.md'
@'
Codex Remote Agent 0.1.48 内部体验包。

新增审核支持 Codex CLI 0.166.0，保留 0.145.0、0.162.0、0.163.0。
统一兼容诊断、产品历史分页及发行推荐入口；已有设备使用覆盖升级保留绑定。
本包未签名，不启用自动更新。生产覆盖升级和业务确认由发布者完成。
'@ | Set-Content -LiteralPath $ReleaseNotes -Encoding utf8
gh release create v0.1.48 --repo $ReleaseRepo --target $ReleaseCommit --title 'Codex Remote Agent 0.1.48（内部体验）' --notes-file $ReleaseNotes --draft --prerelease "$ReleaseDirectory/CodexRemoteAgent.msi" "$ReleaseDirectory/internal-release.json" "$ReleaseDirectory/SHA256SUMS.json"
gh release view v0.1.48 --repo $ReleaseRepo
```

核对草稿是本次三个附件且摘要一致后公开：

```powershell
gh release edit v0.1.48 --repo $ReleaseRepo --draft=false --prerelease --latest=false
$PublicCheckDirectory = Join-Path $env:TEMP ('codex-agent-0.1.48-download-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
New-Item -ItemType Directory -Path $PublicCheckDirectory | Out-Null
$PublicMsi = Join-Path $PublicCheckDirectory 'CodexRemoteAgent.msi'
Invoke-WebRequest -Uri $Manifest.detail.download_url -OutFile $PublicMsi
if ((Get-FileHash -LiteralPath $PublicMsi -Algorithm SHA256).Hash.ToLowerInvariant() -ne $ExpectedMsiSha256) { throw '公开下载文件与已验收 MSI 不一致，不能同步下载清单。' }
```

## 7. 同步下载清单、提交并等待后端镜像：本机 PowerShell

此时公开资产已可匿名下载。使用正常同步入口，不用 `--local-installer` 代替公开下载核对；最低安全版本保留当前 0.1.31。

```powershell
Set-Location $BackendRoot
if (@(git diff --cached --name-only).Count -gt 0) { throw '后端已有暂存内容，请先核对。' }
& $Python -m src.cli.sync_codex_agent_internal_release_metadata --manifest "$ReleaseDirectory/internal-release.json" --config config/runtime/codex_control_runtime/codex_control_runtime_base.toml --config config/runtime/codex_control_runtime/codex_control_runtime_production.toml --minimum-security-version 0.1.31
git diff -- config/runtime/codex_control_runtime/codex_control_runtime_base.toml config/runtime/codex_control_runtime/codex_control_runtime_production.toml
git add -- config/runtime/codex_control_runtime/codex_control_runtime_base.toml config/runtime/codex_control_runtime/codex_control_runtime_production.toml
git commit -m 'release(codex): publish internal Agent 0.1.48 download metadata'
$MetadataBackendSha = (git rev-parse HEAD).Trim()
git push origin main
Wait-ProductionImage $BackendRepo $MetadataBackendSha
Write-Host "Metadata backend SHA: $MetadataBackendSha"
Write-Host "Frontend SHA remains: $FrontendSha"
```

## 8. 第二轮服务器更新与最终下载 API 核对：服务器 Bash

仍由 update 自动备份并部署当前两个 main，不在服务器手改 TOML。若是重新连接，恢复步骤 3 打印的 ops_dir 路径。

```bash
set -euo pipefail
cd /opt/web/python-web-fastapi
export PRODUCTION_FRONTEND_ROOT=/opt/web/typescript-web-nuxt
export COMPOSE_PROFILES=task-worker
unset BACKEND_IMAGE FRONTEND_IMAGE
read -r -p '本机输出的 Metadata backend SHA: ' expected_backend_sha
read -r -p '本机输出的 Frontend SHA: ' expected_frontend_sha
git fetch origin main
git -C "$PRODUCTION_FRONTEND_ROOT" fetch origin main
test "$(git rev-parse origin/main)" = "$expected_backend_sha"
test "$(git -C "$PRODUCTION_FRONTEND_ROOT" rev-parse origin/main)" = "$expected_frontend_sha"
read -r -p '步骤 3 输出的 OPS_DIRECTORY 完整路径: ' ops_dir
test -d "$ops_dir"
deploy_log="$ops_dir/deploy-download-metadata-$(date +%Y%m%d-%H%M%S).log"
nohup bash -c '
  set -uo pipefail
  result=0
  bash deploy/production.sh update || result=$?
  if [ "$result" -eq 0 ]; then bash deploy/production.sh status || result=$?; fi
  if [ "$result" -eq 0 ]; then curl --fail --silent --show-error https://nuotop.xyz/health/ready || result=$?; fi
  printf "\nDEPLOY_EXIT_CODE=%s\n" "$result"
  exit "$result"
' >"$deploy_log" 2>&1 < /dev/null &
printf 'DEPLOY_LOG=%s\n' "$deploy_log"
tail -f "$deploy_log"
```

看到 `DEPLOY_EXIT_CODE=0` 后退出日志跟随，核对：

```bash
bash deploy/production.sh status
read -r -s -p '当前已登录账号的有效 access token: ' access_token
printf '\n'
printf 'header = "Authorization: Bearer %s"\n' "$access_token" | curl --config - --fail --silent --show-error https://nuotop.xyz/codex/agent-release/current
unset access_token
```

下载 API 要求登录，不能用匿名 curl 的 401 判断部署失败；上述 token 从当前已登录会话取得，通过 stdin 传给 curl，不写入命令行历史或参数。也可直接从已登录的正常下载页核对。响应 data 中应为 `detail.version=0.1.48`、`detail.distribution_mode=internal`、`detail.artifact_sha256=790324b343a0b9694d143cd13f42478f958947699fb43b903f3d0b49b48d6aaa`，URL 必须指向 `v0.1.48` 不可变资产。保持现有 Codex 功能开关；若原环境确实关闭，按既有 `.env.production.local` 规范启用后重建该容器配置，不重新构建镜像。确认原设备连接、正常任务和下载页消费一致后才算生产闭环完成。

## 9. 故障定位与控制面回滚：服务器 Bash

日志定位：

```bash
cd /opt/web/python-web-fastapi
export PRODUCTION_FRONTEND_ROOT=/opt/web/typescript-web-nuxt
export COMPOSE_PROFILES=task-worker
bash deploy/production.sh logs backend
bash deploy/production.sh logs frontend
bash deploy/production.sh logs caddy
df -h /
docker system df
```

回滚用步骤 3 记录的已知正常 Digest；若有外部自动部署先暂停它。下面不回退 Git、不删除业务卷。后台部署若仍在运行，先核对其状态并结束该次部署，不能并发启动回滚。

```bash
set -euo pipefail
cd /opt/web/python-web-fastapi
export PRODUCTION_FRONTEND_ROOT=/opt/web/typescript-web-nuxt
export COMPOSE_PROFILES=task-worker
read -r -p '步骤 3 输出的 OPS_DIRECTORY 完整路径: ' ops_dir
source "$ops_dir/rollback-images.env"
export BACKEND_IMAGE FRONTEND_IMAGE
bash deploy/production.sh deploy
bash deploy/production.sh status
curl --fail --silent --show-error https://nuotop.xyz/health/ready
unset BACKEND_IMAGE FRONTEND_IMAGE
```

本次没有数据库结构改动；仍核对实际部署提交是否混入其它迁移。存在不兼容迁移时不能仅回退镜像，需按既有备份恢复流程处理数据库。

Agent 回滚没有可诚实提供的“安装旧 MSI 一条命令”：原 MSI 拒绝直接降级，普通卸载会清理绑定。旧 Agent 若仍配 CLI166 也可能继续受阻。发生 Agent 故障时先停止该设备执行、保留状态与原操作结果；恢复旧实现要用未占用的更高版本号制作并验收恢复包，同时指定其审核支持的 CLI 路径。现有 Agent0.1.47+CLI0.163 隔离运行证据不能替代已绑定设备回滚验收。

禁止 `down -v`、volume prune、`system prune --volumes`、强制 Git 重置/推送，以及卸载后重绑冒充无损回滚。不要在 SSH 断连或展示超时后盲目重发安装、部署或业务 mutation。
