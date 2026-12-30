<#
.SYNOPSIS
    Installs console-free Start Menu and Desktop shortcuts for Voice-Controlled AI Assistant for Windows (v1.2.0).
.DESCRIPTION
    Generates a crisp Pill `.ico` icon under `%LOCALAPPDATA%\voice-controlled-ai-assistant-for-windows\assistant.ico`,
    ensures the frontend production bundle exists, and creates Windows `.lnk` shortcuts
    pointing directly to `electron.exe .` (zero PowerShell window flash).
#>

param(
    [switch]$NoDesktop,
    [switch]$StartHidden
)

$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$FrontendDir = Join-Path $Root "frontend"
$ElectronExe = Join-Path $FrontendDir "node_modules\electron\dist\electron.exe"
$AppDataDir = Join-Path $env:LOCALAPPDATA "voice-controlled-ai-assistant-for-windows"
# Match the bridge's profile choice so installing the icon cannot hide existing data.
$LegacyDir = Join-Path $env:LOCALAPPDATA "GeminiLiveWindows"
if (-not (Test-Path -LiteralPath $AppDataDir) -and (Test-Path -LiteralPath $LegacyDir -PathType Container)) {
    $AppDataDir = $LegacyDir
}
$IconPath = Join-Path $AppDataDir "assistant.ico"

if (-not (Test-Path $ElectronExe)) {
    throw "Electron runtime not found at $ElectronExe. Run .\start.ps1 once first to install dependencies."
}

New-Item -ItemType Directory -Path $AppDataDir -Force | Out-Null

# Generate a clean 32x32 PNG-in-ICO Pill emblem natively (zero external assets needed)
Add-Type -AssemblyName System.Drawing
$bmp = New-Object System.Drawing.Bitmap(32, 32)
$gfx = [System.Drawing.Graphics]::FromImage($bmp)
$gfx.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
$gfx.Clear([System.Drawing.Color]::Transparent)
$bgBrush = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(255, 9, 9, 11))
$ringPen = New-Object System.Drawing.Pen([System.Drawing.Color]::FromArgb(255, 244, 244, 245), 2.5)
$dotBrush = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(255, 34, 197, 94))
$gfx.FillEllipse($bgBrush, 2, 2, 28, 28)
$gfx.DrawEllipse($ringPen, 3, 3, 26, 26)
$gfx.FillEllipse($dotBrush, 10, 10, 12, 12)
$gfx.Dispose()

$ms = New-Object System.IO.MemoryStream
$bmp.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png)
$pngBytes = $ms.ToArray()
$ms.Dispose()
$bmp.Dispose()

# Wrap PNG payload in a standard single-entry Windows ICO container
$icoMs = New-Object System.IO.MemoryStream
$bw = New-Object System.IO.BinaryWriter($icoMs)
$bw.Write([UInt16]0)         # Reserved
$bw.Write([UInt16]1)         # Type = ICO
$bw.Write([UInt16]1)         # Image count = 1
$bw.Write([Byte]32)          # Width
$bw.Write([Byte]32)          # Height
$bw.Write([Byte]0)           # Palette
$bw.Write([Byte]0)           # Reserved
$bw.Write([UInt16]1)         # Color planes
$bw.Write([UInt16]32)        # Bits per pixel
$bw.Write([UInt32]$pngBytes.Length)
$bw.Write([UInt32]22)        # Offset to image data (6 + 16)
$bw.Write($pngBytes)
$bw.Flush()
[System.IO.File]::WriteAllBytes($IconPath, $icoMs.ToArray())
$bw.Dispose()
$icoMs.Dispose()

$ShortcutArgs = if ($StartHidden) { ". --start-hidden" } else { "." }
$WshShell = New-Object -ComObject WScript.Shell

$StartMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
$StartMenuLnk = Join-Path $StartMenuDir "Voice-Controlled AI Assistant for Windows.lnk"
$sc1 = $WshShell.CreateShortcut($StartMenuLnk)
$sc1.TargetPath = $ElectronExe
$sc1.Arguments = $ShortcutArgs
$sc1.WorkingDirectory = $FrontendDir
$sc1.IconLocation = "$IconPath,0"
$sc1.Description = "Voice-Controlled AI Assistant for Windows (Voice + Computer Use)"
$sc1.Save()

Write-Host "Installed Start Menu shortcut: $StartMenuLnk" -ForegroundColor Green

if (-not $NoDesktop) {
    $DesktopDir = [Environment]::GetFolderPath("Desktop")
    $DesktopLnk = Join-Path $DesktopDir "Voice-Controlled AI Assistant for Windows.lnk"
    $sc2 = $WshShell.CreateShortcut($DesktopLnk)
    $sc2.TargetPath = $ElectronExe
    $sc2.Arguments = $ShortcutArgs
    $sc2.WorkingDirectory = $FrontendDir
    $sc2.IconLocation = "$IconPath,0"
    $sc2.Description = "Voice-Controlled AI Assistant for Windows (Voice + Computer Use)"
    $sc2.Save()
    Write-Host "Installed Desktop shortcut:    $DesktopLnk" -ForegroundColor Green
}
