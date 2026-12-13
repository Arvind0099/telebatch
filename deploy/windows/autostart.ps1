<#
.SYNOPSIS
Starts TeleBatch with Windows and keeps it running after you sign out of Remote Desktop.

.DESCRIPTION
Registers the scheduled task "TeleBatch". It runs deploy\windows\start.ps1 when
the computer starts, whether you are signed in or not, without storing your
password ("S4U": the task has your account's rights on this computer, but none
on network shares). It has no time limit (Task Scheduler stops tasks after
3 days unless told otherwise) and is started again a minute after a failure.
The log is in data\telebatch.log; the dashboard keeps working as before.

Run it from an elevated PowerShell (right-click, "Run as administrator").

.PARAMETER OpenPort
Also lets other computers reach the dashboard on this TCP port (Windows
Firewall). Plain HTTP: prefer HTTPS through a proxy (docs\DEPLOY.md), or -From.

.PARAMETER From
With -OpenPort: only these addresses, e.g. 203.0.113.7 or 203.0.113.0/24.

.PARAMETER Remove
Removes the task and the firewall rules this script made.

.PARAMETER User
The account the task runs as (default: you).

.PARAMETER Venv
The virtual environment from install.ps1 -Venv (default: .venv in the project folder).

.EXAMPLE
powershell -ExecutionPolicy Bypass -File deploy\windows\autostart.ps1

.EXAMPLE
powershell -ExecutionPolicy Bypass -File deploy\windows\autostart.ps1 -OpenPort 8080 -From 203.0.113.7

.EXAMPLE
powershell -ExecutionPolicy Bypass -File deploy\windows\autostart.ps1 -Remove

.EXAMPLE
powershell -ExecutionPolicy Bypass -File deploy\windows\autostart.ps1 -WhatIf
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [int]$OpenPort = 0,
    [string[]]$From = @('Any'),
    [switch]$Remove,
    [string]$User = "$env:USERDOMAIN\$env:USERNAME",
    [string]$Venv = '',
    [string]$TaskName = 'TeleBatch'
)

$ErrorActionPreference = 'Stop'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$start = Join-Path $PSScriptRoot 'start.ps1'
$rulePrefix = 'TeleBatch-dashboard-'
if (-not $Venv) { $Venv = Join-Path $Root '.venv' }
$Venv = $Venv.TrimEnd('\')  # a trailing \ would escape the closing quote below

$identity = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
$admin = $identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin -and -not $WhatIfPreference) {
    throw 'Run it from an elevated PowerShell: right-click PowerShell, "Run as administrator".'
}

function Remove-Rules {
    $rules = @(Get-NetFirewallRule -ErrorAction SilentlyContinue | Where-Object { $_.Name -like "$rulePrefix*" })
    foreach ($rule in $rules) {
        if ($PSCmdlet.ShouldProcess($rule.DisplayName, 'Remove firewall rule')) { Remove-NetFirewallRule -Name $rule.Name }
    }
}

if ($Remove) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        if ($PSCmdlet.ShouldProcess($TaskName, 'Stop and remove scheduled task')) {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        }
    }
    Remove-Rules
    if (-not $WhatIfPreference) { Write-Host "Removed. TeleBatch no longer starts by itself." -ForegroundColor Green }
    exit 0
}

if (-not (Test-Path (Join-Path $Venv 'Scripts\python.exe'))) {
    throw "No $Venv yet: run deploy\windows\install.ps1 first."
}

# The task: PowerShell runs start.ps1 hidden. start.ps1 starts TeleBatch again
# after an error, and ends it when the task is stopped (it holds it in a job).
$arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$start`" -Venv `"$Venv`""
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId $User -LogonType S4U -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew
if ($PSCmdlet.ShouldProcess($TaskName, "Register scheduled task (at startup, as $User, signed in or not)")) {
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings `
        -Description "TeleBatch from $Root (deploy\windows\autostart.ps1)" -Force | Out-Null
    Start-ScheduledTask -TaskName $TaskName
    Write-Host "Task '$TaskName' registered and started. It starts with Windows from now on." -ForegroundColor Green
}

if ($OpenPort) {
    Remove-Rules
    $name = "$rulePrefix$OpenPort"
    if ($PSCmdlet.ShouldProcess("TCP $OpenPort from $($From -join ', ')", 'Allow in Windows Firewall')) {
        New-NetFirewallRule -Name $name -DisplayName "TeleBatch dashboard (TCP $OpenPort)" -Direction Inbound `
            -Protocol TCP -LocalPort $OpenPort -RemoteAddress $From -Action Allow -Profile Any | Out-Null
        Write-Host "Windows Firewall lets TCP $OpenPort in from $($From -join ', ')." -ForegroundColor Green
        Write-Host 'The dashboard is plain HTTP there: use a strong ADMIN_PASSWORD, or HTTPS through a proxy (docs\DEPLOY.md).' -ForegroundColor Yellow
    }
}

Write-Host ''
Write-Host 'State:   Get-ScheduledTask TeleBatch | Get-ScheduledTaskInfo'
Write-Host 'Stop:    Stop-ScheduledTask TeleBatch   (a hard stop; the queue continues at the next start)'
Write-Host 'Start:   Start-ScheduledTask TeleBatch'
Write-Host "Log:     Get-Content -Wait `"$(Join-Path $Root 'data\telebatch.log')`"   (or in DATA_DIR)"
Write-Host 'Remove:  powershell -ExecutionPolicy Bypass -File deploy\windows\autostart.ps1 -Remove'
