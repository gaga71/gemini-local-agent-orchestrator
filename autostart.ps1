<#
.SYNOPSIS
  Register / remove / inspect a Task Scheduler task that starts the public server at logon.

.DESCRIPTION
  -Install    Registers the task "gemini-local-agent-orchestrator" for the current user. At logon (30 s delay) it runs:
                powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File <here>\start-public.ps1
                  -WorkspaceRoot <WorkspaceRoot> [-EnableGpt [-GptAutoStart]] [-EnableAgy [-AgyAutoStart]]
                  [-Notify] -LogFile <here>\logs\public-server.log
              By default only Claude Code is enabled and notifications are off; -EnableGpt / -GptAutoStart /
              -EnableAgy / -AgyAutoStart / -Notify are passed to the task only when you give them to -Install.
              Runs only while you are logged on (Interactive, not elevated), so the DPAPI-protected config can be
              decrypted (same Windows user) and no password is stored in Task Scheduler.
              No time limit; a second copy is not started while one runs; restarted up to 3 times (every
              1 minute) when the task fails; also starts / keeps running on battery.
              Re-running -Install replaces the task (for example to change -WorkspaceRoot or the GPT switches).
              The task is not started now; use Start-ScheduledTask (printed below) or log on again.
  -Uninstall  Removes the task (and a task registered under the old name "gemini-sample-bridge", if any).
              A server that is already running is left alone (stop it yourself).
  -Status     Shows the task state, whether port 8766 is listening (and by which process), and the last
              20 lines of logs\public-server.log.
  -WorkspaceRoot <folder>
              Folder for direct-edit mode (required with -Install, e.g. C:\workspace). Must exist at -Install.
  -EnableGpt  (-Install only, optional) Also enable the Codex (GPT) worker in the task. GPT jobs then wait
              for local approval with job_admin.py unless -GptAutoStart is also given.
  -GptAutoStart
              (-Install only, optional; requires -EnableGpt) GPT jobs start without local approval.
              WARNING: Codex's sandbox can READ files outside the workspace, so anyone holding a token could
              then have GPT read other files your Windows user can read (credentials too).
  -EnableAgy  (-Install only, optional) Also enable the Antigravity CLI (engine="agy", Gemini) worker in the task.
              agy jobs then wait for local approval with job_admin.py unless -AgyAutoStart is also given.
              The task finds agy through MCP_AGY_PATH (absolute path; set it as a user environment variable) or
              agy on PATH.
  -AgyAutoStart
              (-Install only, optional; requires -EnableAgy) agy jobs start without local approval.
              WARNING: the Antigravity CLI may READ files outside the workspace, so anyone holding a token could
              then have it read other files your Windows user can read.
  -Notify     (-Install only, optional) Windows toast notifications (start-public.ps1 -Notify,
              MCP_NOTIFY_ENABLED=1): a job waits for local approval, or a job that took 30 s or more succeeded,
              failed or expired. Only state, engine / mode, label, job_id prefix, reason and duration are shown.

.EXAMPLE
  .\autostart.ps1 -Install -WorkspaceRoot C:\workspace
  .\autostart.ps1 -Install -WorkspaceRoot C:\workspace -Notify
  .\autostart.ps1 -Install -WorkspaceRoot C:\workspace -EnableGpt
  .\autostart.ps1 -Install -WorkspaceRoot C:\workspace -EnableGpt -GptAutoStart
  .\autostart.ps1 -Install -WorkspaceRoot C:\workspace -EnableAgy
  .\autostart.ps1 -Install -WorkspaceRoot C:\workspace -EnableAgy -AgyAutoStart
  .\autostart.ps1 -Status
  .\autostart.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [switch] $Install,
    [switch] $Uninstall,
    [switch] $Status,
    [string] $WorkspaceRoot = '',
    [switch] $EnableGpt,
    [switch] $GptAutoStart,
    [switch] $EnableAgy,
    [switch] $AgyAutoStart,
    [switch] $Notify
)

$ErrorActionPreference = 'Stop'

$Root = $PSScriptRoot
$TaskName = 'gemini-local-agent-orchestrator'
$LegacyTaskName = 'gemini-sample-bridge'   # name used by older versions of this script
$StartScript = Join-Path $Root 'start-public.ps1'
$Python = Join-Path $Root '.venv\Scripts\python.exe'
$StorePath = Join-Path $Root '.private\public-config.dpapi'
$LogDir = Join-Path $Root 'logs'
$LogFile = Join-Path $LogDir 'public-server.log'
$Port = 8766

