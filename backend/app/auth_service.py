"""Gemini v1beta authentication and Voices API integration.

Uses `google-genai` >= 3.12.0 with explicit `v1beta` routing to mint short-lived
ephemeral auth tokens (`POST /v1beta/auth_tokens`) and retrieve prebuilt preset
voices (`GET /v1beta/voices?type=prebuilt`) without ever logging or persisting
the user's AI Studio API key.
"""

from __future__ import annotations

import datetime
import logging
import re
import threading
from typing import Any

from google import genai

from .schemas import EphemeralTokenResponse, VoicePreset, VoicesResponse

logger = logging.getLogger(__name__)

DEFAULT_LIVE_MODEL = "gemini-live-1"
MIN_EXPIRE_MINUTES = 1
MAX_EXPIRE_MINUTES = 60
MIN_NEW_SESSION_SECONDS = 10
MAX_VOICES_LIMIT = 200

_CONTROL_OR_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")
_AI_STUDIO_KEY_RE = re.compile(r"AIza[A-Za-z0-9_-]{8,}")
_QUERY_KEY_RE = re.compile(r"([?&](?:key|api_key|token)=)[^&\s'\"]+", re.IGNORECASE)
_AUTH_TOKEN_RE = re.compile(r"auth_tokens/[A-Za-z0-9._-]+")
_AUTH_ERROR_MARKERS = ("401", "403", "API_KEY_INVALID", "PERMISSION_DENIED", "UNAUTHENTICATED")

_stats_lock = threading.Lock()
_stats: dict[str, int] = {
    "tokens_minted": 0,
    "token_errors": 0,
    "validations_ok": 0,
    "validations_failed": 0,
    "voices_api_hits": 0,
    "voices_fallback_hits": 0,
}

# Curated top Gemini Live voices shown immediately and used as a fallback if
# the Voices API endpoint is temporarily unavailable or rate-limited.
CURATED_VOICES: tuple[VoicePreset, ...] = (
    VoicePreset(name="Puck", label="Puck", description="Upbeat, crisp, conversational"),
    VoicePreset(name="Zephyr", label="Zephyr", description="Bright, clear, energetic"),
    VoicePreset(name="Kore", label="Kore", description="Firm, calm, natural"),
    VoicePreset(name="Charon", label="Charon", description="Informative, deep, steady"),
    VoicePreset(name="Fenrir", label="Fenrir", description="Excitable, warm, expressive"),
    VoicePreset(name="Aoede", label="Aoede", description="Breezy, smooth, friendly"),
    VoicePreset(name="Leda", label="Leda", description="Youthful, poised, articulate"),
    VoicePreset(name="Orus", label="Orus", description="Confident, grounded, direct"),
)


def debug_snapshot() -> dict[str, Any]:
    """Return secret-free auth & voice service counters for testing-mode diagnostics."""
    with _stats_lock:
        return {
            "curated_voices": len(CURATED_VOICES),
            "stats": dict(_stats),
        }


def format_debug_report() -> str:
    """Return a compact single-line testing-mode summary (never includes keys or tokens)."""
    s = debug_snapshot()["stats"]
    return (
        f"AuthService tokens_minted={s['tokens_minted']} token_errors={s['token_errors']} "
        f"valid_ok={s['validations_ok']} valid_fail={s['validations_failed']} "
        f"voices_api={s['voices_api_hits']} voices_fallback={s['voices_fallback_hits']}"
    )


def _redact_secret_text(text: str, api_key: str = "") -> str:
    """Scrub API keys, query secrets, and ephemeral tokens before surfacing errors."""
    out = str(text or "")
    cleaned_key = api_key.strip() if api_key else ""
    if cleaned_key and len(cleaned_key) >= 6:
        out = out.replace(cleaned_key, "[REDACTED_KEY]")
    out = _AI_STUDIO_KEY_RE.sub("[REDACTED_KEY]", out)
    out = _QUERY_KEY_RE.sub(r"\1[REDACTED]", out)
    out = _AUTH_TOKEN_RE.sub("auth_tokens/[REDACTED]", out)
    out = " ".join(out.split())
    return out[:280]


