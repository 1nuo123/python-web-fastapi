# 2026-10-20 安装连接与 CLI 兼容改造发布记录

以下为历史命令。当前 Agent 的构建与发布见 [Windows Codex Remote Agent 正式发布](codex_agent_production_release.md)。

已核对后端和前端均为 `main`，远端分别是 `1nuo123/python-web-fastapi`、`1nuo123/typescript-web-nuxt`。服务器目录采用现有运维指南的 `/opt/web/python-web-fastapi` 和 `/opt/web/typescript-web-nuxt`。SSH 地址和密钥由交互输入提供，不能把 CDN 域名当 SSH 源站。按用户决定，本次手动发布不配置 Azure/TUF。

本次直接发布已完成冻结 EXE、本机卸装及三版本 CLI 验收的 0.1.42 原始产物，不重建同版本。最低安全版本保留当前 0.1.31。内部包仍不启用自动更新，后续手动覆盖安装。24 小时验收仍在运行，未计为通过。

## 1. 本机准备（PowerShell 7.4 或更新版本）

此历史命令单的手工 GitHub Release 步骤使用 `gh`。双仓预检和服务器更新无需安装 `gh`。若需发布安装包，可在安装后重新打开 PowerShell。

```powershell
winget install --id GitHub.cli --exact --source winget
```

后续本机命令在同一个 PowerShell 会话执行：

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$BackendRoot = 'E:\python_web_fastapi\work'
$FrontendRoot = 'E:\python_web_fastapi\typescript-web-nuxt'

gh auth status
# 仅在尚未登录时执行：gh auth login --hostname github.com --git-protocol https --web
```

## 2. 更新两个源码仓库

工作区有大量与本次任务无关的文档归档/删除，下面只提交本次代码、明确文档和发布门需要的九份证据。不要替换成 `git add .` 或 `git add -A`。当前这些代码目录中的改动均已定位为本次改造；如果执行前又产生其他改动，先调整暂存范围。

```powershell
Set-Location $BackendRoot
if ((git branch --show-current) -ne 'main') { throw '后端当前分支不是 main。' }
if (git diff --cached --name-only) { throw '后端已有暂存内容，请先确认其归属。' }
git fetch origin main
git merge-base --is-ancestor origin/main HEAD

git add -- `
  .github/workflows/codex-agent-release.yml `
  .github/workflows/codex-agent-publish.yml `
  config/runtime/codex_control_runtime/codex_control_runtime_base.toml `
  packaging/windows/wix/Product.wxs `
  protocol/codex_app_server/0.162.0 `
  protocol/codex_app_server/0.163.0 `
  scripts/codex/acceptance `
  scripts/codex/verify_compatibility_release.py `
  deploy/production.sh `
  src `
  docs/project_manual/04_infrastructure/codex_agent_production_release.md `
  docs/project_manual/04_infrastructure/codex_connection_release_commands.md `
  docs/archive/2026/2026_10/2026_10_20_Codex安装连接体验与CLI版本兼容改进方案.md

foreach ($CliVersion in @('0.145.0', '0.162.0', '0.163.0')) {
  git add -- "artifacts/codex-connection/cli-$CliVersion.json" `
    "artifacts/codex-connection/approvals-$CliVersion.json" `
    "artifacts/codex-connection/approvals-extra-$CliVersion.json"
}

# 发布证据门：只读核对已完成的真实验收，不运行单元测试。
& .venv/Scripts/python.exe -m scripts.codex.verify_compatibility_release
git diff --cached --stat
git commit -m 'feat(codex): unify connection recovery and verified CLI compatibility'
$BackendSha = (git rev-parse HEAD).Trim()
git push origin main

Set-Location $FrontendRoot
if ((git branch --show-current) -ne 'main') { throw '前端当前分支不是 main。' }
if (git diff --cached --name-only) { throw '前端已有暂存内容，请先确认其归属。' }
git fetch origin main
git merge-base --is-ancestor origin/main HEAD
git add -- `
  app/composables/useCodexRealtime.client.ts `
  app/composables/useCodexEnrollment.ts `
  'app/pages/codex/tasks/[threadId].vue' `
  app/pages/codex/verify-device.vue `
  app/services/api/codex-enrollment.ts `
  app/services/api/codex-realtime.ts `
  app/stores/codex-approvals.ts `
  app/stores/codex-realtime.ts `
  app/stores/codex-session.ts `
  app/types/codex-enrollment.ts `
  app/utils/codex-realtime-write-guard.ts `
  scripts/acceptance
git diff --cached --stat
git commit -m 'feat(codex): unify enrollment and realtime recovery'
$FrontendSha = (git rev-parse HEAD).Trim()
git push origin main

Write-Host "Backend revision: $BackendSha"
Write-Host "Frontend revision: $FrontendSha"
```

