<#
.SYNOPSIS
Sets TeleBatch up on Windows: a VPS you reach over Remote Desktop, or your own PC.

.DESCRIPTION
Looks for Python 3.11 or newer and ffmpeg. What is missing it offers to install
with winget, and only does so when you agree. Then it makes a virtual environment
in .venv, installs the requirements (they bring deno, the JavaScript runtime
yt-dlp needs for YouTube; without it node 22+ or deno from winget) and copies
.env.example to .env (the first time only).
Running it again is safe: every step looks first.

.PARAMETER Yes
Install missing programs without asking (winget may still ask you to accept
its own terms the first time).

.PARAMETER SkipTools
Don't look for ffmpeg and deno.

.PARAMETER Upgrade
Also upgrade the Python packages (yt-dlp above all).

.PARAMETER Python
A python.exe to use instead of searching for one.

.PARAMETER Venv
Where the virtual environment goes (default: .venv in the project folder).

.EXAMPLE
powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1

.EXAMPLE
powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1 -Upgrade
#>
[CmdletBinding()]
param(
    [switch]$Yes,
    [switch]$SkipTools,
    [switch]$Upgrade,
    [string]$Python = '',
    [string]$Venv = ''
)

$ErrorActionPreference = 'Stop'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
if (-not $Venv) { $Venv = Join-Path $Root '.venv' }

function Write-Step([string]$Text) { Write-Host ''; Write-Host "==> $Text" -ForegroundColor Cyan }
function Write-Done([string]$Text) { Write-Host "    $Text" -ForegroundColor Green }
function Write-Note([string]$Text) { Write-Host "    $Text" -ForegroundColor Yellow }

function Invoke-Native {
    # A program's exit code decides, not its warnings on stderr (Windows
    # PowerShell 5.1 turns those into errors when $ErrorActionPreference is Stop).
    param([string]$Exe, [string[]]$Arguments)
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & $Exe @Arguments | Out-Host } finally { $ErrorActionPreference = $saved }
    if ($LASTEXITCODE -ne 0) { throw "$Exe $($Arguments -join ' ') failed (exit code $LASTEXITCODE)" }
}

function Get-PythonVersion([string[]]$Command) {
    # "3.12.4" if the command starts Python 3.11 or newer, else $null. The
    # Microsoft Store's python.exe stand-in prints a hint and fails: $null.
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $exe = $Command[0]
        $rest = @($Command | Select-Object -Skip 1)
        # No quotes inside the code: Windows PowerShell 5.1 passes them on mangled.
        $out = & $exe @rest -c 'import sys; print(*sys.version_info[:3], sep=chr(46)); sys.exit(sys.version_info < (3, 11))' 2>$null
        if ($LASTEXITCODE -eq 0 -and $out) { return [string]($out | Select-Object -Last 1) }
    } catch { }
    finally { $ErrorActionPreference = $saved }
    return $null
}

function Find-Python {
    if ($Python) { return , @($Python) }
    $candidates = @(@('py', '-3.13'), @('py', '-3.12'), @('py', '-3.11'), @('py', '-3'), @('python'), @('python3'))
    foreach ($candidate in $candidates) {
        if (-not (Get-Command $candidate[0] -ErrorAction SilentlyContinue)) { continue }
        if (Get-PythonVersion $candidate) { return , $candidate }
    }
    return $null
}

function Confirm-Install([string]$Question) {
    if ($Yes) { return $true }
    try { $answer = Read-Host "    $Question [y/N]" } catch { return $false }  # no console to ask
    return ($answer -match '^\s*(y|yes)\s*$')
}

function Test-Node {
    # node 22 or newer also runs YouTube's JavaScript (JS_RUNTIMES=auto finds it)
    if (-not (Get-Command node -ErrorAction SilentlyContinue)) { return $null }
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { $version = [string](& node -p 'process.versions.node' 2>$null) } catch { return $null }
    finally { $ErrorActionPreference = $saved }
    if ($version -match '^(\d+)\.' -and [int]$Matches[1] -ge 22) { return $version }
    return $null
}

function Update-SessionPath {
    # winget changes PATH for new windows only; this window needs it now.
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = (@($machine, $user) | Where-Object { $_ }) -join ';'
}