def _close_client_quietly(client: Any) -> None:
    close_fn = getattr(client, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def _curated_copy(limit: int | None = None) -> list[VoicePreset]:
    items = list(CURATED_VOICES)
    if limit is not None:
        return items[: max(1, limit)]
    return items


def _build_v1beta_client(api_key: str) -> genai.Client:
    """Create a short-lived `google-genai` client explicitly targeting `v1beta`.

    Why:
        `google-genai >= 3.0.0` defaults to `v1`, whereas Live API ephemeral
        tokens (`/v1beta/auth_tokens`) and Voices (`/v1beta/voices`) require
        `v1beta`.

    Args:
        api_key: User-supplied Google AI Studio API key (never logged).

    Returns:
        Configured `genai.Client` instance.

    Raises:
        ValueError: If `api_key` is blank or contains control characters / whitespace.
    """
    cleaned = api_key.strip() if isinstance(api_key, str) else ""
    if not cleaned:
        raise ValueError("AI Studio API key must not be empty.")
    if _CONTROL_OR_WS_RE.search(cleaned):
        raise ValueError("AI Studio API key contains invalid whitespace or control characters.")
    return genai.Client(api_key=cleaned, http_options={"api_version": "v1beta"})


def mint_ephemeral_token(
    api_key: str,
    model: str = DEFAULT_LIVE_MODEL,
    expire_minutes: int = 30,
    new_session_expire_seconds: int = 120,
) -> EphemeralTokenResponse:
    """Mint a single-use short-lived Gemini Live ephemeral token on `v1beta`.

    Strategy:
        Exchanging the master AI Studio API key on localhost for an ephemeral
        token (`auth_tokens/...`) prevents the long-lived API key from appearing
        in browser WebSocket query strings while still letting the browser open
        a direct WebSocket to Google with zero audio proxy hop latency.
    """
    client = _build_v1beta_client(api_key)
    safe_model = (model or "").strip() or DEFAULT_LIVE_MODEL
    clamped_minutes = max(MIN_EXPIRE_MINUTES, min(MAX_EXPIRE_MINUTES, int(expire_minutes)))
    clamped_new_sess_s = max(
        MIN_NEW_SESSION_SECONDS,
        min(clamped_minutes * 60, int(new_session_expire_seconds)),
    )

    now = datetime.datetime.now(tz=datetime.timezone.utc)
    expire_time = now + datetime.timedelta(minutes=clamped_minutes)
    new_session_expire_time = now + datetime.timedelta(seconds=clamped_new_sess_s)

    try:
        try:
            token_obj = client.auth_tokens.create(
                config={
                    "uses": 1,
                    "expire_time": expire_time,
                    "new_session_expire_time": new_session_expire_time,
                }
            )
        except Exception as exc:
            with _stats_lock:
                _stats["token_errors"] += 1
            safe_err = _redact_secret_text(str(exc), api_key)
            logger.warning("auth_service: ephemeral token mint failed (%s)", safe_err)
            raise RuntimeError(f"Failed to mint ephemeral token: {safe_err}") from exc

        token_name = str(getattr(token_obj, "name", "") or "").strip()
        if not token_name:
            with _stats_lock:
                _stats["token_errors"] += 1
            raise RuntimeError("Gemini Auth Tokens API returned an empty token name.")

        with _stats_lock:
            _stats["tokens_minted"] += 1

        return EphemeralTokenResponse(
            token=token_name,
            model=safe_model,
            expires_at=expire_time.isoformat(),
            api_version="v1beta",
        )
    finally:
        _close_client_quietly(client)


def validate_key_and_list_voices(api_key: str, max_voices: int = 80) -> VoicesResponse:
    """Validate an AI Studio API key and retrieve prebuilt Gemini Live voices.

    Attempts `GET /v1beta/voices?type=prebuilt` via `client.voices.list` first,
    merging curated presets at the top. If the Voices endpoint is unavailable
    for the account tier, falls back to a lightweight `models.list` check so key
    validity is still accurately verified.
    """
    cap = max(1, min(MAX_VOICES_LIMIT, int(max_voices)))
    try:
        client = _build_v1beta_client(api_key)
    except ValueError as exc:
        with _stats_lock:
            _stats["validations_failed"] += 1
        return VoicesResponse(
            valid=False,
            voices=_curated_copy(cap),
            source="fallback",
            message=str(exc),
        )

    try:
        # 1. Try v1beta Voices API (Gemini 4 Live extended voice library)
        try:
            voices_api = getattr(client, "voices", None)
            if voices_api is not None and hasattr(voices_api, "list"):
                merged: list[VoicePreset] = _curated_copy(cap)
                seen: set[str] = {v.name.lower() for v in merged}
                if len(merged) < cap:
                    pager: Any = voices_api.list(type_=["prebuilt"])
                    for voice in pager:
                        raw_name = getattr(voice, "name", None) or getattr(voice, "voice_name", None)
                        if not raw_name:
                            continue
                        short_name = str(raw_name).split("/")[-1].strip()
                        if not short_name or short_name.lower() in seen:
                            continue
                        seen.add(short_name.lower())
                        desc = " ".join(str(getattr(voice, "description", "") or "").split())[:160]
                        merged.append(VoicePreset(name=short_name, label=short_name, description=desc))
                        if len(merged) >= cap:
                            break
                with _stats_lock:
                    _stats["validations_ok"] += 1
                    _stats["voices_api_hits"] += 1
                return VoicesResponse(
                    valid=True,
                    voices=merged,
                    source="api",
                    message=f"Verified key and loaded {len(merged)} preset voices.",
                )
        except Exception as voices_exc:
            # Distinguish auth errors from endpoint unavailability
            safe_err = _redact_secret_text(str(voices_exc), api_key)
            upper_err = safe_err.upper()
            if any(code in upper_err for code in _AUTH_ERROR_MARKERS):
                with _stats_lock:
                    _stats["validations_failed"] += 1
                return VoicesResponse(
                    valid=False,
                    voices=_curated_copy(cap),
                    source="fallback",
                    message=f"API key rejected: {safe_err}",
                )
            logger.debug("auth_service: voices endpoint unavailable, falling back to models.list (%s)", safe_err)

        # 2. Fallback verification via models.list (minimal metadata call)
        try:
            model_iter = iter(client.models.list(config={"page_size": 1}))
            next(model_iter, None)
            with _stats_lock:
                _stats["validations_ok"] += 1
                _stats["voices_fallback_hits"] += 1
            return VoicesResponse(
                valid=True,
                voices=_curated_copy(cap),
                source="fallback",
                message="API key verified. Using curated Gemini Live voice presets.",
            )
        except Exception as exc:
            with _stats_lock:
                _stats["validations_failed"] += 1
            safe_err = _redact_secret_text(str(exc), api_key)
            return VoicesResponse(
                valid=False,
                voices=_curated_copy(cap),
                source="fallback",
                message=f"API key verification failed: {safe_err}",
            )
    finally:
        _close_client_quietly(client)
