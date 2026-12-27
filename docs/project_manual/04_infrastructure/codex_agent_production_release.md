# Windows Codex Remote Agent 正式发布

控制面和 Windows Agent 从同一份 `release-catalog.json` 读取版本和下载信息。先部署支持新旧握手的控制面，再分发过渡 MSI。旧版 0.2.0 没有更新源，需要覆盖安装更高版本的 MSI。请保留原安装位置、设备密钥、`agent.toml` 和工作区。

## 1. 配置渠道

在 `config/runtime/codex_control_runtime/` 的对应环境中选择 `agent_release_channel`，并配置 `[runtime.agent_release_catalogs.internal]` 或相应渠道。每个渠道使用自己的目录地址和公钥集。使用 GitHub 的 `releases/latest/download/release-catalog.json` 时，每个仓库只有一个 latest，独立渠道应分仓发布。

- `catalog_url` 设为发布目录的 HTTPS 地址，`refresh_interval_seconds` 控制缓存刷新间隔。
- `trusted_release_public_keys` 把密钥 ID 映射到 32 字节原始 Ed25519 公钥的 Base64。空公钥集关闭下载。首次配置和轮换可走配置热更新。轮换前先让控制面与已安装的 Agent 同时信任新旧公钥。构建时可用 `-AdditionalPublicKeys` 指定公钥映射 JSON。
- 私钥保存在仓库外的本机路径，或手动发布工作流的受保护环境中。服务端和安装包只接收公钥。Authenticode 签名可选。应用层验签不能消除 SmartScreen 提示，内部体验包须保留 Windows 风险提示。
- 生产 Compose 将各渠道最近一次已验证的目录、版本摘要和最高安全下限写入 `agent_release_state` 卷。重建容器时保留此卷。

## 2. 构建与核验

在后端仓库执行以下检查，详见[协议维护](../../../protocol/codex_app_server/README.md)。

```powershell
.\.venv\Scripts\python.exe -m scripts.codex.generate_used_protocol_contract --check
.\.venv\Scripts\python.exe -m scripts.codex.verify_compatibility_release
```

第一项验证基线 Schema 和入库契约。第二项比对真实 CLI 与两份审批报告的场景版本、实现指纹和验证结果。若报告过期，需要用当前实现重新采集真实证据。不得只替换摘要或沿用旧结果。

采集时使用已登录且允许真实模型调用的 Windows 环境。把 `$env:CODEX_BASELINE_EXE` 指向基线版本的 CLI 原生程序。运行前检查其 SHA-256 与对应 manifest 一致。报告先写到本机验收目录，通过整组校验后再提交三份 JSON。

```powershell
$python = '.\.venv\Scripts\python.exe'
$cli = (Resolve-Path -LiteralPath $env:CODEX_BASELINE_EXE).Path
$version = (Get-Content -Raw protocol/codex_app_server/release.json | ConvertFrom-Json).baseline_codex_version
$profile = Get-Content -Raw "protocol/codex_app_server/$version/manifest.json" | ConvertFrom-Json
if ((Get-FileHash -LiteralPath $cli).Hash -ne $profile.detail.generator_binary_sha256) { throw 'CLI digest mismatch' }
$dir = 'test-results/release-evidence'
& $python -m scripts.codex.acceptance.cli_compatibility --codex-bin $cli --output "$dir/cli-$version.json"
if ($LASTEXITCODE) { throw 'CLI acceptance failed' }
& $python -m scripts.codex.acceptance.windows_connection --approval-matrix "--codex-bin=$cli" "--acceptance-report=$dir/approvals-$version.json"
if ($LASTEXITCODE) { throw 'Approval acceptance failed' }
& $python -m scripts.codex.acceptance.windows_connection --approval-matrix --approval-extra "--codex-bin=$cli" "--acceptance-report=$dir/approvals-extra-$version.json"
if ($LASTEXITCODE) { throw 'Extra approval acceptance failed' }
& $python -m scripts.codex.verify_compatibility_release --evidence-root $dir
if ($LASTEXITCODE) { throw 'Evidence rejected' }
foreach ($prefix in 'cli','approvals','approvals-extra') {
  Copy-Item -LiteralPath "$dir/$prefix-$version.json" -Destination 'artifacts/codex-connection/'
}
```

