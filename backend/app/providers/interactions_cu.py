"""Stateful Gemini Interactions API Computer Use adapter (Phase 2A).

Implements Astra's exact `google-genai==3.12.0` Interactions protocol:
- Uses `client.interactions.create(..., store=True, automatic_continuation=False,
  previous_interaction_id=turn.id)` with explicit `attempts=1` HTTP retry options.
- Requires explicit `profile.allow_server_storage=True` before sending screens when
  `store=True` (enforcing user storage consent before uploading screen content).
- Validates `turn.status`, `turn.id`, unique `call.id`s, reads public text strictly
  from `model_output.content` text blocks, and maps `requires_continuation` as
  `incomplete` in v1 without executing partial streams.
"""

from __future__ import annotations

import base64
import json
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


def _ia_image(raw: bytes, mime_type: str = "image/png") -> dict[str, str]:
    return {
        "type": "image",
        "mime_type": mime_type,
        "data": base64.b64encode(raw).decode("ascii"),
    }


def _parse_ia_turn(raw: Any, *, model: str, duration_ms: float) -> ProviderTurn:
    raw_status = str(getattr(raw, "status", "") or "").lower()
    interaction_id = getattr(raw, "id", None)
    steps = getattr(raw, "steps", None) or []

    calls: list[ProviderCall] = []
    seen_ids: set[str] = set()
    text_chunks: list[str] = []

    for step in steps:
        stype = getattr(step, "type", None)
        if stype == "function_call":
            cid = getattr(step, "id", None)
            if not cid or cid in seen_ids:
                return ProviderTurn(
                    provider="interactions_cu",
                    model=model,
                    opaque_cursor=interaction_id,
                    status="failed",
                    diagnostic=ProviderDiagnostic(
                        stage="decode",
                        error_code="invalid_interaction_call_id",
                        safe_message="Interactions response contained a missing or duplicate function_call id.",
                    ),
                    duration_ms=duration_ms,
                )
            seen_ids.add(str(cid))
            raw_args = getattr(step, "arguments", None) or {}
            args = dict(raw_args) if isinstance(raw_args, dict) else {}
            safety = args.get("safety_decision") if isinstance(args.get("safety_decision"), dict) else None
            calls.append(
                ProviderCall(
                    ordinal=len(calls),
                    provider_id=str(cid),
                    name=str(getattr(step, "name", "") or ""),
                    args=args,
                    safety_decision=safety,
                )
            )
        elif stype == "model_output":
            for block in getattr(step, "content", None) or []:
                if getattr(block, "type", None) == "text" and getattr(block, "text", None):
                    text_chunks.append(str(block.text).strip())

    usage_obj = getattr(raw, "usage", None)
    usage = ProviderUsage(
        input_tokens=getattr(usage_obj, "total_input_tokens", None),
        cached_tokens=getattr(usage_obj, "total_cached_tokens", None),
        output_tokens=getattr(usage_obj, "total_output_tokens", None),
        thinking_tokens=getattr(usage_obj, "total_thought_tokens", None),
    )

    # Strict status validation (never execute on queued/in_progress/partial states!)
    status: ProviderStatus
    diag: ProviderDiagnostic | None = None
    if raw_status == "requires_action":
        if not calls or not interaction_id:
            status = "failed"
            diag = ProviderDiagnostic(
                stage="decode",
                error_code="protocol_mismatch",
                safe_message="Interactions returned requires_action without valid id or calls.",
            )
        else:
            status = "requires_action"
    elif raw_status == "completed":
        if calls:
            status = "failed"
            diag = ProviderDiagnostic(
                stage="decode",
                error_code="protocol_mismatch",
                safe_message="Interactions returned completed alongside outstanding function calls.",
            )
        else:
            status = "completed"
    elif raw_status == "requires_continuation":
        status = "incomplete"
        diag = ProviderDiagnostic(
            stage="decode",
            error_code="requires_continuation",
            safe_message="Model output requires continuation (surfaced as incomplete in v1).",
        )
    elif raw_status in ("incomplete", "budget_exceeded", "cancelled", "failed"):
        status = raw_status  # type: ignore[assignment]
        errs = getattr(raw, "errors", None)
        if errs:
            diag = ProviderDiagnostic(
                stage="predict",
                error_code=f"interaction_{raw_status}",
                safe_message=f"Interaction ended with status '{raw_status}'.",
            )
    else:
        status = "failed"
        diag = ProviderDiagnostic(
            stage="decode",
            error_code="unexpected_interaction_status",
            safe_message=f"Unexpected Interactions status '{raw_status or 'empty'}'; refusing to dispatch input.",
        )

    return ProviderTurn(
        provider="interactions_cu",
        model=model,
        opaque_cursor=str(interaction_id) if interaction_id else None,
        status=status,
        calls=calls if status == "requires_action" else [],
        public_text=" ".join(text_chunks).strip(),
        finish_reason=raw_status.upper() or None,
        usage=usage,
        diagnostic=diag,
        duration_ms=duration_ms,
    )


