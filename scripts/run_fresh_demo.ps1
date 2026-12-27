<#
.SYNOPSIS
    Launch a fresh Day 1 local demonstration of Edge-Cloud Inventory Rebalancing.

.DESCRIPTION
    Windows PowerShell 5.1+ launcher that keeps normal application startup and
    existing persistent ledgers (data/edge_S1.db..S3.db) completely untouched.

    Guarantees on every launch:
    - Enforces require_approval: true in the selected configuration (fails loudly
      if disabled).
    - Checks cloud and dashboard port availability before creating any run dir.
    - Creates a unique timestamped run directory (never deletes previous runs).
    - Uses brand-new, non-existent SQLite ledger paths for S1, S2, and S3 so all
      three stores start cleanly at initial config inventory and advance to Day 1
      on their first tick.
    - Loads ONLY existing auth credentials (ADMIN_API_KEY, STORE_KEY_S1/S2/S3)
      from process env or .env without displaying any secret values or
      generating new keys.
    - Strips inherited routing, DB, secret, and tuning env vars
      (MAX_REQUEST_BODY_BYTES, STALE_STORE_SECONDS, DB_CONNECT_TIMEOUT, etc.)
      and sets PYTHON_DOTENV_DISABLED=true on every child process.
    - Forces local in-memory cloud state (DATABASE_URL=""), never Neon/PostgreSQL.
    - Detects unexpected termination of either cloud or dashboard and cleanly
      stops only launcher-owned child processes on Ctrl-C / exit / failure.
#>

[CmdletBinding()]
param(
    [ValidateRange(1, 3650)]
    [int]$Days = 45,

    [ValidateRange(0.2, 60.0)]
    [double]$TickSeconds = 2.0,

    [ValidateRange(1024, 65535)]
    [int]$Port = 8000,

    [ValidateRange(1024, 65535)]
    [int]$DashboardPort = 8501,

    [string]$RunsRoot = "",
    [string]$ConfigPath = "configs/config.staging.yaml",
    [string]$EnvFile = "",
    [switch]$NoDashboard,
    [switch]$DryRun,
    [switch]$LibraryOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# Allowlisted auth keys ONLY — never load DATABASE_URL, CLOUD_URL, CONFIG_PATH, API_KEY, etc.
$AllowedAuthKeys = @("ADMIN_API_KEY", "STORE_KEY_S1", "STORE_KEY_S2", "STORE_KEY_S3")

# Inherited env vars removed from every spawned child process.
$ChildStripKeys = @(
    "API_KEY", "ADMIN_API_KEY", "DATABASE_URL", "CLOUD_URL",
    "CONFIG_PATH", "DB_AUTO_MIGRATE", "ENVIRONMENT",
    "STORE_KEY_S1", "STORE_KEY_S2", "STORE_KEY_S3",
    "EDGE_PERSIST_LEDGER", "EDGE_LEDGER_DIR",
    "MAX_REQUEST_BODY_BYTES", "STALE_STORE_SECONDS", "DB_CONNECT_TIMEOUT",
    "DASHBOARD_TIMEOUT_SECONDS", "CORS_ORIGINS", "LOG_LEVEL", "LOG_FORMAT", "NO_PROXY"
)

function Read-AllowlistedEnvCredentials {
    param(
        [string]$Path,
        [string[]]$Allowlist
    )
    $values = @{}
    $sources = @{}

    foreach ($k in $Allowlist) {
        $existing = [System.Environment]::GetEnvironmentVariable($k, "Process")
        if (-not [string]::IsNullOrWhiteSpace($existing)) {
            $values[$k] = $existing.Trim()
            $sources[$k] = "process_env"
        }
    }

    if (-not [string]::IsNullOrWhiteSpace($Path) -and (Test-Path $Path)) {
        $lines = [System.IO.File]::ReadAllLines($Path, [System.Text.Encoding]::UTF8)
        foreach ($rawLine in $lines) {
            $line = $rawLine.Trim()
            if ([string]::IsNullOrWhiteSpace($line) -or $line.StartsWith("#") -or -not $line.Contains("=")) {
                continue
            }
            $eqIdx = $line.IndexOf("=")
            $name = $line.Substring(0, $eqIdx).Trim()
            if ($Allowlist -notcontains $name) {
                continue
            }
            if ($values.ContainsKey($name)) {
                continue
            }
            $val = $line.Substring($eqIdx + 1).Trim()
            if (($val.StartsWith('"') -and $val.EndsWith('"') -and $val.Length -ge 2) -or
                ($val.StartsWith("'") -and $val.EndsWith("'") -and $val.Length -ge 2)) {
                $val = $val.Substring(1, $val.Length - 2)
            }
            if (-not [string]::IsNullOrWhiteSpace($val)) {
                $values[$name] = $val
                $sources[$name] = "env_file"
            }
        }
    }

    return [PSCustomObject]@{
        Values = $values
        Sources = $sources
    }
}

function Test-ConfigRequiresApproval {
    param([string]$Path)
    if (-not (Test-Path $Path)) {
        throw "Config file not found: $Path"
    }
    $text = [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
    return ($text -match "(?m)^\s*require_approval:\s*true\b")
}

function New-RunSuffix {
    $bytes = New-Object byte[] 3
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    } finally {
        $rng.Dispose()
    }
    return ([System.BitConverter]::ToString($bytes)).Replace("-", "").ToLowerInvariant()
}

function Test-LoopbackPortFree {
    param([int]$TargetPort)
    $listener = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Loopback, $TargetPort)
    try {
        $listener.Start()
        return $true
    } catch {
        return $false
    } finally {
        if ($listener.Server -ne $null) {
            try { $listener.Stop() } catch {}
        }
    }
}