本地构建示例使用 PowerShell 7。版本须高于已安装版本，安全下限不得低于最近发布的下限。将 `$env:AGENT_PRIVATE_KEY_PATH` 指向仓库外的原始私钥或 PEM 文件。

```powershell
$release = @{
  Version = $env:AGENT_VERSION
  PublicOrigin = $env:AGENT_PUBLIC_ORIGIN
  Channel = 'internal'
  KeyId = $env:AGENT_KEY_ID
  PrivateKeyFile = $env:AGENT_PRIVATE_KEY_PATH
  MinimumSecurityVersion = $env:AGENT_MINIMUM_SECURITY_VERSION
}
& .\scripts\codex\build_internal_production_agent_installer.ps1 @release
```

构建输出位于 `dist/internal-releases/<版本>` 和 `dist/installer-payload-internal-<版本>`。检查 MSI 内的 EXE、分离签名回执和 bootstrap。过渡包默认关闭自动更新。后续启用需安装携带 `-EnableRelease` 配置的 MSI，单独更新远端目录不能改变本机开关。

## 3. 发布和断点续传

本机发布从环境变量 `GH_TOKEN` 读取 GitHub 发布凭据。复用上一步的参数、源码和构建目录，按计划指定 `-RolloutPercent`，执行下列命令。断连后用完全相同的参数继续，避免重建同版本 MSI。

```powershell
& .\scripts\codex\build_internal_production_agent_installer.ps1 @release -Resume -Publish -RolloutPercent 0
```

也可手动运行 `Codex Agent Signed Build`，再运行 `Codex Agent Verified Publish`。为环境 `codex-agent-publish` 设置审批人、密钥 `AGENT_SIGNING_KEY_BASE64` 和 `CODEX_AGENT_RELEASE_REPOSITORY_TOKEN`，以及变量 `AGENT_SIGNING_KEY_ID` 和 `AGENT_RELEASE_REPOSITORY`。中断时传入原发布运行的 `resume_run_id` 和对应的 `signed_build_run_id`。

发布脚本核对 MSI 内置 EXE 与回执，复用同标签草稿，逐个回读资产并比对摘要，最后上传已签名的目录并公开 Release。同名资产内容不一致时停止。公开成功后才整体提升本地 `codex-remote-agent-releases/releases/<版本>` 目录。

## 4. 下载与自更新

登录后读取 `/codex/agent-release/current`，核对版本、渠道、MSI 字节数和 SHA-256。没有可用签名目录时返回 `detail=null`。网络暂时失败时只能使用仍有效且满足安全下限的已验签目录。常规发版无需同步 TOML 或重新部署后端。

已启用更新的客户端按主机灰度检查。先运行候选程序的 `doctor --update-health-gate`，通过后才切换双槽指针。在途命令、查询、审批和回合结束后，启动器以退出码 75 重新选版。握手被拒并进入退避的空闲主机也能升级。

## 5. 停止分发与回滚

新发布使用 `-Paused` 可签发停发目录，`-RolloutPercent 0` 可暂停普通自动更新。仅提高最低安全版本时才能使用 `-Forced`。已发布资产不可覆盖。若候选连续三次首启未确认，启动器尝试通过验签且符合安全下限的上一版本，再尝试内置版本。低于安全下限的程序不得连接控制面。需要恢复旧实现时，用更高版本的 MSI 覆盖升级，普通卸载会清理绑定。

以下为旧版的实机记录，不能作为当前版本的验收证据。

## 6. 2026-08-15 Agent 0.1.10 本地验收记录

### 6.1 产物与签名边界

本地验收产物：

```text
Agent version: 0.1.10
EXE version: 0.1.10.0
MSI: E:\python_web_fastapi\work\dist\CodexRemoteAgent.msi
Build directory: E:\python_web_fastapi\work\.codex-tmp\local-agent-acceptance-local-0.1.10
Lifecycle evidence: E:\python_web_fastapi\work\.codex-tmp\lifecycle-0.1.10
```

