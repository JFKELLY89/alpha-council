# F26: runs the external watchdog once. Registered as the scheduled task
# AlphaCouncilWatchdog (weekdays 10:00 ET, repeating every 30 min until
# 16:00, StartWhenAvailable). Read-only against the desk; one alert
# email per day at most. See scripts/watchdog.py for the logic.
$ErrorActionPreference = "Continue"
Set-Location (Split-Path $PSScriptRoot -Parent)
& uv run python -I scripts/watchdog.py 2>&1 | ForEach-Object {
    # stray output (uv resolver notes, tracebacks) lands in the same log
    # the watchdog itself writes, so nothing disappears into Task Scheduler
    Add-Content -Path "data\watchdog.log" -Value "$_" -Encoding utf8
}
exit 0