function Build-ChildEnvironments {
    param(
        [hashtable]$Creds,
        [string]$ResolvedConfig,
        [string]$CloudUrl,
        [int]$DashboardPort,
        [string]$LedgerDir
    )
    $cloudEnv = @{
        "PYTHON_DOTENV_DISABLED" = "true"
        "ENVIRONMENT" = "development"
        "CONFIG_PATH" = $ResolvedConfig
        "DATABASE_URL" = ""
        "DB_AUTO_MIGRATE" = "false"
        "ADMIN_API_KEY" = $Creds["ADMIN_API_KEY"]
        "STORE_KEY_S1" = $Creds["STORE_KEY_S1"]
        "STORE_KEY_S2" = $Creds["STORE_KEY_S2"]
        "STORE_KEY_S3" = $Creds["STORE_KEY_S3"]
        "CORS_ORIGINS" = "http://127.0.0.1:$DashboardPort,http://localhost:$DashboardPort"
        "LOG_FORMAT" = "json"
        "LOG_LEVEL" = "INFO"
        "NO_PROXY" = "127.0.0.1,localhost"
    }

    $edges = @{}
    foreach ($sid in @("S1", "S2", "S3")) {
        $eEnv = @{
            "PYTHON_DOTENV_DISABLED" = "true"
            "CLOUD_URL" = $CloudUrl
            "CONFIG_PATH" = $ResolvedConfig
            "EDGE_PERSIST_LEDGER" = "true"
            "EDGE_LEDGER_DIR" = $LedgerDir
            "LOG_FORMAT" = "text"
            "LOG_LEVEL" = "INFO"
            "NO_PROXY" = "127.0.0.1,localhost"
        }
        $eEnv["STORE_KEY_$sid"] = $Creds["STORE_KEY_$sid"]
        $edges[$sid] = $eEnv
    }

    $dashEnv = @{
        "PYTHON_DOTENV_DISABLED" = "true"
        "CLOUD_URL" = $CloudUrl
        "CONFIG_PATH" = $ResolvedConfig
        "ADMIN_API_KEY" = $Creds["ADMIN_API_KEY"]
        "DASHBOARD_TIMEOUT_SECONDS" = "30.0"
        "NO_PROXY" = "127.0.0.1,localhost"
    }

    return [PSCustomObject]@{
        Cloud = $cloudEnv
        Edges = $edges
        Dashboard = $dashEnv
    }
}

