<#
.SYNOPSIS
  Read-only local release preflight and CI image readiness check for python-web-fastapi + typescript-web-nuxt.

.DESCRIPTION
  Validates dual-repository Git state, production secret boundaries, production Docker Compose overlays,
  and Codex Agent release TOML parity. Optionally verifies or waits for GitHub Actions `production-image.yml`
  runs matching the exact backend and frontend HEAD commit SHAs (works with built-in PowerShell REST calls or `gh`).
  -StrictClean and -WaitCi reject tracked changes and untracked files. Offline checks use cached origin/main.
  -CheckCi queries once. -WaitCi shares one timeout across both builds. Both require GitHub main to match HEAD.
  Never auto-commits, auto-pushes, or fetches.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\deploy\local-release-check.ps1
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\deploy\local-release-check.ps1 -StrictClean -WaitCi
#>
[CmdletBinding()]
param(
  [string]$FrontendRoot = "",
  [string]$BackendRepo = "1nuo123/python-web-fastapi",
  [string]$FrontendRepo = "1nuo123/typescript-web-nuxt",
  [switch]$StrictClean,
  [switch]$VerifyCompatibility,
  [switch]$CheckCi,
  [switch]$WaitCi,
  [ValidateRange(0, 2147483647)] [int]$CiTimeoutSeconds = 900
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$QueryCi = $CheckCi -or $WaitCi

$BackendRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
if ([string]::IsNullOrWhiteSpace($FrontendRoot)) {
  $FrontendRoot = Join-Path (Split-Path -Parent $BackendRoot) "typescript-web-nuxt"
}
if (-not (Test-Path -LiteralPath $FrontendRoot -PathType Container)) {
  throw "Frontend repository directory not found: $FrontendRoot"
}
$FrontendRoot = (Resolve-Path -LiteralPath $FrontendRoot).Path

$Failures = New-Object System.Collections.Generic.List[string]
$Warnings = New-Object System.Collections.Generic.List[string]

function Write-CheckPass([string]$Message) {
  Write-Host "[PASS] $Message" -ForegroundColor Green
}

function Write-CheckWarn([string]$Message) {
  $Warnings.Add($Message) | Out-Null
  Write-Host "[WARN] $Message" -ForegroundColor Yellow
}

function Write-CheckFail([string]$Message) {
  $Failures.Add($Message) | Out-Null
  Write-Host "[FAIL] $Message" -ForegroundColor Red
}

function Write-GitIssue([string]$Message) {
  if ($StrictClean -or $WaitCi) { Write-CheckFail $Message } else { Write-CheckWarn $Message }
}

function Inspect-GitRepository([string]$Label, [string]$RootPath, [string]$RepoSlug) {
  if (-not (Test-Path -LiteralPath (Join-Path $RootPath ".git"))) {
    Write-CheckFail "$Label is not a Git repository: $RootPath"
    return
  }
  $branch = & git -C $RootPath branch --show-current
  if ($LASTEXITCODE -ne 0 -or $branch -cne "main") {
    Write-CheckFail "$Label must be on branch 'main' (current branch '$branch')."
  }
  $headSha = & git -C $RootPath rev-parse --verify HEAD
  if ($LASTEXITCODE -ne 0 -or $headSha -notmatch '^[0-9a-f]{40}$') {
    Write-CheckFail "$Label cannot resolve HEAD."
    return
  }
  Write-Host "$Label HEAD: $headSha"

  $origin = & git -C $RootPath remote get-url origin
  if ($LASTEXITCODE -ne 0 -or $origin -notmatch '^(?:(?:https?|ssh|git)://)?(?:[^/@]+@)?(?:ssh\.)?github\.com(?::\d+)?[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$' -or $Matches[1] -ne $RepoSlug) {
    Write-CheckFail "$Label origin must point to github.com/$RepoSlug. Check origin and the repository parameters."
  }

  $changes = @(& git --no-optional-locks -C $RootPath status --porcelain=v1 --untracked-files=all)
  if ($LASTEXITCODE -ne 0) {
    Write-CheckFail "$Label cannot read Git working tree status."
  } elseif ($changes.Count -gt 0) {
    $untracked = @($changes | Where-Object { $_.StartsWith('?? ') }).Count
    Write-GitIssue "$Label has $($changes.Count - $untracked) tracked change(s) and $untracked untracked file(s)."
  } else {
    Write-CheckPass "$Label working tree is clean."
  }

  # With CI enabled the live GitHub ref below supersedes the local cache.
  if (-not $QueryCi) {
    $originSha = & git -C $RootPath rev-parse --verify --quiet refs/remotes/origin/main
    if ($LASTEXITCODE -ne 0) {
      Write-GitIssue "$Label has no readable local tracking ref for origin/main."
    } elseif ($originSha -ne $headSha) {
      Write-GitIssue "$Label HEAD differs from cached origin/main ($originSha). Check push/fetch status."
    } else {
      Write-CheckPass "$Label HEAD matches cached origin/main."
    }
  }
  return $headSha
}

function Resolve-PythonExecutable([string]$RepoRoot) {
  $venvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
  if (Test-Path -LiteralPath $venvPython -PathType Leaf) {
    return $venvPython
  }
  $cmd = Get-Command python -ErrorAction SilentlyContinue
  if ($null -ne $cmd) { return $cmd.Source }
  throw "Python executable not found (.venv\Scripts\python.exe or PATH python)."
}

function Get-GitHubData([string]$ApiPath) {
  # Use the same GitHub REST response shape in both clients, including empty workflow_runs.
  if ($null -ne $GhCommand) {
    # Windows PowerShell 5.1 treats redirected native stderr as errors under Stop.
    $ErrorActionPreference = "Continue"
    $json = & $GhCommand.Source api --hostname github.com $ApiPath 2>$null
    $ErrorActionPreference = "Stop"
    if ($LASTEXITCODE -eq 0) {
      return (($json -join [Environment]::NewLine) | ConvertFrom-Json)
    }
  }

  $headers = @{
    "Accept"     = "application/vnd.github+json"
    "User-Agent" = "fastapi-web-release-preflight"
  }
  $token = $env:GITHUB_TOKEN
  if ([string]::IsNullOrWhiteSpace($token)) { $token = $env:GH_TOKEN }
  if (-not [string]::IsNullOrWhiteSpace($token)) {
    $headers["Authorization"] = "Bearer $token"
  }
  return Invoke-RestMethod -Uri "https://api.github.com/$ApiPath" -Headers $headers -TimeoutSec 20
}

function Confirm-MainRevisions([object[]]$Targets) {
  foreach ($target in $Targets) {
    $ref = Get-GitHubData "repos/$($target.Repo)/git/ref/heads/main"
    if ($ref.object.sha -ne $target.Sha) {
      throw "$($target.Repo) GitHub main ($($ref.object.sha)) differs from local HEAD ($($target.Sha)). Check push/fetch status."
    }
  }
}

function Confirm-CiImageBuilds([object[]]$Targets) {
  Confirm-MainRevisions $Targets
  $deadline = [DateTime]::UtcNow.AddSeconds($CiTimeoutSeconds)
  $pending = $Targets
  $delay = 5
  while ($pending.Count -gt 0) {
    $waiting = @()
    foreach ($target in $pending) {
      $repo = $target.Repo
      $sha = $target.Sha
      $runs = Get-GitHubData "repos/$repo/actions/workflows/production-image.yml/runs?branch=main&head_sha=$sha&per_page=1"
      $state = "not found"
      if ($runs.workflow_runs.Count -gt 0) {
        $run = $runs.workflow_runs[0]
        if ($run.head_sha -ne $sha -or $run.head_branch -cne "main") {
          throw "$repo returned a production-image.yml run for a different commit or branch."
        }
        if ($run.status -eq "completed") {
          if ($run.conclusion -eq "success") {
            Write-CheckPass "$repo CI image build succeeded ($sha) -> $($run.html_url)"
          } else {
            Write-CheckFail "$repo CI image build finished with '$($run.conclusion)' ($sha) -> $($run.html_url)"
          }
          continue
        }
        $state = "$($run.status) -> $($run.html_url)"
      }
      $message = "$repo production-image.yml ($sha) is $state."
      if ($WaitCi) {
        Write-Host $message
        $waiting += $target
      } else {
        Write-CheckFail $message
      }
    }
    if ($Failures.Count -gt 0) { return }
    if ($waiting.Count -eq 0) { break }
    $remaining = ($deadline - [DateTime]::UtcNow).TotalSeconds
    if ($remaining -le 0) {
      Write-CheckFail "CI wait timed out after $CiTimeoutSeconds seconds for $($waiting.Repo -join ', ')."
      return
    }
    Start-Sleep -Seconds ([Math]::Min($delay, [int][Math]::Ceiling($remaining)))
    # Back off to stay within the anonymous GitHub request budget during long builds.
    $delay = [Math]::Min(45, $delay + 5)
    $pending = $waiting
  }
  # An update deploys the latest main branches, which may have moved during the build.
  Confirm-MainRevisions $Targets
}

Write-Host "=== 1. Dual-Repository Git Preflight ==="
$BackendSha = Inspect-GitRepository -Label "Backend (work)" -RootPath $BackendRoot -RepoSlug $BackendRepo
$FrontendSha = Inspect-GitRepository -Label "Frontend (typescript-web-nuxt)" -RootPath $FrontendRoot -RepoSlug $FrontendRepo

Write-Host "`n=== 2. Production Secret Boundary & Agent Metadata Parity ==="
$PythonExe = Resolve-PythonExecutable -RepoRoot $BackendRoot
Push-Location -LiteralPath $BackendRoot
try {
  & $PythonExe -B "scripts/security/check_production_secret_boundary.py" --frontend-root $FrontendRoot
  if ($LASTEXITCODE -ne 0) {
    Write-CheckFail "Production secret boundary check failed."
  }

  # Parse actual [runtime] values with the project's Python 3.11+ standard library.
  $agentVersion = @'
from pathlib import Path
import tomllib

folder = Path('config/runtime/codex_control_runtime')
required = {
    'version', 'distribution_mode', 'artifact_sha256', 'download_url', 'manifest_url',
    'minimum_security_version', 'available', 'source_repository', 'source_revision', 'source_dirty',
}

def load_release(name):
    file = folder / f'codex_control_runtime_{name}.toml'
    with file.open('rb') as stream:
        runtime = tomllib.load(stream)['runtime']
    release = {k.removeprefix('agent_release_'): v for k, v in runtime.items() if k.startswith('agent_release_')}
    for key in sorted(required):
        value = release.get(key)
        expected = bool if key in ('available', 'source_dirty') else str
        if not isinstance(value, expected) or (expected is str and not value.strip()):
            raise SystemExit(f'{file}: missing or invalid [runtime].agent_release_{key}')
    return release

base = load_release('base')
prod = load_release('production')
drift = sorted('agent_release_' + k for k in base.keys() | prod.keys() if base.get(k) != prod.get(k))
if drift:
    raise SystemExit('Codex Agent TOML drift: ' + ', '.join(drift))
print(prod['version'])
'@ | & $PythonExe -B -
  if ($LASTEXITCODE -eq 0) {
    Write-CheckPass "Codex Agent release metadata matches in base and production TOML (version=$agentVersion)."
  } else {
    Write-CheckFail "Cannot verify Codex Agent release metadata. Check both [runtime] tables and Python >= 3.11."
  }

  if ($VerifyCompatibility) {
    & $PythonExe -B -m scripts.codex.verify_compatibility_release
    if ($LASTEXITCODE -eq 0) {
      Write-CheckPass "Codex CLI compatibility release evidence verified."
    } else {
      Write-CheckFail "Codex CLI compatibility release verification failed."
    }
  }
} finally {
  Pop-Location
}

Write-Host "`n=== 3. Production Docker Compose Overlay Validation ==="
$savedEnv = @{}
$validationVars = @{
  "BACKEND_IMAGE"                 = "ghcr.io/1nuo123/python-web-fastapi:$BackendSha"
  "FRONTEND_IMAGE"                = "ghcr.io/1nuo123/typescript-web-nuxt:$FrontendSha"
  "POSTGRES_DB"                   = "fastapi_web_skeleton_validation"
  "POSTGRES_USER"                 = "validation_user"
  "POSTGRES_PASSWORD"             = "validation-postgres-password"
  "REDIS_PASSWORD"                = "validation-redis-password"
  "JWT_SECRET"                    = "validation-jwt-secret-minimum-32-characters"
  "AUTH_BOOTSTRAP_ADMIN_PASSWORD" = "validation-bootstrap-admin-password"
  "RABBITMQ_DEFAULT_USER"         = "validation_user"
  "RABBITMQ_DEFAULT_PASS"         = "validation-rabbitmq-password"
  "EDGE_NETWORK_NAME"             = "fastapi-web-production-edge"
  "CADDY_SITE_ADDRESS"            = "nuotop.xyz"
  "CADDY_BIND_ADDRESS"            = "0.0.0.0"
  "CADDY_HTTP_PORT"               = "80"
  "CADDY_HTTPS_PORT"              = "443"
  "CADDY_CLOUDFLARE_ORIGIN_HTTPS_PORT" = "8443"
}
foreach ($kv in $validationVars.GetEnumerator()) {
  $savedEnv[$kv.Key] = [Environment]::GetEnvironmentVariable($kv.Key, "Process")
  [Environment]::SetEnvironmentVariable($kv.Key, $kv.Value, "Process")
}
try {
  $checks = @(
    @{ Name = "Backend production (standard)"; Args = @("-f", "$BackendRoot\compose.yml", "-f", "$BackendRoot\compose.production.yml", "-f", "$BackendRoot\compose.caddy.yml", "config", "-q") },
    @{ Name = "Backend production (small 2GiB)"; Args = @("-f", "$BackendRoot\compose.yml", "-f", "$BackendRoot\compose.production.yml", "-f", "$BackendRoot\compose.caddy.yml", "-f", "$BackendRoot\compose.production.small.yml", "config", "-q") },
    @{ Name = "Frontend production (standard)"; Args = @("-f", "$FrontendRoot\compose.yml", "-f", "$FrontendRoot\compose.production.yml", "-f", "$FrontendRoot\compose.caddy.yml", "config", "-q") },
    @{ Name = "Frontend production (small 2GiB)"; Args = @("-f", "$FrontendRoot\compose.yml", "-f", "$FrontendRoot\compose.production.yml", "-f", "$FrontendRoot\compose.caddy.yml", "-f", "$FrontendRoot\compose.production.small.yml", "config", "-q") },
    @{ Name = "Caddy gateway (standard)"; Args = @("-f", "$BackendRoot\deploy\caddy\compose.yml", "config", "-q") },
    @{ Name = "Caddy gateway (small + CF 8443)"; Args = @("-f", "$BackendRoot\deploy\caddy\compose.yml", "-f", "$BackendRoot\deploy\caddy\compose.cloudflare-origin-port.yml", "-f", "$BackendRoot\deploy\caddy\compose.small.yml", "config", "-q") }
  )
  foreach ($c in $checks) {
    $composeArgs = $c.Args
    & docker compose @composeArgs
    if ($LASTEXITCODE -eq 0) {
      Write-CheckPass "$($c.Name) Compose syntax & interpolation valid."
    } else {
      Write-CheckFail "$($c.Name) Compose validation failed."
    }
  }
} finally {
  foreach ($kv in $savedEnv.GetEnumerator()) {
    [Environment]::SetEnvironmentVariable($kv.Key, $kv.Value, "Process")
  }
}

if ($QueryCi -and $Failures.Count -eq 0) {
  Write-Host "`n=== 4. GitHub Actions Production Image Verification ==="
  $GhCommand = Get-Command gh -CommandType Application -ErrorAction SilentlyContinue
  $previousProtocols = [Net.ServicePointManager]::SecurityProtocol
  try {
    [Net.ServicePointManager]::SecurityProtocol = $previousProtocols -bor [Net.SecurityProtocolType]::Tls12
    Confirm-CiImageBuilds @(
      @{ Repo = $BackendRepo; Sha = $BackendSha },
      @{ Repo = $FrontendRepo; Sha = $FrontendSha }
    )
  } catch {
    Write-CheckFail "GitHub verification failed: $($_.Exception.Message)"
  } finally {
    [Net.ServicePointManager]::SecurityProtocol = $previousProtocols
  }
}

Write-Host "`n=== Summary ==="
Write-Host ("Backend SHA:  " + $BackendSha)
Write-Host ("Frontend SHA: " + $FrontendSha)
Write-Host ("Warnings:     " + $Warnings.Count)
Write-Host ("Failures:     " + $Failures.Count)

if ($Failures.Count -gt 0) {
  exit 1
}

if ($QueryCi -and $Warnings.Count -eq 0) {
  Write-Host "`nServer deployment command (via SSH):" -ForegroundColor Cyan
  Write-Host "  cd /opt/web/python-web-fastapi && bash deploy/production.sh update $BackendSha $FrontendSha" -ForegroundColor Cyan
} else {
  Write-Host "`nAfter committing and pushing both main branches, run this script with -StrictClean -WaitCi."
}
exit 0
