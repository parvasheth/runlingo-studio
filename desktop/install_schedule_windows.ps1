# Registers a Windows Scheduled Task for Runlingo's weekly Garmin sync: Sundays at 9:00 PM.
$ErrorActionPreference = "Stop"
$Studio = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PyVenv = Join-Path $Studio ".venv\Scripts\python.exe"
$Py = if (Test-Path $PyVenv) { $PyVenv } else { (Get-Command python).Source }
$Script = Join-Path $Studio "desktop\refresh_all.py"

$Action = New-ScheduledTaskAction -Execute $Py -Argument "`"$Script`" --trigger weekly_taskscheduler" -WorkingDirectory $Studio
$Trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At 9:00PM
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

Register-ScheduledTask -TaskName "RunlingoWeeklyGarminSync" -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
Write-Host "[OK] Registered Windows task 'RunlingoWeeklyGarminSync' (Every Sunday 9:00 PM, StartWhenAvailable)."
