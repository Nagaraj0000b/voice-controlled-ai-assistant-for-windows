<#
.SYNOPSIS
    Removes Start Menu and Desktop shortcuts installed for Gemini Live Pill.
#>

$ErrorActionPreference = "Stop"

$Targets = @(
    (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Gemini Live Pill.lnk"),
    (Join-Path ([Environment]::GetFolderPath("Desktop")) "Gemini Live Pill.lnk")
)

foreach ($lnk in $Targets) {
    if (Test-Path $lnk) {
        Remove-Item -Path $lnk -Force
        Write-Host "Removed shortcut: $lnk" -ForegroundColor Yellow
    }
}