function Dispose-ChildResources {
    param(
        $OutSub = $null,
        $ErrSub = $null,
        $OutWriter = $null,
        $ErrWriter = $null,
        $Process = $null
    )
    try { if ($OutSub -ne $null) { Unregister-Event -SubscriptionId $OutSub.Id -ErrorAction SilentlyContinue } } catch {}
    try { if ($ErrSub -ne $null) { Unregister-Event -SubscriptionId $ErrSub.Id -ErrorAction SilentlyContinue } } catch {}
    try { if ($OutWriter -ne $null) { $OutWriter.Dispose() } } catch {}
    try { if ($ErrWriter -ne $null) { $ErrWriter.Dispose() } } catch {}
    try { if ($Process -ne $null) { $Process.Dispose() } } catch {}
}

function Start-IsolatedChild {
    param(
        [string]$FilePath,
        [string]$Arguments,
        [string]$WorkingDirectory,
        [hashtable]$EnvOverrides,
        [string]$StdOutPath,
        [string]$StdErrPath
    )
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    $psi.Arguments = $Arguments
    $psi.WorkingDirectory = $WorkingDirectory
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true

    foreach ($k in $ChildStripKeys) {
        if ($psi.EnvironmentVariables.ContainsKey($k)) {
            $psi.EnvironmentVariables.Remove($k)
        }
    }
    foreach ($entry in $EnvOverrides.GetEnumerator()) {
        $psi.EnvironmentVariables[[string]$entry.Key] = [string]$entry.Value
    }

    $proc = $null
    $outWriter = $null
    $errWriter = $null
    $outSub = $null
    $errSub = $null
    $started = $false

    try {
        $proc = New-Object System.Diagnostics.Process
        $proc.StartInfo = $psi

        $outWriter = New-Object System.IO.StreamWriter($StdOutPath, $false, (New-Object System.Text.UTF8Encoding($false)))
        $outWriter.AutoFlush = $true
        $errWriter = New-Object System.IO.StreamWriter($StdErrPath, $false, (New-Object System.Text.UTF8Encoding($false)))
        $errWriter.AutoFlush = $true

        $outSub = Register-ObjectEvent -InputObject $proc -EventName OutputDataReceived -MessageData $outWriter -Action {
            if ($EventArgs.Data -ne $null) { $Event.MessageData.WriteLine($EventArgs.Data) }
        }
        $errSub = Register-ObjectEvent -InputObject $proc -EventName ErrorDataReceived -MessageData $errWriter -Action {
            if ($EventArgs.Data -ne $null) { $Event.MessageData.WriteLine($EventArgs.Data) }
        }

        if (-not $proc.Start()) {
            throw "Failed to start process: $FilePath $Arguments"
        }
        $started = $true
        $proc.BeginOutputReadLine()
        $proc.BeginErrorReadLine()

        return [PSCustomObject]@{
            Process = $proc
            OutWriter = $outWriter
            ErrWriter = $errWriter
            OutSub = $outSub
            ErrSub = $errSub
        }
    } catch {
        if ($started -and $proc -ne $null) {
            try {
                if (-not $proc.HasExited) {
                    $proc.Kill()
                    [void]$proc.WaitForExit(3000)
                }
            } catch {}
        }
        Dispose-ChildResources -OutSub $outSub -ErrSub $errSub -OutWriter $outWriter -ErrWriter $errWriter -Process $proc
        throw
    }
}

function Stop-OwnedChildren {
    param(
        [System.Collections.ArrayList]$Handles,
        [int]$GracefulTimeoutMs = 2000,
        [int]$ForceTimeoutMs = 5000
    )
    for ($i = $Handles.Count - 1; $i -ge 0; $i--) {
        $h = $Handles[$i]
        try {
            if ($h.Process -ne $null -and -not $h.Process.HasExited) {
                # Attempt graceful close first (bounded timeout), then safe fallback kill on owned PID only.
                $closed = $false
                try {
                    if ($h.Process.CloseMainWindow()) {
                        $closed = $h.Process.WaitForExit($GracefulTimeoutMs)
                    }
                } catch {}
                if (-not $closed -and -not $h.Process.HasExited) {
                    $h.Process.Kill()
                    [void]$h.Process.WaitForExit($ForceTimeoutMs)
                }
            }
        } catch {}
        Dispose-ChildResources -OutSub $h.OutSub -ErrSub $h.ErrSub -OutWriter $h.OutWriter -ErrWriter $h.ErrWriter -Process $h.Process
    }
}

