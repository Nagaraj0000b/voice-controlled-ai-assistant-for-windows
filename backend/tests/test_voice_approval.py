"""Offline tests for v1.3.0 Voice-First Approval classifier, WAV framing, and fail-closed safety guard."""

from __future__ import annotations

import base64
import json
import struct
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest

from app.main import app, runtime
from app.voice_approval import (
    VOICE_APPROVAL_MODEL,
    VoiceApprovalClassifyRequest,
    VoiceApprovalModelOutput,
    classify_voice_approval,
    pcm16_to_wav_bytes,
    validate_voice_approval_verdict,
)


@pytest.mark.parametrize(
    ("transcript", "decision", "confidence", "negated", "expected"),
    [
        ("approve", "approve", 0.92, False, "approve"),
        ("Yes, go ahead", "approve", 0.88, False, "approve"),
        ("allow this action", "approve", 0.80, False, "approve"),
        ("do it", "approve", 0.75, False, "approve"),
        ("confirm", "approve", 0.72, False, "approve"),
        ("run it", "approve", 0.90, False, "approve"),
        ("proceed", "approve", 0.85, False, "approve"),
        ("हाँ कर दो", "approve", 0.91, False, "approve"),
        # Fail-closed against negations & hesitations even if model erroneously says "approve"
        ("don't approve", "approve", 0.99, False, "deny"),
        ("do not allow", "approve", 0.95, False, "deny"),
        ("no wait", "approve", 0.95, False, "deny"),
        ("wait a second", "approve", 0.95, False, "unclear"),
        ("maybe later", "approve", 0.90, False, "unclear"),
        ("hold on", "approve", 0.95, False, "unclear"),
        ("approve", "approve", 0.95, True, "unclear"),
        ("cancel", "approve", 0.95, False, "deny"),
        ("stop", "approve", 0.95, False, "deny"),
        # Explicit denies
        ("no", "deny", 0.82, True, "deny"),
        ("deny", "deny", 0.70, False, "deny"),
        ("nope", "deny", 0.62, True, "deny"),
        ("cancel this action", "deny", 0.90, False, "deny"),
        # Low confidence / empty / ambiguous
        ("approve", "approve", 0.60, False, "unclear"),
        ("", "approve", 0.99, False, "unclear"),
        ("something random", "approve", 0.90, False, "unclear"),
        ("deny", "deny", 0.40, False, "unclear"),
        ("hmm", "unclear", 0.50, False, "unclear"),
    ],
)
def test_validate_voice_approval_verdict_fail_closed(
    transcript: str,
    decision: str,
    confidence: float,
    negated: bool,
    expected: str,
) -> None:
    out = VoiceApprovalModelOutput(
        transcript=transcript,
        decision=decision,  # type: ignore[arg-type]
        confidence=confidence,
        negated=negated,
    )
    actual, _reason = validate_voice_approval_verdict(out)
    assert actual == expected


def test_pcm16_to_wav_bytes_header_valid() -> None:
    pcm = struct.pack("<" + "h" * 1600, *([0] * 1600))
    wav = pcm16_to_wav_bytes(pcm, sample_rate=16000, channels=1)
    assert wav[:4] == b"RIFF"
    assert wav[8:12] == b"WAVE"
    assert len(wav) == 44 + len(pcm)
    sample_rate = struct.unpack("<I", wav[24:28])[0]
    assert sample_rate == 16000


def test_classify_voice_approval_mocked_gemini_v1_pinned_model() -> None:
    pcm = struct.pack("<" + "h" * 800, *([100] * 800))
    wav = pcm16_to_wav_bytes(pcm)
    b64 = base64.b64encode(wav).decode("ascii")

    captured: dict = {}
    client = MagicMock()

    def fake_gen(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            text=json.dumps(
                {
                    "transcript": "yes go ahead",
                    "decision": "approve",
                    "confidence": 0.94,
                    "negated": False,
                }
            )
        )

    client.models.generate_content.side_effect = fake_gen
    req = VoiceApprovalClassifyRequest(
        audio_base64=b64,
        mime_type="audio/wav",
        action_summary="close_window: Notepad",
        language_hint="en-US",
    )
    res = classify_voice_approval(req, api_key="test-key-123456", client=client)
    assert res.decision == "approve"
    assert res.transcript == "yes go ahead"
    assert captured["model"] == VOICE_APPROVAL_MODEL == "gemini-3.5-flash-lite"
    # Verify inline audio part is audio/wav
    parts = captured["contents"][0].parts
    audio_parts = [p for p in parts if getattr(p, "inline_data", None) is not None]
    assert len(audio_parts) == 1
    assert audio_parts[0].inline_data.mime_type == "audio/wav"


def test_http_voice_approval_endpoint_auth_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(app)
    pcm_b64 = base64.b64encode(b"\x00" * 64).decode("ascii")

    # Missing capability rejected
    monkeypatch.setattr(runtime.authorizer, "check_capability", lambda _cap: False)
    resp_unauth = client.post(
        "/api/voice-approval/classify",
        json={"audio_base64": pcm_b64, "action_summary": "test"},
        headers={"Host": "127.0.0.1:8765"},
    )
    assert resp_unauth.status_code == 401

    monkeypatch.setattr(runtime.authorizer, "check_capability", lambda _cap: True)
    # Missing API key rejected cleanly with 400
    # Real installations may have a saved default credential. Do not invoke
    # the provider or use that credential in a missing-key unit test.
    monkeypatch.setattr(runtime.vault, "resolve", lambda _credential_id: None)
    resp_nokey = client.post(
        "/api/voice-approval/classify",
        json={"audio_base64": pcm_b64, "action_summary": "test"},
        headers={"Host": "127.0.0.1:8765"},
    )
    assert resp_nokey.status_code == 400
