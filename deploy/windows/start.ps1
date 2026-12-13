<#
.SYNOPSIS
Runs TeleBatch in this window and starts it again if it stops with an error.

.DESCRIPTION
Words after the options go to "python -m telebatch": demo, check. Ctrl+C
stops it cleanly (the queue is saved and continues at the next start).
The log is also written to data\telebatch.log.

.PARAMETER Venv
The virtual environment from install.ps1 (default: .venv in the project folder).

.PARAMETER NoRestart
Don't start it again after an error.

.EXAMPLE
powershell -ExecutionPolicy Bypass -File deploy\windows\start.ps1

.EXAMPLE
powershell -ExecutionPolicy Bypass -File deploy\windows\start.ps1 check
#>
[CmdletBinding(PositionalBinding = $false)]
param(
    [string]$Venv = '',
    [switch]$NoRestart,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Arguments = @()
)

$ErrorActionPreference = 'Stop'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
if (-not $Venv) { $Venv = Join-Path $Root '.venv' }
$python = Join-Path $Venv 'Scripts\python.exe'
if (-not (Test-Path $python)) {
    Write-Host "No $python yet. First: powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1" -ForegroundColor Yellow
    exit 2
}
Set-Location $Root  # .env, data and plugins are found from here

function Disable-QuickEdit {
    # A click into a console window with QuickEdit on pauses every program
    # writing to it, and with it the bot's log. Only this window is changed.
    try {
        if (-not ('TeleBatch.ConsoleMode' -as [type])) {
            Add-Type -Namespace TeleBatch -Name ConsoleMode -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr GetStdHandle(int handle);
[DllImport("kernel32.dll")] public static extern bool GetConsoleMode(IntPtr handle, out uint mode);
[DllImport("kernel32.dll")] public static extern bool SetConsoleMode(IntPtr handle, uint mode);
'@
        }
        $handle = [TeleBatch.ConsoleMode]::GetStdHandle(-10)  # standard input
        $mode = [uint32]0
        if ([TeleBatch.ConsoleMode]::GetConsoleMode($handle, [ref]$mode)) {
            if ($mode -band 0x40) { $mode = $mode - 0x40 }  # QUICK_EDIT off
            [void][TeleBatch.ConsoleMode]::SetConsoleMode($handle, ($mode -bor 0x80))  # EXTENDED_FLAGS
        }
    } catch { }
}
Disable-QuickEdit

function Enter-KillOnCloseJob {
    # Task Scheduler's Stop (and Task Manager) end this PowerShell only; TeleBatch
    # would go on running unseen, and a second copy start next time. In a job
    # that is closed with this process, it ends too (a hard stop: the queue
    # continues at the next start).
    try {
        if (-not ('TeleBatch.Job' -as [type])) {
            Add-Type -Namespace TeleBatch -Name Job -MemberDefinition @'
[DllImport("kernel32.dll", CharSet = CharSet.Unicode)] public static extern IntPtr CreateJobObject(IntPtr attributes, string name);
[DllImport("kernel32.dll")] public static extern bool SetInformationJobObject(IntPtr job, int infoClass, IntPtr info, uint length);
[DllImport("kernel32.dll")] public static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
[DllImport("kernel32.dll")] public static extern IntPtr GetCurrentProcess();
'@
        }
        $job = [TeleBatch.Job]::CreateJobObject([IntPtr]::Zero, $null)
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, all zero but LimitFlags (offset 16)
        $size = if ([IntPtr]::Size -eq 8) { 144 } else { 112 }
        $info = [Runtime.InteropServices.Marshal]::AllocHGlobal($size)
        for ($i = 0; $i -lt $size; $i++) { [Runtime.InteropServices.Marshal]::WriteByte($info, $i, 0) }
        [Runtime.InteropServices.Marshal]::WriteInt32($info, 16, 0x2000)  # KILL_ON_JOB_CLOSE
        $ok = [TeleBatch.Job]::SetInformationJobObject($job, 9, $info, $size) -and
              [TeleBatch.Job]::AssignProcessToJobObject($job, [TeleBatch.Job]::GetCurrentProcess())
        [Runtime.InteropServices.Marshal]::FreeHGlobal($info)
        if (-not $ok) { Write-Host 'Note: TeleBatch may outlive this window if it is killed.' -ForegroundColor Yellow }
    } catch { }
}
Enter-KillOnCloseJob

$env:TELEBATCH_SUPERVISOR = 'start.ps1'  # /restart then exits with 3 and is started here
$restarts = 0
while ($true) {
    $started = Get-Date
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'  # warnings on stderr are not failures
    & $python -m telebatch @Arguments
    $code = $LASTEXITCODE
    $ErrorActionPreference = $saved
    if ($code -eq 3) { Write-Host 'Restarting.'; continue }  # /restart
    # 0: stopped on purpose. 2: the settings are wrong, another start won't help.
    if ($code -eq 0 -or $code -eq 2 -or $NoRestart -or $Arguments -contains 'check') { exit $code }
    if (((Get-Date) - $started).TotalMinutes -gt 10) { $restarts = 0 }
    $restarts++
    $wait = [Math]::Min(300, 10 * $restarts)
    Write-Host "TeleBatch stopped with exit code $code; it starts again in $wait s (Ctrl+C to quit)." -ForegroundColor Yellow
    Start-Sleep -Seconds $wait
}
