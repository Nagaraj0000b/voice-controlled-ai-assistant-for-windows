param([string]$TestDirectory = $PSScriptRoot, [switch]$Audio)
$ErrorActionPreference = 'Stop'
. ([scriptblock]::Create((Get-Content -LiteralPath (Join-Path $TestDirectory 'voice-approval-phrases.ps1') -Raw)))
$checks = @{ count = 0 }
function Assert-Decision([string]$Text, [double]$Confidence, [string]$Expected) {
    $actual = Get-ApprovalDecision $Text $Confidence
    if ($actual -ne $Expected) { throw "Unexpected decision '$actual' for '$Text' at confidence $Confidence. Expected '$Expected'." }
    $checks.count++
}
foreach ($phrase in @('approve this action','YES APPROVE THIS ACTION','Approve this action.',' approve this action ')) {
    foreach ($confidence in @(0.50,0.65,0.9,1.0)) { Assert-Decision $phrase $confidence 'approve' }
}
foreach ($phrase in @('deny this action','DENY THIS ACTION','no deny this action','Cancel this action!')) {
    foreach ($confidence in @(0.50,0.65,0.9,1.0)) { Assert-Decision $phrase $confidence 'deny' }
}
foreach ($phrase in @('','yes','no','approve','deny','approve this','do not approve','do not approve this action',"don't approve",'maybe approve','approve or deny','approve this action but wait','I heard approve this action','the assistant said approve','no approve this action','unrelated conversation','cancel and approve','approve this action deny','approve something else','approve this action later')) {
    foreach ($confidence in @(0.1,0.79,0.8,0.9,1.0)) { Assert-Decision $phrase $confidence 'unavailable' }
}
foreach ($phrase in @('approve','approve this action','deny this action','deny')) {
    foreach ($confidence in @(0,0.3,0.49)) { Assert-Decision $phrase $confidence 'unavailable' }
}
if ($checks.count -lt 100) { throw 'Too few voice approval cases were executed.' }
Write-Output "Voice approval phrase tests passed: $($checks.count)"
if ($Audio) {
    Add-Type -AssemblyName System.Speech
    $speaker = New-Object System.Speech.Synthesis.SpeechSynthesizer
    $recognizer = New-Object System.Speech.Recognition.SpeechRecognitionEngine
    try {
        $recognizer.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
        $recognizer.MaxAlternates = 4
        foreach ($case in @(@('approve this action','approve'), @('deny this action','deny'), @('do not approve this action','unavailable'))) {
            $wave = New-Object System.IO.MemoryStream
            try {
                $speaker.SetOutputToWaveStream($wave)
                $speaker.Speak($case[0])
                $speaker.SetOutputToNull()
                $wave.Position = 0
                $recognizer.SetInputToWaveStream($wave)
                $result = $recognizer.Recognize()
                $decision = Get-RecognizedApproval $result
                if ($decision -ne $case[1]) { throw "Speech recognition fixture '$($case[0])' recognized '$($result.Text)' with confidence $($result.Confidence), producing '$decision' instead of '$($case[1])'." }
                Write-Output "Audio fixture recognized: $($case[0]) -> $decision"
            } finally {
                $wave.Dispose()
            }
        }
    } finally {
        $recognizer.Dispose()
        $speaker.Dispose()
    }
}
