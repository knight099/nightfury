<#
Install the Nightwatch agent + detection pipeline on a Windows PC, as a
scheduled task that runs at boot as SYSTEM (no login needed).

  powershell -ExecutionPolicy Bypass -File install-windows.ps1 -Backend https://api.example.com `
      [-Binary .\nightwatch-agent.exe] [-Wheel .\nwframe-*.whl] [-Nwpipe .\nwpipe.exe] [-NoSleep]

Run in an elevated PowerShell from a checkout or the unpacked release, so
..\pipeline is the pipeline source. FFmpeg and Python 3.12 come from winget
when missing. -Nwpipe installs the native pipeline binary, which the agent
runs instead of the Python one (built with cargo when it is present).

The agent holds SetThreadExecutionState while it runs, which stops idle
sleep. -NoSleep also sets "sleep after" and "hibernate after" to Never on AC
power, and closing the lid to do nothing on AC (a PC used as an always-on
camera box needs all three).
#>
param(
  [Parameter(Mandatory = $true)][string]$Backend,
  [string]$Binary = "",
  [string]$Wheel = "",
  [string]$Nwpipe = "",
  [switch]$NoSleep,
  [string]$Prefix = "$env:ProgramFiles\Nightwatch"
)
$ErrorActionPreference = "Stop"
function Say($m) { Write-Host "==> $m" }

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
  [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { throw "Run this in an elevated (Administrator) PowerShell." }
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path

function Refresh-Path {
  $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
}

if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
  Say "installing FFmpeg"
  winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements --scope machine
  Refresh-Path
}
$py = Get-Command py -ErrorAction SilentlyContinue
$pyOk = $false
if ($py) { & py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))"; $pyOk = ($LASTEXITCODE -eq 0) }
if (-not $pyOk) {
  Say "installing Python 3.12"
  winget install --id Python.Python.3.12 -e --accept-source-agreements --accept-package-agreements --scope machine
  Refresh-Path
}

if (-not $Binary) {
  $built = Join-Path $Here "..\nightwatch-agent.exe"
  if (Test-Path $built) { $Binary = $built }
  elseif (Get-Command go -ErrorAction SilentlyContinue) {
    Say "building the agent"
    Push-Location (Join-Path $Here "..")
    go build -o nightwatch-agent.exe .\cmd\agent
    Pop-Location
    $Binary = $built
  } else { throw "No agent binary: pass -Binary or install Go." }
}
New-Item -ItemType Directory -Force -Path "$Prefix\bin", "$Prefix\agent\pipeline", "$Prefix\state" | Out-Null
Copy-Item $Binary "$Prefix\bin\nightwatch-agent.exe" -Force

Say "installing the detection pipeline"
$Pipe = "$Prefix\agent\pipeline"
$src = Join-Path $Here "..\pipeline"
robocopy $src $Pipe /E /XD .venv __pycache__ target tests /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw "copying the pipeline failed ($LASTEXITCODE)" }
$venvPy = "$Pipe\.venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) { & py -3 -m venv "$Pipe\.venv" }
& $venvPy -m pip install -q --upgrade pip
& $venvPy -m pip install -q -r "$Pipe\requirements.txt"
if ($Wheel) { & $venvPy -m pip install -q $Wheel }
elseif (Get-Command cargo -ErrorAction SilentlyContinue) {
  & $venvPy -m pip install -q maturin
  & $venvPy -m pip install -q "$Pipe\nwframe"
  if ($LASTEXITCODE -ne 0) { Say "nwframe build failed; the pipeline runs its Python code" }
} else { Say "no nwframe wheel and no cargo: the pipeline runs its Python code" }
New-Item -ItemType Directory -Force -Path "$Pipe\bin" | Out-Null
if ($Nwpipe) { Copy-Item $Nwpipe "$Pipe\bin\nwpipe.exe" -Force }
elseif (Get-Command cargo -ErrorAction SilentlyContinue) {
  Push-Location (Join-Path $Here "..\pipeline\nwpipe")
  & cargo build --release -q
  if ($LASTEXITCODE -eq 0) { Copy-Item "target\release\nwpipe.exe" "$Pipe\bin\nwpipe.exe" -Force }
  else { Say "nwpipe build failed; the agent runs the Python pipeline" }
  Pop-Location
}

if ($NoSleep) {
  Say "no sleep, hibernate or lid sleep on AC power"
  powercfg /change standby-timeout-ac 0
  powercfg /change hibernate-timeout-ac 0
  powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
  powercfg /setactive SCHEME_CURRENT
}

# A small launcher sets the environment, then runs the agent with its log.
$ffdir = Split-Path -Parent (Get-Command ffmpeg).Source
$launcher = "$Prefix\nightwatch-agent.cmd"
@"
@echo off
set BACKEND_URL=$Backend
set AGENT_PIPELINE_DIR=$Pipe
set AGENT_PIPELINE=auto
set AGENT_STATE_DIR=$Prefix\state
set AGENT_PREVENT_SLEEP=on
set HW_DECODE=auto
set PATH=$ffdir;%PATH%
"$Prefix\bin\nightwatch-agent.exe" >> "$Prefix\agent.log" 2>&1
"@ | Set-Content -Encoding ASCII $launcher

$task = "Nightwatch Agent"
Unregister-ScheduledTask -TaskName $task -Confirm:$false -ErrorAction SilentlyContinue
$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$launcher`""
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger -Settings $settings `
  -User "SYSTEM" -RunLevel Highest | Out-Null
Start-ScheduledTask -TaskName $task

Say "started. Pairing code:"
for ($i = 0; $i -lt 20; $i++) {
  Start-Sleep -Seconds 1
  if (Test-Path "$Prefix\agent.log") {
    $m = Select-String -Path "$Prefix\agent.log" -Pattern "NW-[0-9A-Z-]+" | Select-Object -Last 1
    if ($m) { Write-Host "  $($m.Matches[0].Value)  (enter it on the dashboard: Cameras > Connect)"; exit 0 }
  }
}
Write-Host "  Select-String -Path '$Prefix\agent.log' -Pattern 'PAIRING CODE'"