function Get-MonitoredProcessFailure {
    param(
        $CloudProcess,
        $DashboardProcess = $null
    )
    if ($CloudProcess -ne $null -and $CloudProcess.HasExited) {
        return "Cloud process exited unexpectedly (code=$($CloudProcess.ExitCode))."
    }
    if ($DashboardProcess -ne $null -and $DashboardProcess.HasExited) {
        return "Dashboard process exited unexpectedly (code=$($DashboardProcess.ExitCode))."
    }
    return $null
}

if ($LibraryOnly) {
    return
}

# ===========================================================================
# Main Launcher Execution
# ===========================================================================
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if ([string]::IsNullOrWhiteSpace($EnvFile)) {
    $EnvFile = Join-Path $RepoRoot ".env"
}

$ResolvedConfig = if ([System.IO.Path]::IsPathRooted($ConfigPath)) {
    $ConfigPath
} else {
    Join-Path $RepoRoot $ConfigPath
}

# --- 1. Validate config and enforce require_approval: true ---
if (-not (Test-Path $ResolvedConfig)) {
    Write-Error "Config file not found: $ResolvedConfig"
    exit 1
}
$RequireApproval = Test-ConfigRequiresApproval -Path $ResolvedConfig
if (-not $RequireApproval) {
    Write-Error "Refusing to launch fresh demo with require_approval disabled in '$ResolvedConfig'. Use configs/config.staging.yaml (require_approval: true)."
    exit 1
}

# --- 2. Load existing credentials (no key generation, no printing) ---
$CredResult = Read-AllowlistedEnvCredentials -Path $EnvFile -Allowlist $AllowedAuthKeys
$Creds = $CredResult.Values
$CredSources = $CredResult.Sources
$MissingKeys = @($AllowedAuthKeys | Where-Object { -not $Creds.ContainsKey($_) })
if ($MissingKeys.Count -gt 0) {
    Write-Error ("Missing required credential(s) in environment or '{0}': {1}. This launcher does not generate new API keys." -f $EnvFile, ($MissingKeys -join ", "))
    exit 1
}

# --- 3. Preflight port and Python checks BEFORE creating run directory ---
if (-not $DryRun -and -not (Test-Path $PythonExe)) {
    Write-Error "Virtualenv Python not found at '$PythonExe'."
    exit 1
}
if (-not (Test-LoopbackPortFree -TargetPort $Port)) {
    Write-Error "Port $Port is already in use on 127.0.0.1."
    exit 1
}
if (-not $NoDashboard -and -not (Test-LoopbackPortFree -TargetPort $DashboardPort)) {
    Write-Error "Dashboard port $DashboardPort is already in use on 127.0.0.1."
    exit 1
}

# --- 4. Create unique fresh run directory (never delete previous runs) ---
if ([string]::IsNullOrWhiteSpace($RunsRoot)) {
    $RunsRoot = Join-Path ([System.IO.Path]::GetTempPath()) "edge_cloud_fresh_demos"
}
$Stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMdd_HHmmss_fff")
$Suffix = New-RunSuffix
$RunId = "run_${Stamp}_${Suffix}"
$RunDir = Join-Path $RunsRoot $RunId
$LedgerDir = Join-Path $RunDir "ledgers"
$LogDir = Join-Path $RunDir "logs"

if (Test-Path $RunDir) {
    Write-Error "Run directory already exists (refusing to overwrite): $RunDir"
    exit 1
}
New-Item -ItemType Directory -Force -Path $LedgerDir, $LogDir | Out-Null