class InteractionsComputerUseProvider(ComputerUseProvider):
    """Stateful Gemini Interactions API adapter (`store=True`, `automatic_continuation=False`)."""

    route_name = "interactions_cu"
    api_version = "v1"

    def __init__(self, *, api_key: str, client: genai.Client | None = None) -> None:
        self._owns_client = client is None
        self._client = client or genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                api_version=self.api_version,
                timeout=45000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        self._common: dict[str, Any] = {}
        self._model = ""

    def _build_common(self, profile: ProviderProfile) -> dict[str, Any]:
        if not profile.allow_server_storage:
            raise ValueError(
                "Interactions stateful mode (`store=True`) requires explicit server-storage consent in Setup."
            )
        tools: list[dict[str, Any]] = [
            {
                "type": "computer_use",
                "environment": profile.environment,
                "enable_prompt_injection_detection": profile.enable_prompt_injection_detection,
            }
        ]
        for ct in profile.custom_tools:
            tools.append(ct)
        common: dict[str, Any] = {
            "model": profile.model,
            "store": True,
            "system_instruction": profile.system_instruction,
            "tools": tools,
            "automatic_continuation": False,
        }
        if profile.thinking_level:
            common["generation_config"] = {"thinking_level": profile.thinking_level}
        return common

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
        self._common = self._build_common(profile)
        t0 = time.perf_counter()
        raw = self._client.interactions.create(
            **self._common,
            timeout=max(5.0, min(30.0, deadline_s)),
            input=[{"type": "text", "text": goal}, _ia_image(jpeg_bytes, image_mime_type)],
        )
        return _parse_ia_turn(raw, model=self._model, duration_ms=round((time.perf_counter() - t0) * 1000.0, 2))

    def advance(
        self,
        *,
        turn: ProviderTurn,
        ordered_results: list[ProviderResult],
        deadline_s: float,
    ) -> ProviderTurn:
        if not turn.opaque_cursor:
            raise ValueError("Cannot advance Interactions chain without previous_interaction_id.")
        blocks: list[dict[str, Any]] = []
        for res in ordered_results:
            if not res.provider_id:
                raise ValueError("Interactions function_result requires non-empty call_id.")
            payload = dict(res.observed)
            if res.approved_for_this_call:
                payload["safety_acknowledgement"] = True
            blocks.append(
                {
                    "type": "function_result",
                    "name": res.name,
                    "call_id": res.provider_id,
                    "result": [
                        {"type": "text", "text": json.dumps(payload, allow_nan=False)},
                        _ia_image(res.post_jpeg, res.image_mime_type or "image/png"),
                    ],
                }
            )
        t0 = time.perf_counter()
        raw = self._client.interactions.create(
            **self._common,
            timeout=max(5.0, min(30.0, deadline_s)),
            previous_interaction_id=turn.opaque_cursor,
            input=blocks,
        )
        return _parse_ia_turn(raw, model=self._model, duration_ms=round((time.perf_counter() - t0) * 1000.0, 2))

    def close(self) -> None:
        if self._owns_client:
            try:
                self._client.close()
            except Exception:
                pass
