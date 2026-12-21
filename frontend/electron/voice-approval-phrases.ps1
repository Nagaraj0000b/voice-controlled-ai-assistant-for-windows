function Get-ApprovalDecision([string]$Text, [double]$Confidence) {
    # SAPI dictation confidence differs substantially from command grammar confidence.
    # Require a complete, explicit three-word phrase as well as calibrated confidence.
    if ($Confidence -lt 0.50 -or [string]::IsNullOrWhiteSpace($Text)) { return 'unavailable' }
    $phrase = $Text.Trim().ToLowerInvariant() -replace '[.!?]+$', ''
    if ($phrase -in @('approve this action', 'yes approve this action')) { return 'approve' }
    if ($phrase -in @('deny this action', 'no deny this action', 'cancel this action')) { return 'deny' }
    return 'unavailable'
}

function Get-RecognizedApproval($Result) {
    if ($null -eq $Result) { return 'unavailable' }
    $decision = Get-ApprovalDecision $Result.Text $Result.Confidence
    if ($decision -eq 'approve') {
        foreach ($alternate in $Result.Alternates) {
            if ($alternate.Confidence -ge ($Result.Confidence - 0.12) -and
                $alternate.Text -match '\b(no|not|never|cancel|deny|don''t|wait)\b') { return 'unavailable' }
        }
    }
    return $decision
}