$LedgerPaths = [ordered]@{
    "S1" = (Join-Path $LedgerDir "edge_S1.db")
    "S2" = (Join-Path $LedgerDir "edge_S2.db")
    "S3" = (Join-Path $LedgerDir "edge_S3.db")
}
foreach ($sid in @("S1", "S2", "S3")) {
    if (Test-Path $LedgerPaths[$sid]) {
        Write-Error "Refusing to reuse existing ledger file for $sid`: $($LedgerPaths[$sid])"
        exit 1
    }
}

$CloudUrl = "http://127.0.0.1:$Port"
$DashboardUrl = "http://127.0.0.1:$DashboardPort"
$EnvPlan = Build-ChildEnvironments -Creds $Creds -ResolvedConfig $ResolvedConfig -CloudUrl $CloudUrl -DashboardPort $DashboardPort -LedgerDir $LedgerDir

# Write redacted manifest (ZERO secret values — key names only)
$Manifest = [ordered]@{
    "run_id" = $RunId
    "created_at_utc" = (Get-Date).ToUniversalTime().ToString("o")
    "run_dir" = $RunDir
    "ledger_dir" = $LedgerDir
    "log_dir" = $LogDir
    "ledger_paths" = $LedgerPaths
    "cloud_url" = $CloudUrl
    "dashboard_url" = if ($NoDashboard) { $null } else { $DashboardUrl }
    "config_path" = $ResolvedConfig
    "require_approval" = [bool]$RequireApproval
    "database_mode" = "in_memory"
    "database_url_cleared" = $true
    "dotenv_disabled" = $true
    "stripped_env_keys" = $ChildStripKeys
    "child_env_keys" = [ordered]@{
        "cloud" = @($EnvPlan.Cloud.Keys | Sort-Object)
        "S1" = @($EnvPlan.Edges["S1"].Keys | Sort-Object)
        "S2" = @($EnvPlan.Edges["S2"].Keys | Sort-Object)
        "S3" = @($EnvPlan.Edges["S3"].Keys | Sort-Object)
        "dashboard" = if ($NoDashboard) { @() } else { @($EnvPlan.Dashboard.Keys | Sort-Object) }
    }
    "days" = $Days
    "tick_seconds" = $TickSeconds
    "credential_names_loaded" = @($AllowedAuthKeys)
    "credential_sources" = [ordered]@{
        "ADMIN_API_KEY" = $CredSources["ADMIN_API_KEY"]
        "STORE_KEY_S1" = $CredSources["STORE_KEY_S1"]
        "STORE_KEY_S2" = $CredSources["STORE_KEY_S2"]
        "STORE_KEY_S3" = $CredSources["STORE_KEY_S3"]
    }
    "dry_run" = [bool]$DryRun
}
$ManifestPath = Join-Path $RunDir "run_manifest.json"
$ManifestJson = $Manifest | ConvertTo-Json -Depth 5
[System.IO.File]::WriteAllText($ManifestPath, $ManifestJson, (New-Object System.Text.UTF8Encoding($false)))

Write-Host "Fresh Day 1 demo run: $RunId"
Write-Host "Run directory       : $RunDir"
Write-Host "Config              : $ResolvedConfig (require_approval=$RequireApproval)"
Write-Host "Cloud URL           : $CloudUrl (in-memory store; Neon/DATABASE_URL disabled)"
Write-Host "Credentials         : loaded existing keys by name only (values never displayed)"

if ($DryRun) {
    Write-Host "DRY RUN complete. Manifest written: $ManifestPath"
    exit 0
}

