"""Unit tests for hardened auth_service.py and providers/capabilities.py (v1.17.18)."""

from __future__ import annotations

import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app import auth_service
from app.providers.capabilities import CapabilityCache, CapabilityKey


def _make_cap_key(model: str = "gemini-3.5-flash-lite", alias: str = "p1") -> CapabilityKey:
    return CapabilityKey(
        project_alias=alias,
        endpoint="generate_content",
        api_version="v1",
        sdk="google-genai",
        model=model,
        environment="windows",
        image_layout="png",
        injection_detection=True,
        custom_tool_mix=False,
        thinking_level="low",
    )


def test_auth_service_redacts_secrets_clamps_ttl_and_isolates_curated_voices() -> None:
    secret_key = "AIzaSySecretKeyLeakTest1234567890"

    # Reject keys with control characters / header injection
    with pytest.raises(ValueError, match="control characters"):
        auth_service.mint_ephemeral_token("AIzaSyValid\r\nX-Evil: 1")

    # Error messages must NEVER leak the raw API key or query string secrets
    failing_client = MagicMock()
    failing_client.auth_tokens.create.side_effect = RuntimeError(
        f"403 POST https://generativelanguage.googleapis.com/v1beta/auth_tokens?key={secret_key} auth_tokens/tok_abc"
    )
    with patch("app.auth_service.genai.Client", return_value=failing_client):
        with pytest.raises(RuntimeError) as exc_info:
            auth_service.mint_ephemeral_token(secret_key, expire_minutes=999, new_session_expire_seconds=99999)
    msg = str(exc_info.value)
    assert secret_key not in msg
    assert "tok_abc" not in msg
    assert "[REDACTED" in msg
    assert failing_client.close.called

    # Clamped expire_minutes <= 60 and new_session_expire_seconds <= expire_minutes * 60
    captured_cfg = {}
    ok_client = MagicMock()

    def _create(*, config):
        captured_cfg.update(config)
        return SimpleNamespace(name="auth_tokens/live_ok_1")

    ok_client.auth_tokens.create.side_effect = _create
    with patch("app.auth_service.genai.Client", return_value=ok_client):
        resp = auth_service.mint_ephemeral_token(
            secret_key,
            model="   ",
            expire_minutes=2,
            new_session_expire_seconds=9999,
        )
    assert resp.model == auth_service.DEFAULT_LIVE_MODEL
    assert resp.token == "auth_tokens/live_ok_1"
    assert captured_cfg["new_session_expire_time"] <= captured_cfg["expire_time"]
    assert ok_client.close.called

    # Returned voices list is isolated from CURATED_VOICES and deduplicates case-insensitively
    voices_client = MagicMock()
    voices_client.voices.list.return_value = [
        SimpleNamespace(name="voices/puck", description="dup lower"),
        SimpleNamespace(name="voices/Lyra", description="Warm\nvoice"),
    ]
    with patch("app.auth_service.genai.Client", return_value=voices_client):
        vres = auth_service.validate_key_and_list_voices(secret_key, max_voices=20)
    assert vres.valid is True and vres.source == "api"
    names = [v.name for v in vres.voices]
    assert names.count("Puck") == 1 and "puck" not in names
    assert "Lyra" in names
    vres.voices.clear()
    assert len(auth_service.CURATED_VOICES) >= 8
    assert "AuthService" in auth_service.format_debug_report()


def test_capability_cache_ttl_bounds_unknown_invalidation_and_telemetry() -> None:
    now = [100.0]
    cache = CapabilityCache(ttl_seconds=10.0, max_entries=3, clock=lambda: now[0])

    k1 = _make_cap_key(alias="a1")
    k2 = _make_cap_key(alias="a2")
    k3 = _make_cap_key(alias="a3")
    k4 = _make_cap_key(alias="a4")

    assert cache.get(k1) == ("unknown", "")
    cache.set(k1, "supported", "ok", ttl_seconds=5.0)
    cache.set(k2, "unavailable", "unsupported", ttl_seconds=20.0)
    cache.set(k3, "supported", "ok", ttl_seconds=30.0)
    assert cache.get(k1) == ("supported", "ok")

    # Setting 4th entry evicts soonest-expiring (k1 at t=105)
    cache.set(k4, "supported", "ok", ttl_seconds=40.0)
    assert len(cache) == 3
    assert cache.get(k1) == ("unknown", "")
    assert cache.get(k4) == ("supported", "ok")

    # Setting state="unknown" invalidates the entry
    cache.set(k4, "unknown")
    assert cache.get(k4) == ("unknown", "")

    # Advancing clock expires k2 (t=120) while k3 (t=130) remains valid
    now[0] = 125.0
    assert cache.prune_expired() == 1
    assert cache.get(k2) == ("unknown", "")
    assert cache.get(k3) == ("supported", "ok")

    snap = cache.debug_snapshot()
    assert snap["capacity_evictions"] == 1
    assert snap["expired_evictions"] >= 1
    assert "CapabilityCache" in cache.format_debug_report()

    with pytest.raises(ValueError, match="positive finite"):
        CapabilityCache(ttl_seconds=0.0)