function Install-WithWinget([string]$Command, [string]$Id, [string]$Why) {
    if (Get-Command $Command -ErrorAction SilentlyContinue) {
        Write-Done "$Command found: $((Get-Command $Command).Source)"
        return $true
    }
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Write-Note "$Command is missing ($Why). winget isn't installed here (older Windows Server):"
        Write-Note "install it yourself, see docs\DEPLOY.md (Windows)."
        return $false
    }
    if (-not (Confirm-Install "$Command is missing ($Why). Install it with winget ($Id)?")) {
        Write-Note "skipped: $Command stays missing"
        return $false
    }
    Invoke-Native 'winget' @('install', '--id', $Id, '--exact', '--source', 'winget')
    Update-SessionPath
    if (Get-Command $Command -ErrorAction SilentlyContinue) {
        Write-Done "$Command installed"
        return $true
    }
    Write-Note "$Command was installed but this window doesn't see it yet: open a new PowerShell and run this script again."
    return $false
}

# -- 1. Python --------------------------------------------------------
Write-Step 'Python 3.11 or newer'
$py = Find-Python
if (-not $py) {
    if (Install-WithWinget 'py' 'Python.Python.3.13' 'TeleBatch is written in Python') { $py = Find-Python }
}
if (-not $py) {
    throw 'Python 3.11 or newer is needed: https://www.python.org/downloads/windows/ (tick "Add python.exe to PATH"), then run this again.'
}
Write-Done "Python $(Get-PythonVersion $py) ($($py -join ' '))"

# -- 2. ffmpeg ---------------------------------------------------------
if (-not $SkipTools) {
    Write-Step 'ffmpeg'
    [void](Install-WithWinget 'ffmpeg' 'Gyan.FFmpeg' 'it joins video and sound, makes thumbnails and splits big files')
}

# -- 3. virtual environment and requirements ---------------------------
Write-Step "Virtual environment $Venv"
$venvPython = Join-Path $Venv 'Scripts\python.exe'
if ((Test-Path $Venv) -and -not (Get-PythonVersion @($venvPython))) {
    Write-Note 'unusable (its Python is gone or too old): made again'
    Remove-Item -Recurse -Force $Venv
}
if (-not (Test-Path $venvPython)) {
    $exe = $py[0]
    $rest = @($py | Select-Object -Skip 1)
    Invoke-Native $exe ($rest + @('-m', 'venv', $Venv))
}
Invoke-Native $venvPython @('-m', 'pip', 'install', '--quiet', '--disable-pip-version-check', '--upgrade', 'pip')
$pipArgs = @('-m', 'pip', 'install', '--disable-pip-version-check', '-r', (Join-Path $Root 'requirements.txt'))
if ($Upgrade) { $pipArgs += '--upgrade' }
Invoke-Native $venvPython $pipArgs
Write-Done 'requirements installed'

# -- 3b. JavaScript for YouTube ------------------------------------------
# The requirements bring deno into the virtual environment (yt-dlp[default,deno]).
# Only where pip had none for this machine is node or a deno of its own needed.
if (-not $SkipTools) {
    Write-Step 'JavaScript for YouTube'
    $venvDeno = Join-Path $Venv 'Scripts\deno.exe'
    $node = Test-Node
    if (Test-Path $venvDeno) {
        Write-Done "deno comes with the requirements: $venvDeno"
    } elseif ($node -and -not (Get-Command deno -ErrorAction SilentlyContinue)) {
        Write-Done "node $node found: yt-dlp uses it for YouTube (JS_RUNTIMES=auto)"
    } else {
        [void](Install-WithWinget 'deno' 'DenoLand.Deno' 'yt-dlp needs JavaScript for YouTube')
    }
}

# -- 4. settings --------------------------------------------------------
Write-Step 'Settings'
$envFile = Join-Path $Root '.env'
if (-not (Test-Path $envFile)) {
    Copy-Item (Join-Path $Root '.env.example') $envFile
    Write-Done "created $envFile from .env.example: fill it in"
} else {
    Write-Done '.env is there'
}

Write-Step 'Done. Next:'
Write-Host "  1. Fill in .env:          notepad `"$envFile`""
Write-Host '  2. Test the settings:     deploy\windows\run.bat check'
Write-Host '  3. Start it:              deploy\windows\run.bat     (or double-click run.bat)'
Write-Host '  4. Keep it running after you sign out of Remote Desktop, as administrator:'
Write-Host '     powershell -ExecutionPolicy Bypass -File deploy\windows\autostart.ps1'
Write-Host '  Dashboard: http://localhost:8080 (docs\DEPLOY.md, Windows)'