# --- 5. Launch child processes with strict cleanup on any failure or Ctrl-C ---
$Owned = New-Object System.Collections.ArrayList
$dashHandle = $null
try {
    $env:PYTHON_DOTENV_DISABLED = "true"

    # A. Cloud service (local in-memory state store — DATABASE_URL intentionally empty)
    $cloudHandle = Start-IsolatedChild `
        -FilePath $PythonExe `
        -Arguments "-m uvicorn cloud_service.main:app --host 127.0.0.1 --port $Port" `
        -WorkingDirectory $RepoRoot `
        -EnvOverrides $EnvPlan.Cloud `
        -StdOutPath (Join-Path $LogDir "cloud.out.log") `
        -StdErrPath (Join-Path $LogDir "cloud.err.log")
    [void]$Owned.Add($cloudHandle)
    Write-Host "Started cloud API (PID=$($cloudHandle.Process.Id))"

    $healthy = $false
    for ($i = 0; $i -lt 45; $i++) {
        if ($cloudHandle.Process.HasExited) {
            break
        }
        try {
            $resp = Invoke-WebRequest -Uri "$CloudUrl/health" -TimeoutSec 2 -UseBasicParsing -ErrorAction Stop
            if ($resp.StatusCode -eq 200) {
                $body = $resp.Content | ConvertFrom-Json
                if ($body.status -eq "ok") {
                    Write-Host "Cloud ready on $CloudUrl (forecaster_trained=$($body.forecaster_trained))"
                    $healthy = $true
                    break
                }
            }
        } catch {
            Start-Sleep -Seconds 1
        }
    }
    if (-not $healthy) {
        Write-Error "Cloud failed readiness check. Inspect logs in: $LogDir"
        exit 1
    }

    # B. Three original edge agents against brand-new isolated ledgers (starts at Day 1)
    foreach ($sid in @("S1", "S2", "S3")) {
        $edgeHandle = Start-IsolatedChild `
            -FilePath $PythonExe `
            -Arguments "-m edge_service.main --store-id $sid --config `"$ResolvedConfig`" --cloud-url `"$CloudUrl`" --days $Days --tick-seconds $TickSeconds --ledger-path `"$($LedgerPaths[$sid])`"" `
            -WorkingDirectory $RepoRoot `
            -EnvOverrides $EnvPlan.Edges[$sid] `
            -StdOutPath (Join-Path $LogDir "edge_${sid}.out.log") `
            -StdErrPath (Join-Path $LogDir "edge_${sid}.err.log")
        [void]$Owned.Add($edgeHandle)
        Write-Host "Started edge $sid (PID=$($edgeHandle.Process.Id)) -> $($LedgerPaths[$sid])"
    }

    # C. Streamlit dashboard (ADMIN_API_KEY only)
    if (-not $NoDashboard) {
        $dashHandle = Start-IsolatedChild `
            -FilePath $PythonExe `
            -Arguments "-m streamlit run dashboard/app.py --server.headless true --server.address 127.0.0.1 --server.port $DashboardPort" `
            -WorkingDirectory $RepoRoot `
            -EnvOverrides $EnvPlan.Dashboard `
            -StdOutPath (Join-Path $LogDir "dashboard.out.log") `
            -StdErrPath (Join-Path $LogDir "dashboard.err.log")
        [void]$Owned.Add($dashHandle)
        Write-Host "Started dashboard on $DashboardUrl (PID=$($dashHandle.Process.Id))"
    }

    Write-Host "--------------------------------------------------------------"
    Write-Host "Run ID         : $RunId"
    Write-Host "Cloud API docs : $CloudUrl/docs"
    if (-not $NoDashboard) {
        Write-Host "Dashboard      : $DashboardUrl"
    }
    Write-Host "Manifest       : $ManifestPath"
    Write-Host "Press Ctrl-C to cleanly stop all spawned demo processes."
    Write-Host "Previous demo runs are never deleted automatically."
    Write-Host "--------------------------------------------------------------"

    while ($true) {
        Start-Sleep -Seconds 1
        $dashProc = if ($dashHandle -ne $null) { $dashHandle.Process } else { $null }
        $failure = Get-MonitoredProcessFailure -CloudProcess $cloudHandle.Process -DashboardProcess $dashProc
        if ($failure -ne $null) {
            Write-Warning "$failure Stopping demo."
            break
        }
    }
} finally {
    Write-Host "Stopping spawned demo processes..."
    Stop-OwnedChildren -Handles $Owned
    Write-Host "Stopped. Demo run artifacts retained at: $RunDir"
}
