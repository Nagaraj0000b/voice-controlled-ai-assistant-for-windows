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
    normalize_pcm16_wav_bytes,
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
        ("okay", "approve", 0.78, False, "approve"),
        ("ok", "approve", 0.75, False, "approve"),
        ("sure", "approve", 0.80, False, "approve"),
        ("yeah", "approve", 0.72, False, "approve"),
        ("fine", "approve", 0.75, False, "approve"),
        ("alright", "approve", 0.78, False, "approve"),
        ("sounds good", "approve", 0.82, False, "approve"),
        ("cool", "approve", 0.75, False, "approve"),
        ("approve", "approve", 0.66, False, "approve"),
        ("continue", "approve", 0.88, False, "approve"),
        ("resume", "approve", 0.88, False, "approve"),
        ("grant", "approve", 0.82, False, "approve"),
        ("हाँ कर दो", "approve", 0.91, False, "approve"),
        # Fail-closed against negations & hesitations even if model erroneously says "approve"
        ("don't approve", "approve", 0.99, False, "deny"),
        ("don't do it", "approve", 0.95, False, "deny"),
        ("no thanks", "approve", 0.52, False, "deny"),
        ("forget it", "approve", 0.52, False, "deny"),
        ("leave it", "approve", 0.52, False, "deny"),
        ("nah", "deny", 0.52, True, "deny"),
        ("nope", "deny", 0.52, True, "deny"),
        ("block", "approve", 0.90, False, "deny"),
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
    # Verify response_schema enforces all required fields
    schema = captured["config"].response_schema
    assert set(schema["required"]) == {"transcript", "decision", "confidence", "negated"}
    # Verify inline audio part is audio/wav
    parts = captured["contents"][0].parts
    audio_parts = [p for p in parts if getattr(p, "inline_data", None) is not None]
    assert len(audio_parts) == 1
    assert audio_parts[0].inline_data.mime_type == "audio/wav"


def test_normalize_pcm16_wav_bytes_boosts_quiet_speech_and_skips_silence() -> None:
    import io
    import wave

    # Quiet speech (peak ~0.05) should be boosted cleanly without clipping
    quiet_amp = int(32768 * 0.05)
    quiet_pcm = struct.pack("<" + "h" * 160, *([quiet_amp, -quiet_amp] * 80))
    quiet_wav = pcm16_to_wav_bytes(quiet_pcm)
    norm_wav = normalize_pcm16_wav_bytes(quiet_wav)
    with wave.open(io.BytesIO(norm_wav), "rb") as wf:
        frames = wf.readframes(wf.getnframes())
    norm_samples = struct.unpack(f"<{len(frames) // 2}h", frames)
    norm_peak = max(abs(s) for s in norm_samples) / 32768.0
    assert 0.35 <= norm_peak <= 0.55

    # Pure silence / tiny noise (peak < 0.015) MUST remain untouched
    silent_pcm = struct.pack("<" + "h" * 160, *([10, -10] * 80))
    silent_wav = pcm16_to_wav_bytes(silent_pcm)
    assert normalize_pcm16_wav_bytes(silent_wav) == silent_wav


def test_classify_voice_approval_handles_fenced_and_malformed_json() -> None:
    pcm = struct.pack("<" + "h" * 800, *([100] * 800))
    b64 = base64.b64encode(pcm16_to_wav_bytes(pcm)).decode("ascii")
    req = VoiceApprovalClassifyRequest(audio_base64=b64, mime_type="audio/wav", action_summary="test")

    client = MagicMock()
    client.models.generate_content.return_value = SimpleNamespace(
        text='```json\n{"transcript":"approve","decision":"approve","confidence":0.95,"negated":false}\n```'
    )
    res_ok = classify_voice_approval(req, api_key="test-key-123456", client=client)
    assert res_ok.decision == "approve"
    assert res_ok.transcript == "approve"

    client.models.generate_content.return_value = SimpleNamespace(text="not valid json {{{")
    res_bad = classify_voice_approval(req, api_key="test-key-123456", client=client)
    assert res_bad.decision == "unclear"
    assert res_bad.reason == "malformed_model_output"

    client.models.generate_content.return_value = SimpleNamespace(text="   ")
    res_empty = classify_voice_approval(req, api_key="test-key-123456", client=client)
    assert res_empty.decision == "unclear"
    assert res_empty.reason == "malformed_model_output"


def test_runtime_direct_cancel_and_rest_confirm_fail_closed() -> None:
    # No WS clients connected -> REST confirm callback fails closed (returns None)
    runtime.clients.clear()
    runtime._ws_owners.clear()
    assert runtime.build_active_ws_confirm_callback("req_no_ws") is None

    # Registered direct cancel event is set cleanly by cancel_direct_requests
    ev = runtime.register_direct_cancel_event("owner_test", "req_cancel_1")
    assert not ev.is_set()
    assert runtime.cancel_direct_requests(owner_id="owner_other", request_id="req_cancel_1") == 0
    assert not ev.is_set()
    assert runtime.cancel_direct_requests(owner_id="owner_test", request_id="req_cancel_1") == 1
    assert ev.is_set()
    runtime.clear_direct_cancel_event("owner_test", "req_cancel_1")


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
