"""Unit tests for hardened providers/base.py and providers/generate_cu.py (v1.17.23)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.providers.base import ProviderProfile, ProviderResult, ProviderUsage
from app.providers.generate_cu import GenerateContentComputerUseProvider, parse_gc_response


def _make_reply(*, finish_reason: str = "STOP", parts=None, usage=None):
    return SimpleNamespace(
        prompt_feedback=None,
        usage_metadata=usage,
        candidates=[
            SimpleNamespace(
                finish_reason=finish_reason,
                content=SimpleNamespace(role="model", parts=parts or []),
            )
        ],
    )


def test_parse_gc_response_enforces_diagnostics_blocked_reasons_and_empty_call_name() -> None:
    # PROHIBITED_CONTENT & SPII must classify as blocked with zero calls and diagnostic
    for fr in ("PROHIBITED_CONTENT", "SPII", "FinishReason.SAFETY", "RECITATION"):
        rep = _make_reply(
            finish_reason=fr,
            parts=[SimpleNamespace(function_call=SimpleNamespace(id="c1", name="click", args={"x": 10}))],
        )
        turn, _ = parse_gc_response(rep, provider="generate_cu", model="gemini-3.5-flash-lite", duration_ms=12.0)
        assert turn.status == "blocked" and not turn.calls
        assert turn.diagnostic is not None and turn.is_terminal is True

    # MAX_TOKENS withholds calls and marks incomplete
    rep_mt = _make_reply(
        finish_reason="MAX_TOKENS",
        parts=[SimpleNamespace(function_call=SimpleNamespace(id="c1", name="click", args={"x": 10}))],
    )
    turn_mt, _ = parse_gc_response(rep_mt, provider="generate_cu", model="gemini-3.5-flash-lite", duration_ms=5.0)
    assert turn_mt.status == "incomplete" and not turn_mt.calls and turn_mt.diagnostic is not None

    # Empty function_call name fails decode cleanly
    rep_bad = _make_reply(
        finish_reason="STOP",
        parts=[SimpleNamespace(function_call=SimpleNamespace(id="c1", name="   ", args={}))],
    )
    turn_bad, raw = parse_gc_response(rep_bad, provider="generate_cu", model="gemini-3.5-flash-lite", duration_ms=1.0)
    assert turn_bad.status == "failed" and raw is None
    assert turn_bad.diagnostic is not None and turn_bad.diagnostic.error_code == "malformed_call"


def test_generate_cu_enforces_png_invariant_context_manager_and_telemetry() -> None:
    fake_client = MagicMock()
    usage = SimpleNamespace(
        prompt_token_count=120,
        cached_content_token_count=40,
        candidates_token_count=25,
        thoughts_token_count=10,
    )
    fake_client.models.generate_content.return_value = _make_reply(
        finish_reason="STOP",
        parts=[SimpleNamespace(function_call=SimpleNamespace(id="p1", name="click", args={"x": 100, "y": 200}))],
        usage=usage,
    )

    profile = ProviderProfile(model="gemini-3.5-flash-lite", system_instruction="sys", thinking_level="low")
    with GenerateContentComputerUseProvider(api_key="unused", client=fake_client) as prov:
        # Non-PNG mime_type strictly rejected (Native CU PNG invariant)
        with pytest.raises(ValueError, match="image/png"):
            prov.start(goal="g", jpeg_bytes=b"PNG", profile=profile, deadline_s=5.0, image_mime_type="image/jpeg")

        turn = prov.start(goal="g", jpeg_bytes=b"\x89PNGdata", profile=profile, deadline_s=5.0)
        assert turn.status == "requires_action" and turn.has_calls is True
        assert turn.request_bytes == len(b"\x89PNGdata")
        assert turn.usage.total_tokens == 155

        # Empty results rejected before network call
        with pytest.raises(ValueError, match="at least one result"):
            prov.advance(turn=turn, ordered_results=[], deadline_s=5.0)

        # JPEG result rejected in advance() too
        bad_res = ProviderResult(0, "p1", "click", "issued", "issued", {"ok": True}, b"JPG", image_mime_type="image/jpeg")
        with pytest.raises(ValueError, match="image/png"):
            prov.advance(turn=turn, ordered_results=[bad_res], deadline_s=5.0)

        snap = prov.debug_snapshot()
        assert snap["total_requests"] == 1
        assert snap["total_calls_parsed"] == 1
        assert snap["total_cached_tokens"] == 40
        assert "GenerateCU" in prov.format_debug_report()

    # Post-close calls fail fast
    with pytest.raises(RuntimeError, match="closed"):
        prov.start(goal="g", jpeg_bytes=b"\x89PNG", profile=profile, deadline_s=5.0)
