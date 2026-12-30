<#
.SYNOPSIS
    Launches (or cleanly restarts) Voice-Controlled AI Assistant for Windows.
.DESCRIPTION
    Stops any older assistant or bridge instances from this project folder
    so GPUCache and port handles never collide, ensures dependencies and the UI
    bundle exist, and launches the Electron Pill cleanly with zero console noise.
#>

$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$BackendDir = Join-Path $Root "backend"
$FrontendDir = Join-Path $Root "frontend"
$ElectronExe = Join-Path $FrontendDir "node_modules\electron\dist\electron.exe"
$VenvPython = Join-Path $BackendDir ".venv\Scripts\python.exe"

# 1. Cleanly stop any prior Pill / bridge processes belonging to THIS project folder
$stoppedAny = $false
foreach ($proc in Get-Process -Name "electron", "python" -ErrorAction SilentlyContinue) {
    try {
        $pPath = $proc.Path
        if ($pPath -and ($pPath.StartsWith($FrontendDir, [System.StringComparison]::OrdinalIgnoreCase) -or $pPath.StartsWith($BackendDir, [System.StringComparison]::OrdinalIgnoreCase))) {
            Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
            $stoppedAny = $true
        }
    } catch {
        # ignore processes we cannot inspect
    }
}
if ($stoppedAny) {
    Start-Sleep -Milliseconds 450
}

# 2. Ensure dependencies exist (preserve lockfiles with --frozen)
if (-not (Test-Path $VenvPython)) {
    Write-Host "Installing Python bridge dependencies..." -ForegroundColor Yellow
    Push-Location $BackendDir
    uv sync --frozen
    if ($LASTEXITCODE -ne 0) { Pop-Location; throw "uv sync --frozen failed with exit code $LASTEXITCODE" }
    Pop-Location
}

if (-not (Test-Path $ElectronExe)) {
    Write-Host "Installing Electron desktop runtime..." -ForegroundColor Yellow
    Push-Location $FrontendDir
    pnpm install --frozen-lockfile
    if ($LASTEXITCODE -ne 0) { Pop-Location; throw "pnpm install --frozen-lockfile failed with exit code $LASTEXITCODE" }
    node node_modules/electron/install.js
    if ($LASTEXITCODE -ne 0) { Pop-Location; throw "electron install failed with exit code $LASTEXITCODE" }
    Pop-Location
}

# Content-hash check so frontend changes always rebuild dist cleanly (Phase 1)
$DistIndex = Join-Path $FrontendDir "dist\index.html"
$HashFile = Join-Path $FrontendDir "dist\.src-hash"
$SrcFiles = Get-ChildItem -Path (Join-Path $FrontendDir "src"), (Join-Path $FrontendDir "public") -Recurse -File -ErrorAction SilentlyContinue | Sort-Object FullName
$HashBuilder = New-Object System.Text.StringBuilder
foreach ($f in $SrcFiles) {
    $fh = (Get-FileHash -Path $f.FullName -Algorithm SHA256).Hash
    [void]$HashBuilder.AppendLine("$($f.FullName):$fh")
}
$Sha = [System.Security.Cryptography.SHA256]::Create()
$CurrentHash = [System.BitConverter]::ToString($Sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($HashBuilder.ToString()))).Replace("-", "")
$SavedHash = if (Test-Path $HashFile) { (Get-Content $HashFile -Raw).Trim() } else { "" }

if (-not (Test-Path $DistIndex) -or ($CurrentHash -ne $SavedHash)) {
    Write-Host "Building Pill UI bundle (content hash updated)..." -ForegroundColor Yellow
    Push-Location $FrontendDir
    pnpm run build
    if ($LASTEXITCODE -ne 0) { Pop-Location; throw "pnpm run build failed with exit code $LASTEXITCODE" }
    Pop-Location
    Set-Content -Path $HashFile -Value $CurrentHash -NoNewline
}

# 3. Launch Electron Pill detached cleanly (suppresses noisy Chromium GPU stderr in terminal)
$NullOut = [System.IO.Path]::Combine([System.IO.Path]::GetTempPath(), "voice-controlled-ai-assistant-for-windows.out.log")
$NullErr = [System.IO.Path]::Combine([System.IO.Path]::GetTempPath(), "voice-controlled-ai-assistant-for-windows.err.log")
Start-Process -FilePath $ElectronExe `
    -ArgumentList "." `
    -WorkingDirectory $FrontendDir `
    -RedirectStandardOutput $NullOut `
    -RedirectStandardError $NullErr `
    -WindowStyle Hidden

Write-Host "Voice-Controlled AI Assistant for Windows launched (v1.14.0 · Deep Think Worker & Redesigned Dashboard)." -ForegroundColor Green
Write-Host "Hotkeys: Right Alt + , (PTT Hold) | Right Alt + . (Session) | Ctrl+Shift+Space (Mic) | Ctrl+Shift+L (Panel) | Ctrl+D (Voice/Text) | Esc x2 (Stop Task) | Ctrl+Alt+Bksp (Kill)" -ForegroundColor DarkGray
