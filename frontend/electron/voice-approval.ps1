# Local Windows speech recognition for a single, time-bounded confirmation.
# The prompt arrives as data on stdin; it is never interpreted as PowerShell.
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
$request = [Console]::In.ReadToEnd() | ConvertFrom-Json
$speaker = $null
$recognizer = $null
try {
    Add-Type -AssemblyName System.Speech
    $speaker = New-Object System.Speech.Synthesis.SpeechSynthesizer
    $speaker.Speak([string]$request.prompt)
    if (-not $request.listen) {
        [Console]::WriteLine('unavailable')
        exit 0
    }
    $recognizer = New-Object System.Speech.Recognition.SpeechRecognitionEngine
    $recognizer.SetInputToDefaultAudioDevice()
    # Dictation retains the whole utterance. A constrained yes/no grammar could
    # force unrelated speech into a confirmation and lose a preceding negation.
    $recognizer.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
    $recognizer.MaxAlternates = 4
    $recognizer.InitialSilenceTimeout = [TimeSpan]::FromSeconds(5)
    $recognizer.EndSilenceTimeout = [TimeSpan]::FromMilliseconds(500)
    $deadline = [DateTime]::UtcNow.AddSeconds([Math]::Min(24, [Math]::Max(1, [int]$request.seconds)))
    while ([DateTime]::UtcNow -lt $deadline) {
        $remaining = $deadline - [DateTime]::UtcNow
        $result = $recognizer.Recognize($remaining)
        if ($null -eq $result) { continue }
        $decision = Get-RecognizedApproval $result
        if ($decision -ne 'unavailable') {
            [Console]::WriteLine($decision)
            exit 0
        }
    }
    [Console]::WriteLine('unavailable')
} catch {
    [Console]::WriteLine('unavailable')
} finally {
    if ($null -ne $recognizer) { $recognizer.Dispose() }
    if ($null -ne $speaker) { $speaker.Dispose() }
}
