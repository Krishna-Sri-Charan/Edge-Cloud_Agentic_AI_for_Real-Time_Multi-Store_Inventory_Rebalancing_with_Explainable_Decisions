<#
.SYNOPSIS
    Start an isolated local demo: cloud + 3 edge nodes + optional Streamlit dashboard.

.DESCRIPTION
    Windows PowerShell 5.1+ compatible launcher for Edge-Cloud Inventory Rebalancing.
    - Creates an isolated temporary workspace in the OS temp directory by default
      so repository data/ ledgers remain untouched.
    - Generates distinct ephemeral ADMIN_API_KEY and STORE_KEY_<id> values per run
      and passes ONLY least-privilege keys to each child process via ProcessStartInfo
      (never printed to console or log files).
    - Fails loudly if sales_history.csv or forecaster.joblib is missing; never runs
      data generation or model training.
    - Cleans up ONLY processes spawned by this script on exit or Ctrl-C.
#>

[CmdletBinding()]
param(
    [ValidateRange(1, 365)]
    [int]$Days = 30,

    [ValidateRange(0.1, 60.0)]
    [double]$TickSeconds = 2.0,

    [ValidateRange(1024, 65535)]
    [int]$Port = 8000,

    [switch]$RequireApproval,
    [switch]$NoDashboard,
    [switch]$KeepWorkDir,
    [string]$WorkDir = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$SalesHistory = Join-Path $RepoRoot "data\sales_history.csv"
$ModelArtifact = Join-Path $RepoRoot "ml_models\artifacts\forecaster.joblib"
$BaseConfig = Join-Path $RepoRoot "configs\config.yaml"

function New-EphemeralSecret {
    $bytes = New-Object byte[] 16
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

function Start-IsolatedProcess {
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

    # Remove any inherited secrets before injecting least-privilege per-child keys.
    $secretKeys = @("API_KEY", "ADMIN_API_KEY", "DATABASE_URL", "STORE_KEY_S1", "STORE_KEY_S2", "STORE_KEY_S3")
    foreach ($k in $secretKeys) {
        if ($psi.EnvironmentVariables.ContainsKey($k)) {
            $psi.EnvironmentVariables.Remove($k)
        }
    }
    foreach ($entry in $EnvOverrides.GetEnumerator()) {
        $psi.EnvironmentVariables[[string]$entry.Key] = [string]$entry.Value
    }

    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi

    $outWriter = New-Object System.IO.StreamWriter($StdOutPath, $false, (New-Object System.Text.UTF8Encoding($false)))
    $outWriter.AutoFlush = $true
    $errWriter = New-Object System.IO.StreamWriter($StdErrPath, $false, (New-Object System.Text.UTF8Encoding($false)))
    $errWriter.AutoFlush = $true

    $outSub = Register-ObjectEvent -InputObject $proc -EventName OutputDataReceived -MessageData $outWriter -Action {
        if ($EventArgs.Data -ne $null) {
            $Event.MessageData.WriteLine($EventArgs.Data)
        }
    }
    $errSub = Register-ObjectEvent -InputObject $proc -EventName ErrorDataReceived -MessageData $errWriter -Action {
        if ($EventArgs.Data -ne $null) {
            $Event.MessageData.WriteLine($EventArgs.Data)
        }
    }

    if (-not $proc.Start()) {
        throw "Failed to start process: $FilePath $Arguments"
    }
    $proc.BeginOutputReadLine()
    $proc.BeginErrorReadLine()

    return [PSCustomObject]@{
        Process = $proc
        OutWriter = $outWriter
        ErrWriter = $errWriter
        OutSub = $outSub
        ErrSub = $errSub
    }
}

function Stop-OwnedProcesses {
    param([System.Collections.ArrayList]$Handles)
    for ($i = $Handles.Count - 1; $i -ge 0; $i--) {
        $h = $Handles[$i]
        try {
            if ($h.Process -ne $null -and -not $h.Process.HasExited) {
                $h.Process.Kill()
                [void]$h.Process.WaitForExit(5000)
            }
        } catch {}
        try { if ($h.OutSub -ne $null) { Unregister-Event -SubscriptionId $h.OutSub.Id -ErrorAction SilentlyContinue } } catch {}
        try { if ($h.ErrSub -ne $null) { Unregister-Event -SubscriptionId $h.ErrSub.Id -ErrorAction SilentlyContinue } } catch {}
        try { if ($h.OutWriter -ne $null) { $h.OutWriter.Dispose() } } catch {}
        try { if ($h.ErrWriter -ne $null) { $h.ErrWriter.Dispose() } } catch {}
        try { if ($h.Process -ne $null) { $h.Process.Dispose() } } catch {}
    }
}

# --- Pre-flight checks (never generate data or retrain models) ---
if (-not (Test-Path $PythonExe)) {
    Write-Error "Virtualenv Python not found at '$PythonExe'. Create .venv and install requirements first."
    exit 1
}
if (-not (Test-Path $SalesHistory)) {
    Write-Error "Missing '$SalesHistory'. Generate it manually with: python -m simulation.generate_data"
    exit 1
}
if (-not (Test-Path $ModelArtifact)) {
    Write-Error "Missing '$ModelArtifact'. Train it manually with: python -m ml_models.train_forecaster"
    exit 1
}
if (-not (Test-LoopbackPortFree -TargetPort $Port)) {
    Write-Error "Port $Port is already in use on 127.0.0.1. Choose a different -Port."
    exit 1
}

# --- Isolated temporary workspace ---
$createdTemp = $false
if ([string]::IsNullOrWhiteSpace($WorkDir)) {
    $stamp = (Get-Date).ToString("yyyyMMdd_HHmmss")
    $suffix = (New-EphemeralSecret).Substring(0, 6)
    $WorkDir = Join-Path ([System.IO.Path]::GetTempPath()) "inventory_rebal_demo_${stamp}_${suffix}"
    $createdTemp = $true
}
$LedgerDir = Join-Path $WorkDir "ledgers"
$LogDir = Join-Path $WorkDir "logs"
New-Item -ItemType Directory -Force -Path $LedgerDir, $LogDir | Out-Null

$ConfigPath = $BaseConfig
if ($RequireApproval) {
    $TempConfig = Join-Path $WorkDir "config.yaml"
    $rawCfg = [System.IO.File]::ReadAllText($BaseConfig, [System.Text.Encoding]::UTF8)
    $updatedCfg = $rawCfg -replace "(?m)^(\s*require_approval:\s*)false\b", "`${1}true"
    [System.IO.File]::WriteAllText($TempConfig, $updatedCfg, (New-Object System.Text.UTF8Encoding($false)))
    $ConfigPath = $TempConfig
}

$CloudDbPath = (Join-Path $WorkDir "cloud_state.db") -replace "\\", "/"
$DatabaseUrl = "sqlite:///$CloudDbPath"
$CloudUrl = "http://127.0.0.1:$Port"

# Ephemeral distinct secrets (never echoed or written to disk)
$AdminKey = New-EphemeralSecret
$StoreKeys = @{
    "S1" = (New-EphemeralSecret)
    "S2" = (New-EphemeralSecret)
    "S3" = (New-EphemeralSecret)
}

$Owned = New-Object System.Collections.ArrayList
try {
    Write-Host "Starting isolated local demo in: $WorkDir"
    if ($RequireApproval) {
        Write-Host "Approval workflow: ENABLED (temp config copy; configs/config.yaml untouched)"
    } else {
        Write-Host "Approval workflow: default (require_approval: false)"
    }

    # 1. Cloud service
    $cloudEnv = @{
        "ENVIRONMENT" = "production"
        "CONFIG_PATH" = $ConfigPath
        "DATABASE_URL" = $DatabaseUrl
        "DB_AUTO_MIGRATE" = "true"
        "ADMIN_API_KEY" = $AdminKey
        "STORE_KEY_S1" = $StoreKeys["S1"]
        "STORE_KEY_S2" = $StoreKeys["S2"]
        "STORE_KEY_S3" = $StoreKeys["S3"]
        "CORS_ORIGINS" = "http://localhost:8501,http://127.0.0.1:8501"
        "LOG_FORMAT" = "json"
        "LOG_LEVEL" = "INFO"
        "NO_PROXY" = "127.0.0.1,localhost"
    }
    $cloudHandle = Start-IsolatedProcess `
        -FilePath $PythonExe `
        -Arguments "-m uvicorn cloud_service.main:app --host 127.0.0.1 --port $Port" `
        -WorkingDirectory $RepoRoot `
        -EnvOverrides $cloudEnv `
        -StdOutPath (Join-Path $LogDir "cloud.out.log") `
        -StdErrPath (Join-Path $LogDir "cloud.err.log")
    [void]$Owned.Add($cloudHandle)

    # 2. Wait for /health HTTP 200 and X-Request-ID
    $healthy = $false
    for ($i = 0; $i -lt 30; $i++) {
        try {
            $resp = Invoke-WebRequest -Uri "$CloudUrl/health" -TimeoutSec 2 -UseBasicParsing -ErrorAction Stop
            $body = $resp.Content | ConvertFrom-Json
            if ($resp.StatusCode -eq 200 -and $body.status -eq "ok") {
                $reqId = $resp.Headers["X-Request-ID"]
                Write-Host "Cloud ready on $CloudUrl (forecaster_trained=$($body.forecaster_trained), X-Request-ID=$reqId)"
                $healthy = $true
                break
            }
        } catch {
            Start-Sleep -Seconds 1
        }
    }
    if (-not $healthy) {
        Write-Host "Cloud failed readiness check. Recent cloud.err.log:"
        $errFile = Join-Path $LogDir "cloud.err.log"
        if (Test-Path $errFile) {
            Get-Content $errFile -Tail 25 | ForEach-Object { Write-Host "  $_" }
        }
        exit 1
    }

    # 3. Three independent edge nodes (strict least privilege: own STORE_KEY only)
    foreach ($sid in @("S1", "S2", "S3")) {
        $ledgerPath = Join-Path $LedgerDir "edge_${sid}.db"
        $edgeEnv = @{
            "CLOUD_URL" = $CloudUrl
            "CONFIG_PATH" = $ConfigPath
            "EDGE_PERSIST_LEDGER" = "true"
            "EDGE_LEDGER_DIR" = $LedgerDir
            "LOG_FORMAT" = "text"
            "LOG_LEVEL" = "INFO"
            "NO_PROXY" = "127.0.0.1,localhost"
        }
        $edgeEnv["STORE_KEY_$sid"] = $StoreKeys[$sid]

        $edgeHandle = Start-IsolatedProcess `
            -FilePath $PythonExe `
            -Arguments "-m edge_service.main --store-id $sid --days $Days --tick-seconds $TickSeconds --ledger-path `"$ledgerPath`"" `
            -WorkingDirectory $RepoRoot `
            -EnvOverrides $edgeEnv `
            -StdOutPath (Join-Path $LogDir "edge_${sid}.out.log") `
            -StdErrPath (Join-Path $LogDir "edge_${sid}.err.log")
        [void]$Owned.Add($edgeHandle)
        Write-Host "Started edge $sid (PID=$($edgeHandle.Process.Id))"
    }

    # 4. Optional Streamlit dashboard (receives ADMIN_API_KEY only, not STORE_KEY_*)
    if (-not $NoDashboard) {
        $dashEnv = @{
            "CLOUD_URL" = $CloudUrl
            "CONFIG_PATH" = $ConfigPath
            "ADMIN_API_KEY" = $AdminKey
            "DASHBOARD_TIMEOUT_SECONDS" = "30.0"
            "NO_PROXY" = "127.0.0.1,localhost"
        }
        $dashHandle = Start-IsolatedProcess `
            -FilePath $PythonExe `
            -Arguments "-m streamlit run dashboard/app.py --server.headless true" `
            -WorkingDirectory $RepoRoot `
            -EnvOverrides $dashEnv `
            -StdOutPath (Join-Path $LogDir "dashboard.out.log") `
            -StdErrPath (Join-Path $LogDir "dashboard.err.log")
        [void]$Owned.Add($dashHandle)
        Write-Host "Started dashboard on http://localhost:8501 (PID=$($dashHandle.Process.Id))"
    }

    Write-Host "--------------------------------------------------------------"
    Write-Host "Cloud API docs : $CloudUrl/docs"
    if (-not $NoDashboard) {
        Write-Host "Dashboard      : http://localhost:8501"
    }
    Write-Host "Logs folder    : $LogDir"
    Write-Host "Credentials    : ephemeral per-run keys injected (not printed)"
    Write-Host "Demo tip       : stop one edge PID to observe the STALE banner"
    Write-Host "Press Ctrl-C to stop all owned demo processes cleanly."
    Write-Host "--------------------------------------------------------------"

    while ($true) {
        $aliveEdges = 0
        for ($idx = 1; $idx -le 3; $idx++) {
            if (-not $Owned[$idx].Process.HasExited) {
                $aliveEdges++
            }
        }
        if ($aliveEdges -eq 0 -and $NoDashboard) {
            break
        }
        Start-Sleep -Seconds 1
    }
} finally {
    Write-Host "Stopping owned demo processes..."
    Stop-OwnedProcesses -Handles $Owned
    if ($createdTemp -and -not $KeepWorkDir -and (Test-Path $WorkDir)) {
        for ($attempt = 0; $attempt -lt 3; $attempt++) {
            try {
                Remove-Item -Path $WorkDir -Recurse -Force -ErrorAction Stop
                break
            } catch {
                Start-Sleep -Milliseconds 300
            }
        }
    } elseif (Test-Path $WorkDir) {
        Write-Host "Workspace retained at: $WorkDir"
    }
}
