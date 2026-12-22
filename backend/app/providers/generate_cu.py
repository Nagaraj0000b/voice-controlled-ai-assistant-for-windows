"""GenerateContent Computer Use control adapter (plain nested JPEG + named `$ref` variant, Phase 2B).

Contract guarantees:
- Preserves model `candidate.content` verbatim across turns (retaining `thought_signature`!).
- Never synthesizes an absent provider call ID; matches results by ordinal & name.
- Never mutates or prunes history in-place (avoids dangling named image references!).
- Sets `HttpRetryOptions(attempts=1)` so `providers/retry.py` is the sole retry owner.
"""

from __future__ import annotations

import time
from typing import Any

from google import genai
from google.genai import types

from ..outcomes import ProviderDiagnostic
from .base import (
    ComputerUseProvider,
    ProviderCall,
    ProviderProfile,
    ProviderResult,
    ProviderStatus,
    ProviderTurn,
    ProviderUsage,
)

_THINKING_MAP: dict[str, types.ThinkingLevel] = {
    "minimal": types.ThinkingLevel.MINIMAL,
    "low": types.ThinkingLevel.LOW,
    "medium": types.ThinkingLevel.MEDIUM,
    "high": types.ThinkingLevel.HIGH,
}

_MEDIA_RESOLUTION_MAP: dict[str, types.MediaResolution] = {
    "low": types.MediaResolution.MEDIA_RESOLUTION_LOW,
    "medium": types.MediaResolution.MEDIA_RESOLUTION_MEDIUM,
    "high": types.MediaResolution.MEDIA_RESOLUTION_HIGH,
}


def parse_gc_response(
    reply: Any,
    *,
    provider: str,
    model: str,
    duration_ms: float,
) -> tuple[ProviderTurn, types.Content | None]:
    """Parse a `generate_content` reply strictly, returning `(ProviderTurn, raw_model_content)`."""
    pf = getattr(reply, "prompt_feedback", None)
    block_reason = getattr(pf, "block_reason", None)
    if block_reason and str(block_reason) not in ("None", "BLOCK_REASON_UNSPECIFIED"):
        return (
            ProviderTurn(
                provider=provider,
                model=model,
                opaque_cursor=None,
                status="blocked",
                diagnostic=ProviderDiagnostic(
                    stage="predict",
                    error_code="prompt_blocked",
                    safe_message=f"Prompt blocked by provider safety filter ({block_reason}).",
                ),
                duration_ms=duration_ms,
            ),
            None,
        )

    usage_obj = getattr(reply, "usage_metadata", None)
    usage = ProviderUsage(
        input_tokens=getattr(usage_obj, "prompt_token_count", None),
        cached_tokens=getattr(usage_obj, "cached_content_token_count", None),
        output_tokens=getattr(usage_obj, "candidates_token_count", None),
        thinking_tokens=getattr(usage_obj, "thoughts_token_count", None),
    )

    candidates = getattr(reply, "candidates", None) or []
    if not candidates or not getattr(candidates[0], "content", None):
        return (
            ProviderTurn(
                provider=provider,
                model=model,
                opaque_cursor=None,
                status="failed",
                usage=usage,
                diagnostic=ProviderDiagnostic(
                    stage="decode",
                    error_code="empty_candidate",
                    safe_message="Provider returned no candidate content.",
                ),
                duration_ms=duration_ms,
            ),
            None,
        )

    cand = candidates[0]
    fr_obj = getattr(cand, "finish_reason", None)
    finish_reason = fr_obj.name if hasattr(fr_obj, "name") else str(fr_obj or "")
    content: types.Content = cand.content

    calls: list[ProviderCall] = []
    text_parts: list[str] = []
    for part in content.parts or []:
        if part.function_call is not None:
            fc = part.function_call
            raw_args = fc.args
            if raw_args is not None and not isinstance(raw_args, dict):
                return (
                    ProviderTurn(
                        provider=provider,
                        model=model,
                        opaque_cursor=None,
                        status="failed",
                        finish_reason=finish_reason,
                        usage=usage,
                        diagnostic=ProviderDiagnostic(
                            stage="decode",
                            error_code="malformed_call",
                            safe_message="Malformed non-object function_call arguments.",
                        ),
                        duration_ms=duration_ms,
                    ),
                    None,
                )
            args = dict(raw_args or {})
            safety = args.get("safety_decision") if isinstance(args.get("safety_decision"), dict) else None
            calls.append(
                ProviderCall(
                    ordinal=len(calls),
                    provider_id=fc.id if fc.id else None,
                    name=(fc.name or "").strip(),
                    args=args,
                    safety_decision=safety,
                )
            )
        elif part.text and not getattr(part, "thought", False):
            text_parts.append(part.text.strip())

    status: ProviderStatus
    if finish_reason.upper() == "MAX_TOKENS":
        status = "incomplete"
        calls = []
    elif "SAFETY" in finish_reason.upper() or "RECITATION" in finish_reason.upper():
        status = "blocked"
        calls = []
    elif finish_reason.upper() != "STOP":
        status = "failed"
        calls = []
    else:
        status = "requires_action" if calls else "completed"

    return (
        ProviderTurn(
            provider=provider,
            model=model,
            opaque_cursor=None,
            status=status,
            calls=calls,
            public_text=" ".join(text_parts).strip(),
            finish_reason=finish_reason or None,
            usage=usage,
            duration_ms=duration_ms,
        ),
        content,
    )