如果 ancestry 检查或 push 因远端前进而失败，停在该处处理真实分叉，不 force push，不重置已有文档改动。重新开终端时可分别用 `git -C <仓库目录> rev-parse HEAD` 恢复上述两个 SHA。

## 3. 等待这两个提交的 CI 镜像

推送后在后端仓库执行统一预检，等待两个精确提交对应的镜像。下文的历史版本与文件清单仅适用于当次发布。

```powershell
Set-Location $BackendRoot
powershell -ExecutionPolicy Bypass -File .\deploy\local-release-check.ps1 -StrictClean -WaitCi
```

## 4. 服务器更新与验证

在 Windows PowerShell 输入已有服务器登录信息：

```powershell
$DeployHost = Read-Host '实际服务器 SSH 地址或 IP'
$DeployUser = Read-Host 'SSH 用户名'
$DeployKey = Read-Host '已有 SSH 私钥的绝对路径'
ssh -i $DeployKey "$DeployUser@$DeployHost"
```

以下改在服务器 **Bash** 执行。已有 `.env.production.local` 继续使用，不运行 bootstrap，不重建密钥。若服务器尚未登录 GHCR，先用现有只读 token 登录；已登录可跳过这段：

```bash
read -r -p 'GHCR username: ' ghcr_user
read -r -s -p 'GHCR read-only token: ' ghcr_token
printf '\n'
printf '%s' "$ghcr_token" | docker login ghcr.io --username "$ghcr_user" --password-stdin
unset ghcr_token
```

执行第 3 节打印的整条更新命令。服务器会检查两仓 SHA、预拉镜像、备份并切换。运行结束后执行 `bash deploy/production.sh status` 并核对 Git 提交与运行镜像。若 SSH 中断，重新登录并在后端仓库执行 `bash deploy/production.sh deploy-log --follow`，先查原任务的 `DEPLOY_EXIT_CODE`。

失败定位沿已有入口：

```bash
bash deploy/production.sh logs backend
bash deploy/production.sh logs frontend
bash deploy/production.sh logs caddy
```

部署成功后告诉本任务，继续实际连接和首次任务验收。本机当前 Agent 已进入协议受阻态，可从“Codex Remote Agent 设置”点“重启”；若使用命令，下面调用的也是同一个产品任务控制器：

```powershell
Set-Location 'E:\python_web_fastapi\work'
@'
import os
from pathlib import Path
from src.infrastructure.codex_agent.windows_agent_task import WindowsAgentTaskController
config = Path(os.environ['LOCALAPPDATA']) / 'CodexRemoteAgent' / 'agent.toml'
print(WindowsAgentTaskController(config_path=config).restart())
'@ | .venv/Scripts/python.exe -
Get-Content -LiteralPath "$env:LOCALAPPDATA\CodexRemoteAgent\runtime-status.json"
```

## 5. 历史内部版本与现行发布入口

本页前四节记录 2026-10-20 的部署环境和操作。0.1.42 当时采用手动内部分发，未启用自动更新。当时使用的静态清单同步命令已退役。

当前版本按 [Windows Codex Remote Agent 正式发布](codex_agent_production_release.md) 执行。登录后核对签名目录返回的版本、安装包大小和摘要。覆盖安装后检查原主机、项目、任务输出和刷新历史。服务器回滚见[生产运维指南](../../生产环境Docker一键部署与长期运维指南.md)。

