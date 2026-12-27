[CmdletBinding()]
param(
  [Parameter(Mandatory)]
  [ValidatePattern('^https://[^/?#]+$')]
  [string]$PublicOrigin,

  [Parameter(Mandatory)][ValidatePattern('^\d+\.\d+\.\d+$')][string]$Version,
  [Parameter(Mandatory)][string]$KeyId,
  [string]$PrivateKeyFile,
  [string]$AdditionalPublicKeys,
  [string]$ReleaseRepositoryRoot = (Join-Path $PSScriptRoot "..\..\..\codex-remote-agent-releases"),
  [ValidateSet("internal","production")][string]$Channel = "internal",
  [string]$ReleaseRepository = "1nuo123/codex-remote-agent-releases",
  [string]$CatalogUrl = "https://github.com/$ReleaseRepository/releases/latest/download/release-catalog.json",
  [string]$MinimumSecurityVersion = "0.0.0",
  [string]$MinimumLauncherVersion = "0.2.0",
  [ValidateRange(0,100)][int]$RolloutPercent = 0,
  [switch]$EnableRelease,
  [switch]$Publish,
  [switch]$Resume,
  [switch]$Forced,
  [switch]$Paused,
  [string]$BuiltExecutable
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$repositoryRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$distRoot = Join-Path $repositoryRoot "dist"
$payloadRoot = Join-Path $distRoot "installer-payload-internal-$Version"
$identityPath = Join-Path $distRoot "windows-installer-identity-internal-$Version.json"
$localReleaseRoot = Join-Path $distRoot "internal-releases\$Version"
$localInstallerPath = Join-Path $localReleaseRoot "CodexRemoteAgent.msi"
$versionInfoPath = Join-Path $repositoryRoot ".build\windows-agent-version-info-$Version.txt"
$sourceRevision = (& git -C $repositoryRoot rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($sourceRevision)) {
  throw "Unable to resolve source revision for release provenance."
}
$wixToolDirectory = Join-Path $repositoryRoot ".tools"
$wixExecutable = Join-Path $wixToolDirectory "wix.exe"

if ($PrivateKeyFile) { $PrivateKeyFile = (Resolve-Path -LiteralPath $PrivateKeyFile).Path }
if ($AdditionalPublicKeys) { $AdditionalPublicKeys = (Resolve-Path -LiteralPath $AdditionalPublicKeys).Path }
if ($BuiltExecutable) { $BuiltExecutable = (Resolve-Path -LiteralPath $BuiltExecutable).Path }
$ReleaseRepositoryRoot = [System.IO.Path]::GetFullPath($ReleaseRepositoryRoot)
Push-Location $repositoryRoot
try {
  & uv run python -m scripts.codex.generate_used_protocol_contract --check
  if ($LASTEXITCODE -ne 0) { throw "App Server contract check failed" }
  & uv run python -m scripts.codex.verify_compatibility_release
  if ($LASTEXITCODE -ne 0) { throw "Compatibility release evidence is not current." }

  New-Item -ItemType Directory -Force $distRoot | Out-Null
  New-Item -ItemType Directory -Force $payloadRoot | Out-Null
  New-Item -ItemType Directory -Force $localReleaseRoot | Out-Null
  New-Item -ItemType Directory -Force $wixToolDirectory | Out-Null
  if (-not $Resume) {

    & uv run python -m src.cli.build_codex_agent_windows_version_info `
      --version $Version `
      --output $versionInfoPath
    if ($LASTEXITCODE -ne 0) {
      throw "Internal Agent Windows version resource generation failed."
    }

    if (-not $BuiltExecutable) {
      $env:CODEX_AGENT_VERSION_FILE = $versionInfoPath
      & uv run pyinstaller --clean --noconfirm packaging/windows/agent.spec
      if ($LASTEXITCODE -ne 0) {
        throw "Internal Agent executable build failed."
      }

      $BuiltExecutable = Join-Path $distRoot "codex-remote-agent.exe"
    }
    Copy-Item -LiteralPath $BuiltExecutable -Destination (Join-Path $payloadRoot "codex-remote-agent.exe") -Force
    Copy-Item -LiteralPath (Join-Path $repositoryRoot "packaging\windows\scripts\register_task_scheduler.ps1") -Destination $payloadRoot -Force
    Copy-Item -LiteralPath (Join-Path $repositoryRoot "packaging\windows\scripts\unregister_task_scheduler.ps1") -Destination $payloadRoot -Force
    Copy-Item -LiteralPath (Join-Path $repositoryRoot "packaging\windows\scripts\purge_agent_state.ps1") -Destination $payloadRoot -Force

    $keysPath = Join-Path $distRoot "agent-release-keys-$Channel.json"
    $signArgs = @("--key-id", $KeyId, "--channel", $Channel, "--version", $Version,
                  "--source-revision", $sourceRevision, "--exe", (Join-Path $payloadRoot "codex-remote-agent.exe"))
    if ($PrivateKeyFile) { $signArgs += @("--private-key-file", $PrivateKeyFile) }
    $keyArgs = @("--public-keys-output", $keysPath)
    if ($AdditionalPublicKeys) { $keyArgs += @("--additional-public-keys", $AdditionalPublicKeys) }
    & uv run python -m scripts.codex.publish_agent_release @signArgs @keyArgs --receipt-only
    if ($LASTEXITCODE -ne 0) { throw "Executable receipt signing failed." }
    $bootstrapArgs = @("--channel", $Channel, "--catalog-url", $CatalogUrl,
                       "--trusted-release-public-keys", $keysPath, "--minimum-security-version", $MinimumSecurityVersion)
    if ($EnableRelease) {
      $bootstrapArgs += "--enable-release"
      if (([Uri]$CatalogUrl).Host -eq "github.com") {
        # GitHub can redirect binary downloads to the release-assets CDN.
        $bootstrapArgs += @("--allowed-download-host", "github.com",
                            "--allowed-download-host", "objects.githubusercontent.com",
                            "--allowed-download-host", "release-assets.githubusercontent.com")
      }
    }
    & uv run python -m src.cli.build_codex_agent_bootstrap @bootstrapArgs `
      --output (Join-Path $payloadRoot "agent-bootstrap.toml") `
      --public-origin $PublicOrigin `
      --agent-version $Version
    if ($LASTEXITCODE -ne 0) {
      throw "Internal Agent bootstrap generation failed."
    }

    $bootstrapContent = Get-Content -LiteralPath (Join-Path $payloadRoot "agent-bootstrap.toml") -Raw -Encoding UTF8
    foreach ($requiredValue in @($PublicOrigin, "wss://$($PublicOrigin.Substring(8))/internal/codex-agents/connect", "$PublicOrigin/codex/verify-device")) {
      if (-not $bootstrapContent.Contains($requiredValue)) {
        throw "Internal Agent bootstrap does not contain the required production endpoint."
      }
    }
    if (-not $bootstrapContent.Contains("[release]") -or $bootstrapContent.Contains("codex-dev.lan")) {
      throw "Invalid production release configuration."
    }

    & uv run python -m src.cli.build_codex_agent_installer_identity `
      --version $Version `
      --deployment-profile production `
      --output $identityPath
    if ($LASTEXITCODE -ne 0) {
      throw "Internal Agent MSI identity generation failed."
    }

    if (-not (Test-Path -LiteralPath $wixExecutable -PathType Leaf)) {
      & dotnet tool install wix --tool-path $wixToolDirectory --version 6.0.2
      if ($LASTEXITCODE -ne 0) {
        throw "WiX tool installation failed."
      }
    }

    $installerIdentity = Get-Content -LiteralPath $identityPath -Raw -Encoding UTF8 | ConvertFrom-Json
    & $wixExecutable build "packaging/windows/wix/Product.wxs" `
      -arch x64 `
      -d AgentSource=$payloadRoot `
      -d ProductVersion=$Version `
      -d "ProductCode=$($installerIdentity.product_code)" `
      -d "UpgradeCode=$($installerIdentity.upgrade_code)" `
      -d DeploymentProfile=production `
      -o $localInstallerPath
    if ($LASTEXITCODE -ne 0) {
      throw "Internal Agent MSI build failed."
    }

    & uv run python -m scripts.codex.internal_release_evidence --release-root $localReleaseRoot --version $Version --public-origin $PublicOrigin --payload-root $payloadRoot
    if ($LASTEXITCODE -ne 0) { throw "Release evidence generation failed." }
  }
  if ($Publish) {
    $evidence = Get-Content -LiteralPath (Join-Path $localReleaseRoot "build-evidence.json") -Raw -Encoding UTF8 | ConvertFrom-Json
    if ((Get-FileHash -LiteralPath $localInstallerPath).Hash -ne $evidence.msi_sha256) { throw "MSI evidence mismatch." }
    $publishArgs = @("--key-id", $KeyId, "--channel", $Channel, "--version", $Version,
                     "--source-revision", $evidence.source_revision, "--exe", (Join-Path $payloadRoot "codex-remote-agent.exe"),
                     "--msi", $localInstallerPath, "--release-root", $ReleaseRepositoryRoot, "--repository", $ReleaseRepository,
                     "--minimum-security-version", $MinimumSecurityVersion, "--minimum-launcher-version", $MinimumLauncherVersion,
                     "--rollout-percent", $RolloutPercent)
    if ($PrivateKeyFile) { $publishArgs += @("--private-key-file", $PrivateKeyFile) }
    if ($evidence.source_dirty) { $publishArgs += "--source-dirty" }
    if ($Forced) { $publishArgs += "--forced" }
    if ($Paused) { $publishArgs += "--paused" }
    & uv run python -m scripts.codex.publish_agent_release @publishArgs
    if ($LASTEXITCODE -ne 0) { throw "Publish failed. Retry with -Resume -Publish to reuse the exact build." }
  }
  Write-Output $localInstallerPath
}
finally {
  Remove-Item Env:CODEX_AGENT_VERSION_FILE -ErrorAction SilentlyContinue
  Pop-Location
}
