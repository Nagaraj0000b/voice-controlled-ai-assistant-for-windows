"""Gemini v1beta authentication and Voices API integration.

Uses `google-genai` >= 3.12.0 with explicit `v1beta` routing to mint short-lived
ephemeral auth tokens (`POST /v1beta/auth_tokens`) and retrieve prebuilt preset
voices (`GET /v1beta/voices?type=prebuilt`) without ever logging or persisting
the user's AI Studio API key.
"""

from __future__ import annotations

import datetime
from typing import Any

from google import genai

from .schemas import EphemeralTokenResponse, VoicePreset, VoicesResponse

# Curated top Gemini Live voices shown immediately and used as a fallback if
# the Voices API endpoint is temporarily unavailable or rate-limited.
CURATED_VOICES: list[VoicePreset] = [
    VoicePreset(name="Puck", label="Puck", description="Upbeat, crisp, conversational"),
    VoicePreset(name="Zephyr", label="Zephyr", description="Bright, clear, energetic"),
    VoicePreset(name="Kore", label="Kore", description="Firm, calm, natural"),
    VoicePreset(name="Charon", label="Charon", description="Informative, deep, steady"),
    VoicePreset(name="Fenrir", label="Fenrir", description="Excitable, warm, expressive"),
    VoicePreset(name="Aoede", label="Aoede", description="Breezy, smooth, friendly"),
    VoicePreset(name="Leda", label="Leda", description="Youthful, poised, articulate"),
    VoicePreset(name="Orus", label="Orus", description="Confident, grounded, direct"),
]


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
        ValueError: If `api_key` is blank.
    """
    cleaned = api_key.strip()
    if not cleaned:
        raise ValueError("AI Studio API key must not be empty.")
    return genai.Client(api_key=cleaned, http_options={"api_version": "v1beta"})


def mint_ephemeral_token(
    api_key: str,
    model: str = "gemini-live-1",
    expire_minutes: int = 30,
    new_session_expire_seconds: int = 120,
) -> EphemeralTokenResponse:
    """Mint a single-use short-lived Gemini Live ephemeral token on `v1beta`.

    Strategy:
        Exchanging the master AI Studio API key on localhost for an ephemeral
        token (`auth_tokens/...`) prevents the long-lived API key from appearing
        in browser WebSocket query strings while still letting the browser open
        a direct WebSocket to Google with zero audio proxy hop latency.

    Args:
        api_key: User's Google AI Studio API key.
        model: Target Gemini Live model string.
        expire_minutes: Overall token lifetime in minutes.
        new_session_expire_seconds: Window in seconds to initiate the WS handshake.

    Returns:
        `EphemeralTokenResponse` containing the `auth_tokens/...` name and expiry.

    Raises:
        ValueError: If `api_key` is empty.
        RuntimeError: If the Gemini Auth Tokens API rejects the request.
    """
    client = _build_v1beta_client(api_key)
    now = datetime.datetime.now(tz=datetime.timezone.utc)
    expire_time = now + datetime.timedelta(minutes=expire_minutes)
    new_session_expire_time = now + datetime.timedelta(seconds=new_session_expire_seconds)

    try:
        token_obj = client.auth_tokens.create(
            config={
                "uses": 1,
                "expire_time": expire_time,
                "new_session_expire_time": new_session_expire_time,
            }
        )
    except Exception as exc:
        raise RuntimeError(f"Failed to mint ephemeral token: {exc}") from exc

    token_name = getattr(token_obj, "name", None)
    if not token_name:
        raise RuntimeError("Gemini Auth Tokens API returned an empty token name.")

    return EphemeralTokenResponse(
        token=str(token_name),
        model=model,
        expires_at=expire_time.isoformat(),
        api_version="v1beta",
    )


def validate_key_and_list_voices(api_key: str, max_voices: int = 80) -> VoicesResponse:
    """Validate an AI Studio API key and retrieve prebuilt Gemini Live voices.

    Attempts `GET /v1beta/voices?type=prebuilt` via `client.voices.list` first,
    merging curated presets at the top. If the Voices endpoint is unavailable
    for the account tier, falls back to a lightweight `models.list` check so key
    validity is still accurately verified.

    Args:
        api_key: User-supplied Google AI Studio API key.
        max_voices: Maximum number of preset voices to return to the UI picker.

    Returns:
        `VoicesResponse` indicating validity and available voices.
    """
    try:
        client = _build_v1beta_client(api_key)
    except ValueError as exc:
        return VoicesResponse(
            valid=False,
            voices=CURATED_VOICES,
            source="fallback",
            message=str(exc),
        )

    # 1. Try v1beta Voices API (Gemini 4 Live extended voice library)
    try:
        voices_api = getattr(client, "voices", None)
        if voices_api is not None and hasattr(voices_api, "list"):
            seen: set[str] = {v.name for v in CURATED_VOICES}
            merged: list[VoicePreset] = list(CURATED_VOICES)
            pager: Any = voices_api.list(type_=["prebuilt"])
            for voice in pager:
                raw_name = getattr(voice, "name", None) or getattr(voice, "voice_name", None)
                if not raw_name:
                    continue
                short_name = str(raw_name).split("/")[-1]
                if short_name in seen:
                    continue
                seen.add(short_name)
                desc = getattr(voice, "description", "") or ""
                merged.append(VoicePreset(name=short_name, label=short_name, description=str(desc)))
                if len(merged) >= max_voices:
                    break
            return VoicesResponse(
                valid=True,
                voices=merged,
                source="api",
                message=f"Verified key and loaded {len(merged)} preset voices.",
            )
    except Exception as voices_exc:
        # Distinguish auth errors from endpoint unavailability
        err_text = str(voices_exc)
        if any(code in err_text for code in ("401", "403", "API_KEY_INVALID", "PERMISSION_DENIED")):
            return VoicesResponse(
                valid=False,
                voices=CURATED_VOICES,
                source="fallback",
                message=f"API key rejected: {err_text}",
            )

    # 2. Fallback verification via models.list (minimal metadata call)
    try:
        model_iter = iter(client.models.list(config={"page_size": 1}))
        next(model_iter, None)
        return VoicesResponse(
            valid=True,
            voices=CURATED_VOICES,
            source="fallback",
            message="API key verified. Using curated Gemini Live voice presets.",
        )
    except Exception as exc:
        return VoicesResponse(
            valid=False,
            voices=CURATED_VOICES,
            source="fallback",
            message=f"API key verification failed: {exc}",
        )
