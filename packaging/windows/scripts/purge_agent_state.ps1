[CmdletBinding()]
param(
  [Parameter(Mandatory = $true)][string]$InstallRoot,
  [ValidateSet("production", "development")][string]$DeploymentProfile = "production"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$resolvedInstallRoot = [IO.Path]::GetFullPath($InstallRoot).TrimEnd('\')
$productionRoot = [IO.Path]::GetFullPath(
  (Join-Path $env:LOCALAPPDATA "CodexRemoteAgent")
).TrimEnd('\')
$expectedRoot = if ($DeploymentProfile -eq "development") {
  [IO.Path]::GetFullPath((Join-Path $productionRoot "Development")).TrimEnd('\')
} else {
  $productionRoot
}
if (-not $resolvedInstallRoot.Equals($expectedRoot, [StringComparison]::OrdinalIgnoreCase)) {
  throw "Refusing to purge a non-standard Agent data directory."
}
if ($resolvedInstallRoot.Length -le ([IO.Path]::GetPathRoot($resolvedInstallRoot)).Length) {
  throw "Refusing to purge a filesystem root."
}

$packageFiles = [Collections.Generic.HashSet[string]]::new(
  [StringComparer]::OrdinalIgnoreCase
)
foreach ($fileName in @(
    "codex-remote-agent.exe",
    "codex-remote-agent.exe.sig.json",
    "agent-bootstrap.toml",
    "codex-dev-root-ca.crt",
    "register_task_scheduler.ps1",
    "unregister_task_scheduler.ps1",
    "purge_agent_state.ps1"
  )) {
  [void]$packageFiles.Add($fileName)
}

$expectedPrefix = $resolvedInstallRoot + [IO.Path]::DirectorySeparatorChar
$localStderrLogs = @(
  [IO.Path]::GetFullPath((Join-Path $resolvedInstallRoot "logs\app-server-stderr.log")),
  [IO.Path]::GetFullPath((Join-Path $resolvedInstallRoot "logs\app-server-stderr.log.1"))
)
foreach ($stderrLogPath in $localStderrLogs) {
  if (-not $stderrLogPath.StartsWith($expectedPrefix, [StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to purge diagnostic log outside the Agent installation directory."
  }
  if (Test-Path -LiteralPath $stderrLogPath) {
    $stderrItem = Get-Item -LiteralPath $stderrLogPath -Force
    if (($stderrItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
      Remove-Item -LiteralPath $stderrLogPath -Force -ErrorAction Stop
    } else {
      Remove-Item -LiteralPath $stderrLogPath -Force -ErrorAction Stop
    }
  }
}

foreach ($item in Get-ChildItem -LiteralPath $resolvedInstallRoot -Force) {
  if ($packageFiles.Contains($item.Name)) {
    continue
  }
  $path = [IO.Path]::GetFullPath($item.FullName)
  if (-not $path.StartsWith($expectedPrefix, [StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to purge data outside the Agent installation directory."
  }
  if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
    Remove-Item -LiteralPath $path -Force -ErrorAction Stop
    continue
  }
  Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction Stop
}