class GenerateContentComputerUseProvider(ComputerUseProvider):
    """GenerateContent Desktop/Browser Computer Use adapter (plain nested or named `$ref`)."""

    api_version = "v1"

    def __init__(
        self,
        *,
        api_key: str,
        named_refs: bool = False,
        client: genai.Client | None = None,
    ) -> None:
        self._named_refs = named_refs
        self.route_name = "generate_cu_ref" if named_refs else "generate_cu"
        self._owns_client = client is None
        self._client = client or genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                api_version=self.api_version,
                timeout=45000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        self._history: list[types.Content] = []
        self._config: types.GenerateContentConfig | None = None
        self._model = ""
        self._turn_counter = 0

    def set_thinking_level(self, level: str) -> None:
        """Dynamically adjust `thinking_config` for the next turn without resetting prompt history."""
        if self._config is None:
            return
        lvl = _THINKING_MAP.get((level or "").strip().lower())
        if lvl is None:
            return
        self._config = self._config.model_copy(
            update={"thinking_config": types.ThinkingConfig(thinking_level=lvl)}
        )

    @property
    def history_length(self) -> int:
        return len(self._history)

    def start(
        self,
        *,
        goal: str,
        jpeg_bytes: bytes,
        profile: ProviderProfile,
        deadline_s: float,
        image_mime_type: str = "image/png",
    ) -> ProviderTurn:
        self._model = profile.model
        self._turn_counter = 1
        env_enum = (
            types.Environment.ENVIRONMENT_BROWSER
            if profile.environment == "browser"
            else types.Environment.ENVIRONMENT_DESKTOP
        )
        tools: list[types.Tool] = [
            types.Tool(
                computer_use=types.ComputerUse(
                    environment=env_enum,
                    enable_prompt_injection_detection=profile.enable_prompt_injection_detection,
                )
            )
        ]
        thinking_cfg = (
            types.ThinkingConfig(thinking_level=_THINKING_MAP[profile.thinking_level.lower()])
            if profile.thinking_level and profile.thinking_level.lower() in _THINKING_MAP
            else None
        )
        media_res = (
            _MEDIA_RESOLUTION_MAP.get(profile.media_resolution.lower())
            if profile.media_resolution
            else None
        )
        cfg_kwargs: dict[str, Any] = {
            "system_instruction": profile.system_instruction,
            "tools": tools,
            "thinking_config": thinking_cfg,
            "temperature": profile.temperature,
        }
        if media_res is not None:
            cfg_kwargs["media_resolution"] = media_res
        self._config = types.GenerateContentConfig(**cfg_kwargs)
        self._history = [
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(text=goal),
                    types.Part.from_bytes(data=jpeg_bytes, mime_type=image_mime_type),
                ],
            )
        ]
        t0 = time.perf_counter()
        reply = self._client.models.generate_content(
            model=self._model,
            contents=self._history,
            config=self._config,
        )
        turn, raw_content = parse_gc_response(
            reply,
            provider=self.route_name,
            model=self._model,
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )
        if raw_content is not None:
            self._history.append(raw_content)
        return turn

    def advance(
        self,
        *,
        turn: ProviderTurn,
        ordered_results: list[ProviderResult],
        deadline_s: float,
    ) -> ProviderTurn:
        if self._config is None:
            raise ValueError("GenerateContentComputerUseProvider.advance called before start().")
        next_counter = self._turn_counter + 1
        parts: list[types.Part] = []
        for idx, res in enumerate(ordered_results):
            payload = dict(res.observed)
            if res.approved_for_this_call:
                payload["safety_acknowledgement"] = True

            mime = res.image_mime_type or "image/png"
            ext = "png" if "png" in mime else "jpg"
            if self._named_refs:
                ref_name = f"after_t{next_counter}_{idx}.{ext}"
                payload["image_ref"] = {"$ref": ref_name}
                img_part = types.FunctionResponsePart(
                    inline_data=types.FunctionResponseBlob(
                        data=res.post_jpeg,
                        mime_type=mime,
                        display_name=ref_name,
                    )
                )
            else:
                img_part = types.FunctionResponsePart(
                    inline_data=types.FunctionResponseBlob(
                        data=res.post_jpeg,
                        mime_type=mime,
                    )
                )

            # Never synthesize an absent provider_id
            fr_kwargs: dict[str, Any] = {
                "name": res.name,
                "response": payload,
                "parts": [img_part],
            }
            if res.provider_id is not None:
                fr_kwargs["id"] = res.provider_id
            parts.append(types.Part(function_response=types.FunctionResponse(**fr_kwargs)))

        candidate_history = [*self._history, types.Content(role="user", parts=parts)]
        t0 = time.perf_counter()
        reply = self._client.models.generate_content(
            model=self._model,
            contents=candidate_history,
            config=self._config,
        )
        next_turn, raw_content = parse_gc_response(
            reply,
            provider=self.route_name,
            model=self._model,
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )
        if raw_content is not None:
            self._history = [*candidate_history, raw_content]
            self._turn_counter = next_counter
        return next_turn

    def close(self) -> None:
        if self._owns_client:
            try:
                self._client.close()
            except Exception:
                pass