function Get-Listeners {
    # Returns objects with Address / ProcessId / ProcessName for TCP listeners on $Port (empty if none).
    $result = @()
    try {
        $conns = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
        foreach ($c in $conns) {
            $procName = '?'
            try { $procName = (Get-Process -Id $c.OwningProcess -ErrorAction Stop).ProcessName } catch { }
            $result += [pscustomobject]@{
                Address = "$($c.LocalAddress):$($c.LocalPort)"; ProcessId = $c.OwningProcess; ProcessName = $procName
            }
        }
    } catch {
        # Fallback when Get-NetTCPConnection is unavailable.
        $lines = @(netstat -ano -p TCP 2>$null | Select-String -Pattern (":{0}\s+\S+\s+LISTENING\s+(\d+)" -f $Port))
        foreach ($line in $lines) {
            $parts = ($line.Line.Trim() -split '\s+')
            $procId = [int]$parts[-1]
            $procName = '?'
            try { $procName = (Get-Process -Id $procId -ErrorAction Stop).ProcessName } catch { }
            $result += [pscustomobject]@{ Address = $parts[1]; ProcessId = $procId; ProcessName = $procName }
        }
    }
    return $result
}

$selected = @($Install, $Uninstall, $Status) | Where-Object { $_ }
if (@($selected).Count -ne 1) {
    Write-Host 'Usage: .\autostart.ps1 -Install -WorkspaceRoot C:\workspace [-EnableGpt [-GptAutoStart]] [-EnableAgy [-AgyAutoStart]] [-Notify] | -Uninstall | -Status'
    Write-Host '  (specify exactly one of -Install / -Uninstall / -Status; see Get-Help .\autostart.ps1 -Detailed)'
    exit 2
}
if (($EnableGpt -or $GptAutoStart -or $EnableAgy -or $AgyAutoStart -or $Notify) -and -not $Install) {
    Write-Host '-EnableGpt / -GptAutoStart / -EnableAgy / -AgyAutoStart / -Notify can only be used with -Install.'
    exit 2
}
if ($GptAutoStart -and -not $EnableGpt) {
    Write-Host '-GptAutoStart requires -EnableGpt (for example: -Install -WorkspaceRoot C:\workspace -EnableGpt -GptAutoStart).'
    exit 2
}
if ($AgyAutoStart -and -not $EnableAgy) {
    Write-Host '-AgyAutoStart requires -EnableAgy (for example: -Install -WorkspaceRoot C:\workspace -EnableAgy -AgyAutoStart).'
    exit 2
}

