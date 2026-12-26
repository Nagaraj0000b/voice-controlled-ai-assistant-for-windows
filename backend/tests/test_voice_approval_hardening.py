"""Unit tests for hardened voice_approval.py security guards & audio normalization (v1.17.22)."""

from __future__ import annotations

import base64
import io
import struct
import wave

from app import voice_approval as va


def test_voice_approval_blocks_multilingual_negations_questions_and_bool_inf_confidence() -> None:
    # Non-Latin negations must NEVER slip through the multilingual_approve branch
    for text, expected in (
        ("नहीं", "deny"),
        ("मत करो", "deny"),
        ("रुको", "unclear"),
        ("不要", "unclear"),
        ("cannot do that", "unclear"),
        ("Should I approve?", "unclear"),
        ("Okay?", "unclear"),
        ("हाँ कर दो", "approve"),
    ):
        out = va.VoiceApprovalModelOutput(transcript=text, decision="approve", confidence=0.95, negated=False)
        decision, _reason = va.validate_voice_approval_verdict(out)
        assert decision == expected, f"Failed for {text!r}: got {decision}"

    # Bool and infinity confidence values must clamp to 0.0 (fail-closed)
    assert va.VoiceApprovalModelOutput._clamp_confidence(True) == 0.0
    assert va.VoiceApprovalModelOutput._clamp_confidence(float("inf")) == 0.0
    assert va.VoiceApprovalModelOutput._clamp_confidence(float("-inf")) == 0.0
    assert va.VoiceApprovalModelOutput._clamp_confidence(float("nan")) == 0.0


def test_normalize_pcm16_wav_array_fast_path_and_header_safety() -> None:
    quiet_amp = int(32768 * 0.05)
    quiet_pcm = struct.pack("<" + "h" * 320, *([quiet_amp, -quiet_amp] * 160))
    quiet_wav = va.pcm16_to_wav_bytes(quiet_pcm)
    norm = va.normalize_pcm16_wav_bytes(quiet_wav)
    with wave.open(io.BytesIO(norm), "rb") as wf:
        frames = wf.readframes(wf.getnframes())
    samples = struct.unpack(f"<{len(frames) // 2}h", frames)
    peak = max(abs(s) for s in samples) / 32768.0
    assert 0.35 <= peak <= 0.55

    # Silence remains untouched
    silent = va.pcm16_to_wav_bytes(struct.pack("<" + "h" * 160, *([10, -10] * 80)))
    assert va.normalize_pcm16_wav_bytes(silent) == silent

    # Oversized / garbage bytes returned unchanged without raising
    assert va.normalize_pcm16_wav_bytes(b"not-a-wav") == b"not-a-wav"
    assert "VoiceApproval" in va.format_debug_report()
