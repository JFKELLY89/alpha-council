# Alpha Council launcher with a liveness-based no-duplicate guard (F15 + F25).
#
# Safe to run any number of times from any trigger (logon, scheduled task,
# by hand).
#
# F25 (2026-12-26): liveness now means the SCHEDULER BEACON, not the DB
# mtime. The Dec 22-25 freeze proved the old proxy wrong twice over: the
# 5-minute position monitor kept the DB fresh in every awake window while
# Modern Standby + the misfire grace silently skipped four days of trading
# jobs, so the guard protected a desk that never scanned. The event loop
# now rewrites data\scheduler_heartbeat.txt every 60 s (alpha_council/
# liveness.py); a beacon that stays stale while the machine is awake means
# the loop is wedged, and the desk is killed and replaced. A stale beacon
# is re-checked once after 90 s so a desk that THAWED seconds ago (its
# first post-wake tick still pending) is never shot by mistake.
#
# Registered on the operator's machine as:
#   - a Startup-folder shortcut (fires at logon)
#   - scheduled task "AlphaCouncilDesk" (weekdays 07:20 ET)

$repo = "C:\Users\LAPTOP\Documents\alpha-council"
$beacon = "$repo\data\scheduler_heartbeat.txt"
$beaconStaleMinutes = 10
$dbStaleMinutes = 90   # fallback only, for a pre-F25 build with no beacon

function Test-DeskFresh {
    if (Test-Path $beacon) {
        $age = ((Get-Date) - (Get-Item $beacon).LastWriteTime).TotalMinutes
        if ($age -le $beaconStaleMinutes) {
            return @{ fresh = $true; why = "beacon $([math]::Round($age,1)) min old" }
        }
        return @{ fresh = $false; why = "scheduler beacon stale ($([math]::Round($age,1)) min > $beaconStaleMinutes)" }
    }
    # No beacon: old build. Fall back to the DB-mtime proxy (F15).
    $newest = Get-ChildItem "$repo\data\alpha_council.db*" -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($newest -and ($newest.LastWriteTime -gt (Get-Date).AddMinutes(-$dbStaleMinutes))) {
        return @{ fresh = $true; why = "no beacon; DB fresh (pre-F25 build)" }
    }
    return @{ fresh = $false; why = "no beacon and DB stale (> $dbStaleMinutes min)" }
}

$running = Get-CimInstance Win32_Process |
    Where-Object { $_.CommandLine -like '*run_alpha_council*' -and $_.Name -like '*python*' }
if ($running) {
    $check = Test-DeskFresh
    if (-not $check.fresh) {
        # Maybe the machine woke seconds ago and the pulse has not ticked
        # yet. Give it one tick interval plus slack, then look again.
        Start-Sleep -Seconds 90
        $check = Test-DeskFresh
    }
    if ($check.fresh) {
        Write-Output "desk already running (PID $($running[0].ProcessId)); $($check.why); nothing to do"
        exit 0
    }
    Write-Output "desk wedged: $($check.why); replacing"
    Set-Content -Path "$repo\data\guard_replaced.txt" `
        -Value "$(Get-Date -Format o) $($check.why)" -Encoding utf8
    Get-CimInstance Win32_Process |
        Where-Object { $_.CommandLine -and ($_.CommandLine -match 'run_alpha_council|alpaca-mcp-server') } |
        ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop } catch {} }
    Start-Sleep -Seconds 3
}

$stamp = Get-Date -Format "yyyyMMdd_HHmm"
Start-Process -FilePath "uv" `
    -ArgumentList "run", "python", "scripts/run_alpha_council.py", "--max-trades", "25" `
    -WorkingDirectory $repo `
    -WindowStyle Hidden `
    -RedirectStandardOutput "$repo\data\run_$stamp.log" `
    -RedirectStandardError "$repo\data\run_$stamp.err.log"
Write-Output "desk started; log data\run_$stamp.log"
