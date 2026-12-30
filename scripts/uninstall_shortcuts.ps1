<#
.SYNOPSIS
    Removes Start Menu and Desktop shortcuts installed for Voice-Controlled AI Assistant for Windows.
#>

$ErrorActionPreference = "Stop"

# Support shortcuts from previous installations as well.
$Targets = @(
    (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Voice-Controlled AI Assistant for Windows.lnk"),
    (Join-Path ([Environment]::GetFolderPath("Desktop")) "Voice-Controlled AI Assistant for Windows.lnk"),
    (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Gemini Live Pill.lnk"),
    (Join-Path ([Environment]::GetFolderPath("Desktop")) "Gemini Live Pill.lnk")
)

foreach ($lnk in $Targets) {
    if (Test-Path $lnk) {
        Remove-Item -Path $lnk -Force
        Write-Host "Removed shortcut: $lnk" -ForegroundColor Yellow
    }
}