if ($Install) {
    if (-not (Test-Path -LiteralPath $StartScript -PathType Leaf)) { throw "start-public.ps1 not found: $StartScript" }
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        throw 'Python venv not found (.venv\Scripts\python.exe). Create it first (see README).'
    }
    if (-not (Test-Path -LiteralPath $StorePath -PathType Leaf)) {
        throw 'No saved config (.private\public-config.dpapi). Run .\setup-public.ps1 first.'
    }
    if (-not $WorkspaceRoot) { throw '-WorkspaceRoot must not be empty.' }
    $ws = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($WorkspaceRoot)
    if ($ws.Length -gt 3) { $ws = $ws.TrimEnd('\') }
    if (-not (Test-Path -LiteralPath $ws -PathType Container)) { throw "WorkspaceRoot folder not found: $ws" }
    if ($ws.Contains('"') -or $Root.Contains('"')) { throw 'Paths must not contain double quotes.' }
    if (-not (Test-Path -LiteralPath $LogDir -PathType Container)) {
        New-Item -ItemType Directory -Path $LogDir | Out-Null
    }

    $user = "$env:USERDOMAIN\$env:USERNAME"
    $switchArgs = ''
    if ($EnableGpt) { $switchArgs += '-EnableGpt ' }
    if ($GptAutoStart) { $switchArgs += '-GptAutoStart ' }
    if ($EnableAgy) { $switchArgs += '-EnableAgy ' }
    if ($AgyAutoStart) { $switchArgs += '-AgyAutoStart ' }
    if ($Notify) { $switchArgs += '-Notify ' }
    $arguments = ('-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}" -WorkspaceRoot "{1}" ' +
                  '{2}-LogFile "{3}"') -f $StartScript, $ws, $switchArgs, $LogFile
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments -WorkingDirectory $Root
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $trigger.Delay = 'PT30S'
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $task = New-ScheduledTask -Action $action -Trigger $trigger -Principal $principal -Settings $settings `
        -Description 'gemini-local-agent-orchestrator public MCP server (start-public.ps1, direct-edit mode) at logon'
    Register-ScheduledTask -TaskName $TaskName -InputObject $task -Force | Out-Null

    Write-Host "Registered task '$TaskName' (runs at logon of $user, 30 s delay)."
    if ($null -ne (Get-ScheduledTask -TaskName $LegacyTaskName -ErrorAction SilentlyContinue)) {
        Write-Host "  WARNING   : a task with the old name '$LegacyTaskName' is also registered; both would start at logon." -ForegroundColor Yellow
        Write-Host "              Remove it with: Unregister-ScheduledTask -TaskName $LegacyTaskName -Confirm:`$false"
    }
    Write-Host "  workspace : $ws"
    Write-Host "  log       : $LogFile"
    if ($GptAutoStart) {
        Write-Host '  GPT       : enabled, auto-start (no local approval)'
        Write-Host '  WARNING   : -GptAutoStart is on: GPT jobs start without approval and can read files outside the workspace.' -ForegroundColor Yellow
    } elseif ($EnableGpt) {
        Write-Host '  GPT       : enabled, jobs wait for local approval (job_admin.py approve <job_id>)'
    } else {
        Write-Host '  GPT       : disabled (Claude Code only; add -EnableGpt to enable it)'
    }
    if ($AgyAutoStart) {
        Write-Host '  agy       : enabled, auto-start (no local approval)'
        Write-Host '  WARNING   : -AgyAutoStart is on: agy jobs start without approval and may read files outside the workspace.' -ForegroundColor Yellow
    } elseif ($EnableAgy) {
        Write-Host '  agy       : enabled, jobs wait for local approval (job_admin.py approve <job_id>)'
    } else {
        Write-Host '  agy       : disabled (add -EnableAgy to enable the Antigravity CLI)'
    }
    if ($Notify) {
        Write-Host '  notify    : on (Windows toast: approval needed; jobs of 30 s or more succeeded / failed / expired)'
    } else {
        Write-Host '  notify    : off (add -Notify to enable Windows toast notifications)'
    }
    $listeners = @(Get-Listeners)
    if ($listeners.Count -gt 0) {
        Write-Host ("  Port {0} is already in use ({1})." -f $Port,
            (($listeners | ForEach-Object { "$($_.ProcessName) pid $($_.ProcessId)" }) -join ', '))
        Write-Host '  Stop that server before starting the task, or the task will fail to listen.'
    }
    Write-Host "Start it now : Start-ScheduledTask -TaskName $TaskName"
    Write-Host 'Check        : .\autostart.ps1 -Status'
    exit 0
}

if ($Uninstall) {
    $removed = 0
    foreach ($name in @($TaskName, $LegacyTaskName)) {
        if ($null -eq (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue)) { continue }
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
        Write-Host "Removed task '$name'."
        $removed++
    }
    if ($removed -eq 0) {
        Write-Host "Task '$TaskName' is not registered."
        exit 0
    }
    $listeners = @(Get-Listeners)
    if ($listeners.Count -gt 0) {
        Write-Host ("A server is still listening on port {0} ({1}); it was not stopped." -f $Port,
            (($listeners | ForEach-Object { "$($_.ProcessName) pid $($_.ProcessId)" }) -join ', '))
    }
    exit 0
}

# -Status
$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($null -eq $existing) {
    Write-Host "Task      : '$TaskName' is not registered"
} else {
    $info = Get-ScheduledTaskInfo -TaskName $TaskName
    Write-Host "Task      : $TaskName  state=$($existing.State)"
    Write-Host ("  last run    : {0}  result=0x{1:X8}" -f $info.LastRunTime, [uint32]$info.LastTaskResult)
    Write-Host "  next run    : $($info.NextRunTime)"
    if ($existing.Actions.Count -gt 0) { Write-Host "  arguments   : $($existing.Actions[0].Arguments)" }
}
if ($null -ne (Get-ScheduledTask -TaskName $LegacyTaskName -ErrorAction SilentlyContinue)) {
    Write-Host "Legacy    : a task with the old name '$LegacyTaskName' is still registered (remove it with -Uninstall)" -ForegroundColor Yellow
}
$listeners = @(Get-Listeners)
if ($listeners.Count -eq 0) {
    Write-Host "Port $Port : not listening"
} else {
    foreach ($l in $listeners) {
        Write-Host "Port $Port : listening on $($l.Address)  ($($l.ProcessName) pid $($l.ProcessId))"
    }
}
if (Test-Path -LiteralPath $LogFile -PathType Leaf) {
    Write-Host "Log       : $LogFile (last 20 lines)"
    Get-Content -LiteralPath $LogFile -Tail 20 -Encoding UTF8 | ForEach-Object { Write-Host "  $_" }
} else {
    Write-Host "Log       : $LogFile (not created yet)"
}
exit 0
