"""GenerateContent Computer Use control adapter (plain nested JPEG + named `$ref` variant, Phase 2B).

Contract guarantees:
- Preserves model `candidate.content` verbatim across turns (retaining `thought_signature`!).
- Never synthesizes an absent provider call ID; matches results by ordinal & name.
- Never mutates or prunes history in-place (avoids dangling named image references!).
- Sets `HttpRetryOptions(attempts=1)` so `providers/retry.py` is the sole retry owner.
"""

from __future__ import annotations

import logging
import threading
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

logger = logging.getLogger(__name__)

_NATIVE_CU_MIME = "image/png"
_BLOCKED_FINISH_MARKERS: tuple[str, ...] = (
    "SAFETY",
    "RECITATION",
    "BLOCKLIST",
    "PROHIBITED_CONTENT",
    "SPII",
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


def _require_native_png_mime(mime_type: str | None) -> str:
    """Enforce the Native CU PNG invariant (`mime_type='image/png'`)."""
    mime = (mime_type or _NATIVE_CU_MIME).strip().lower()
    if mime != _NATIVE_CU_MIME:
        raise ValueError(
            f"Native GenerateContent Computer Use strictly requires mime_type='image/png', got {mime_type!r}."
        )
    return _NATIVE_CU_MIME


def parse_gc_response(
    reply: Any,
    *,
    provider: str,
    model: str,
    duration_ms: float,
    request_bytes: int | None = None,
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
                request_bytes=request_bytes,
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
                request_bytes=request_bytes,
                duration_ms=duration_ms,
            ),
            None,
        )

    cand = candidates[0]
    fr_obj = getattr(cand, "finish_reason", None)
    finish_reason = fr_obj.name if hasattr(fr_obj, "name") else str(fr_obj or "")
    fr_norm = finish_reason.upper().rsplit(".", 1)[-1]
    content: types.Content = cand.content

    calls: list[ProviderCall] = []
    text_parts: list[str] = []
    for part in getattr(content, "parts", None) or []:
        fc = getattr(part, "function_call", None)
        if fc is not None:
            fc_name = str(getattr(fc, "name", "") or "").strip()
            raw_args = getattr(fc, "args", None)
            if not fc_name or (raw_args is not None and not isinstance(raw_args, dict)):
                return (
                    ProviderTurn(
                        provider=provider,
                        model=model,
                        opaque_cursor=None,
                        status="failed",
                        finish_reason=finish_reason or None,
                        usage=usage,
                        diagnostic=ProviderDiagnostic(
                            stage="decode",
                            error_code="malformed_call",
                            safe_message=(
                                "Malformed function_call with empty name."
                                if not fc_name
                                else "Malformed non-object function_call arguments."
                            ),
                        ),
                        request_bytes=request_bytes,
                        duration_ms=duration_ms,
                    ),
                    None,
                )
            args = dict(raw_args or {})
            safety = args.get("safety_decision") if isinstance(args.get("safety_decision"), dict) else None
            fc_id = getattr(fc, "id", None)
            calls.append(
                ProviderCall(
                    ordinal=len(calls),
                    provider_id=fc_id if fc_id else None,
                    name=fc_name,
                    args=args,
                    safety_decision=safety,
                )
            )
        else:
            part_text = getattr(part, "text", None)
            if part_text and not getattr(part, "thought", False):
                stripped = part_text.strip()
                if stripped:
                    text_parts.append(stripped)

    status: ProviderStatus
    diagnostic: ProviderDiagnostic | None = None
    if fr_norm == "MAX_TOKENS":
        status = "incomplete"
        calls = []
        diagnostic = ProviderDiagnostic(
            stage="predict",
            error_code="finish_max_tokens",
            safe_message="Provider response truncated at MAX_TOKENS; tool calls withheld.",
        )
    elif any(marker in fr_norm for marker in _BLOCKED_FINISH_MARKERS):
        status = "blocked"
        calls = []
        diagnostic = ProviderDiagnostic(
            stage="predict",
            error_code=f"finish_{fr_norm.lower()}",
            safe_message=f"Provider response blocked ({finish_reason}).",
        )
    elif fr_norm != "STOP":
        status = "failed"
        calls = []
        diagnostic = ProviderDiagnostic(
            stage="predict",
            error_code=f"finish_{(fr_norm or 'unknown').lower()}",
            safe_message=f"Unexpected provider finish_reason: {finish_reason or 'empty'}.",
        )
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
            diagnostic=diagnostic,
            request_bytes=request_bytes,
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
        self._lock = threading.Lock()
        self._history: list[types.Content] = []
        self._config: types.GenerateContentConfig | None = None
        self._model = ""
        self._turn_counter = 0
        self._closed = False
        self._total_requests = 0
        self._total_calls_parsed = 0
        self._total_input_tokens = 0
        self._total_output_tokens = 0
        self._total_cached_tokens = 0
        self._total_request_bytes = 0

    def debug_snapshot(self) -> dict[str, Any]:
        """Return secret-free turn, token, and payload telemetry for testing mode."""
        with self._lock:
            return {
                "route_name": self.route_name,
                "model": self._model,
                "named_refs": self._named_refs,
                "turn_counter": self._turn_counter,
                "history_length": len(self._history),
                "closed": self._closed,
                "total_requests": self._total_requests,
                "total_calls_parsed": self._total_calls_parsed,
                "total_input_tokens": self._total_input_tokens,
                "total_output_tokens": self._total_output_tokens,
                "total_cached_tokens": self._total_cached_tokens,
                "total_request_bytes": self._total_request_bytes,
            }

    def format_debug_report(self) -> str:
        """Return a compact single-line testing-mode summary."""
        s = self.debug_snapshot()
        return (
            f"GenerateCU({s['route_name']}) model={s['model'] or 'unset'} "
            f"turns={s['turn_counter']} hist={s['history_length']} reqs={s['total_requests']} "
            f"calls={s['total_calls_parsed']} in_tok={s['total_input_tokens']} "
            f"cached_tok={s['total_cached_tokens']} bytes={s['total_request_bytes']}"
        )

    def _record_turn_telemetry(self, turn: ProviderTurn, req_bytes: int) -> None:
        with self._lock:
            self._total_requests += 1
            self._total_calls_parsed += len(turn.calls)
            self._total_input_tokens += turn.usage.input_tokens or 0
            self._total_output_tokens += turn.usage.output_tokens or 0
            self._total_cached_tokens += turn.usage.cached_tokens or 0
            self._total_request_bytes += req_bytes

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
        if self._closed:
            raise RuntimeError("GenerateContentComputerUseProvider is already closed.")
        mime = _require_native_png_mime(image_mime_type)
        if not jpeg_bytes:
            raise ValueError("Initial screenshot bytes must not be empty.")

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
        initial_content = types.Content(
            role="user",
            parts=[
                types.Part.from_text(text=goal),
                types.Part.from_bytes(data=jpeg_bytes, mime_type=mime),
            ],
        )
        self._history = [initial_content]
        req_bytes = len(jpeg_bytes)
        t0 = time.perf_counter()
        reply = self._client.models.generate_content(
            model=self._model,
            contents=list(self._history),
            config=self._config,
        )
        turn, raw_content = parse_gc_response(
            reply,
            provider=self.route_name,
            model=self._model,
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            request_bytes=req_bytes,
        )
        self._record_turn_telemetry(turn, req_bytes)
        if raw_content is not None:
            self._history = [initial_content, raw_content]
        return turn

    def advance(
        self,
        *,
        turn: ProviderTurn,
        ordered_results: list[ProviderResult],
        deadline_s: float,
    ) -> ProviderTurn:
        if self._closed:
            raise RuntimeError("GenerateContentComputerUseProvider is already closed.")
        if self._config is None:
            raise ValueError("GenerateContentComputerUseProvider.advance called before start().")
        if not ordered_results:
            raise ValueError("GenerateContentComputerUseProvider.advance requires at least one result.")

        next_counter = self._turn_counter + 1
        parts: list[types.Part] = []
        req_bytes = 0
        for idx, res in enumerate(ordered_results):
            mime = _require_native_png_mime(res.image_mime_type)
            payload = dict(res.observed)
            if res.approved_for_this_call:
                payload["safety_acknowledgement"] = True

            req_bytes += len(res.post_jpeg)
            if self._named_refs:
                ref_name = f"after_t{next_counter}_{idx}.png"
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
            request_bytes=req_bytes,
        )
        self._record_turn_telemetry(next_turn, req_bytes)
        if raw_content is not None:
            self._history = [*candidate_history, raw_content]
            self._turn_counter = next_counter
        return next_turn

    def close(self) -> None:
        self._closed = True
        if self._owns_client:
            try:
                self._client.close()
            except Exception as exc:
                logger.debug("generate_cu: client close error (%s)", exc)