摘要：

```text
MSI SHA-256: 068c5351fbd0c32b01ee7f46b035b235e3c9ea800a53fbf956aa9205017c94f3
EXE SHA-256: f85c59202cb48c661ddc78176a2a84ab47bcdda1c56d22d23d6f91002aa4d77e
```

本地证书主题为 `CN=Codex Remote Agent Local Acceptance Only`，验收时 Authenticode 状态为
`UnknownError`。该证书为自签名证书，产物只能用于本机生命周期验证，不满足本文件第 1 节的正式发布边界，
不得上传公共发布仓库或提供给外部用户。

### 6.2 生命周期结果

| 场景 | 退出码 | 结果 |
|---|---:|---|
| `0.1.9 → 0.1.10` 升级 | `0` | 成功，保留配置与 DPAPI 设备密钥 |
| 同版本安装 | `0` | 进入维护语义，未创建第二个 Agent |
| `0.1.10 → 0.1.9` 降级 | `1603` | 按版本策略拒绝 |
| 卸载 | `0` | 成功 |
| 重装 | `0` | 成功，最终版本 `0.1.10.0` |

最终计划任务状态为 `Running`，Agent 在线。进程树只有 PyInstaller 父子两个
`codex-remote-agent.exe` 进程，二者属于一个逻辑 Agent，没有额外 launcher worker。

### 6.3 稳定入口与无窗口策略

当所选 Agent 是当前 MSI 内置可执行文件时，稳定入口在当前进程执行 `launch run` 转发，不再启动长期
子进程。只有已验证的在线更新版本才使用外部进程，并将 `timeout_seconds` 设为 `None`，使超时语义跟随
完整 Agent 生命周期。

PowerShell、Git、Node、Codex、计划任务控制和 App Server 进程统一使用
`WindowsSubprocessLauncher`，固定 `shell=False`、隐藏 startup info 与 `CREATE_NO_WINDOW`；安装、升级、
同版本维护、降级拒绝、卸载、重装和计划任务运行期间未产生可见命令行窗口。

### 6.4 后续历史记录

CLI `0.166.0` 升级沿用此内部通道。先使控制面兼容实现与四版审核档案生效，再以包含同一档案的 Agent 完成小范围覆盖安装，核对 host、key、工作区和状态保留及正常任务闭环，最后同步网站下载清单。仅源码目录更新不证明双端实际加载；尚未发布资产时保持旧清单的 URL、版本和摘要一致。本轮 `0.1.48` 产物与证据见 [升级交付索引](../../../artifacts/codex-connection/upgrade-0.166.0/README.md)，其中明确记录尚未部署和安装的部分。

内部 MSI 的版本策略拒绝直接降级，普通卸载会清理绑定及状态；不得以卸载旧设备再重绑来冒充无损回滚。恢复已知正常实现应使用未占用的更高版本号制作恢复包，通过覆盖升级保留状态，验收仍按该包实际兼容代码执行。还需为旧实现指定其已审核的 CLI 明确路径，不能假定回退 Agent 就会同时回退全局 CLI。现有 `0.1.47 + 0.163.0` 隔离组合证据不替代已绑定设备的实际回滚验证。

前端通过 `/codex/agent-release/current` 消费版本与摘要，不再手工同步第二份版本。0.1.38 发布保留最低安全版本 0.1.31，未撤销旧设备。该历史版本以 `agent_lease_continuity_enabled=false` 发布；2026-10-20 改造已启用默认连续性，并完成短断保进程、长断停进程树及本地代理/多实例验收，详细边界以本次方案第 14 节为准。历史记录不覆盖当前运行时配置。

0.1.38 的本机安装、托管与连接验收记录见 `自动调度机/_artifacts/plans/待裁决/Windows-agent连接稳定性/实施与验收记录.md`。原 Task Scheduler `RestartOnFailure` 在本机实际崩溃中未按期恢复，因此采用同一任务的重复触发与 IgnoreNew，不再依赖有限失败重启计数。网络退避仍完全由 Agent 连接循环负责。
