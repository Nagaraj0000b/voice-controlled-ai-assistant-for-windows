<#
.SYNOPSIS
    Runs the Voice-Controlled AI Assistant for Windows 10-task real benchmark suite (real10).
.EXAMPLE
    .\bench.ps1
    .\bench.ps1 -Desktop
    .\bench.ps1 -Desktop -Live
    .\bench.ps1 -Desktop -Task T01
    .\bench.ps1 -SaveBaseline
#>

param(
    [ValidateSet("real10", "replay", "browser", "paint")]
    [string]$Suite = "real10",
    [switch]$Desktop,
    [switch]$Live,
    [string]$Task = "",
    [switch]$SaveBaseline,
    [switch]$NoCompare
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Py = Join-Path $Root "backend\.venv\Scripts\python.exe"
$Runner = Join-Path $Root "bench\run.py"

if (-not (Test-Path $Py)) {
    throw "Backend Python venv not found at $Py. Run .\start.ps1 first or run 'uv sync --frozen' inside backend/."
}

$CmdArgs = @($Runner, "--suite", $Suite)
if ($Desktop) { $CmdArgs += "--desktop" }
if ($Live) { $CmdArgs += "--live" }
if ($Task) { $CmdArgs += @("--task", $Task) }
if (-not $NoCompare -and $Suite -eq "real10") { $CmdArgs += "--compare" }
if ($SaveBaseline) { $CmdArgs += "--save-baseline" }

& $Py @CmdArgs
exit $LASTEXITCODE
