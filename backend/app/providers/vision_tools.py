"""Explicit capability-tested generic vision function-calling adapter (Phase 2B).

Contract guarantees:
- Disables SDK automatic function calling (`AutomaticFunctionCallingConfig(disable=True)`).
- Places ALL ordered text `FunctionResponse` parts first, then appends ONE labeled
  final screenshot as an ordinary user image part (never interleaves images between
  multiple function responses!).
"""

from __future__ import annotations

import io
import time
from typing import Any

from google import genai
from google.genai import types
from PIL import Image

from .base import (
    ComputerUseProvider,
    ProviderProfile,
    ProviderResult,
    ProviderTurn,
)
from .generate_cu import _MEDIA_RESOLUTION_MAP, _THINKING_MAP, parse_gc_response


def _to_fast_vision_jpeg(raw_bytes: bytes, mime_type: str, *, quality: int = 72, max_width: int = 1024) -> tuple[bytes, str]:
    """Transcode heavy PNG frames to compact JPEG for `VisionToolsProvider` (~8x smaller upload).

    Note: Native `GenerateContentComputerUseProvider` (`generate_cu.py`) strictly requires
    `image/png` and never calls this helper. Standard `generate_content` with function
    declarations accepts `image/jpeg` cleanly for dramatically lower multi-turn latency.
    """
    if not raw_bytes:
        return raw_bytes, mime_type
    try:
        img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
        if img.width > max_width:
            h = max(1, int(round(img.height * (max_width / float(img.width)))))
            img = img.resize((max_width, h), resample=Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, subsampling=2, optimize=False)
        return buf.getvalue(), "image/jpeg"
    except Exception:
        return raw_bytes, mime_type


def _prune_old_history_images(history: list[types.Content], *, keep_last_user_images: int = 1) -> list[types.Content]:
    """Strip inline image blobs from older user turns so multi-turn vision token cost stays flat."""
    user_img_indices = [
        idx
        for idx, content in enumerate(history)
        if content.role == "user" and any(getattr(p, "inline_data", None) is not None for p in (content.parts or []))
    ]
    if len(user_img_indices) <= keep_last_user_images:
        return history
    drop_set = set(user_img_indices[:-keep_last_user_images])
    pruned: list[types.Content] = []
    for idx, content in enumerate(history):
        if idx not in drop_set:
            pruned.append(content)
            continue
        kept_parts = [p for p in (content.parts or []) if getattr(p, "inline_data", None) is None]
        if not kept_parts:
            kept_parts = [types.Part.from_text(text="[Earlier screenshot omitted for speed]")]
        pruned.append(types.Content(role=content.role, parts=kept_parts))
    return pruned

VISION_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name="click",
            description="Left-click at normalized integer (x, y) in 0..999.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "x": types.Schema(type=types.Type.INTEGER),
                    "y": types.Schema(type=types.Type.INTEGER),
                    "intent": types.Schema(type=types.Type.STRING),
                },
                required=["x", "y"],
            ),
        ),
        types.FunctionDeclaration(
            name="double_click",
            description="Double-click at normalized integer (x, y) in 0..999.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "x": types.Schema(type=types.Type.INTEGER),
                    "y": types.Schema(type=types.Type.INTEGER),
                    "intent": types.Schema(type=types.Type.STRING),
                },
                required=["x", "y"],
            ),
        ),
        types.FunctionDeclaration(
            name="right_click",
            description="Right-click at normalized integer (x, y) in 0..999.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "x": types.Schema(type=types.Type.INTEGER),
                    "y": types.Schema(type=types.Type.INTEGER),
                    "intent": types.Schema(type=types.Type.STRING),
                },
                required=["x", "y"],
            ),
        ),
        types.FunctionDeclaration(
            name="type",
            description="Type text into the focused control (optionally press Enter).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "text": types.Schema(type=types.Type.STRING),
                    "press_enter": types.Schema(type=types.Type.BOOLEAN),
                    "intent": types.Schema(type=types.Type.STRING),
                },
                required=["text"],
            ),
        ),
        types.FunctionDeclaration(
            name="hotkey",
            description="Press a key chord such as ['ctrl', 'l'] or ['enter'].",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "keys": types.Schema(type=types.Type.ARRAY, items=types.Schema(type=types.Type.STRING)),
                    "intent": types.Schema(type=types.Type.STRING),
                },
                required=["keys"],
            ),
        ),
        types.FunctionDeclaration(
            name="scroll",
            description="Scroll up, down, left, or right at normalized (x, y).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "x": types.Schema(type=types.Type.INTEGER),
                    "y": types.Schema(type=types.Type.INTEGER),
                    "direction": types.Schema(type=types.Type.STRING, enum=["up", "down", "left", "right"]),
                    "magnitude_in_pixels": types.Schema(type=types.Type.INTEGER),
                    "intent": types.Schema(type=types.Type.STRING),
                },
                required=["x", "y", "direction"],
            ),
        ),
        types.FunctionDeclaration(
            name="drag_and_drop",
            description="Drag from (start_x, start_y) to (end_x, end_y) in 0..999.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "start_x": types.Schema(type=types.Type.INTEGER),
                    "start_y": types.Schema(type=types.Type.INTEGER),
                    "end_x": types.Schema(type=types.Type.INTEGER),
                    "end_y": types.Schema(type=types.Type.INTEGER),
                    "intent": types.Schema(type=types.Type.STRING),
                },
                required=["start_x", "start_y", "end_x", "end_y"],
            ),
        ),
        types.FunctionDeclaration(
            name="wait",
            description="Pause briefly (1..5 seconds) for UI transition.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "seconds": types.Schema(type=types.Type.NUMBER),
                    "intent": types.Schema(type=types.Type.STRING),
                },
            ),
        ),
    ]
)


class VisionToolsProvider(ComputerUseProvider):
    """Explicit generic vision function-calling fallback adapter."""

    route_name = "vision_tools"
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
        self._history: list[types.Content] = []
        self._config: types.GenerateContentConfig | None = None
        self._model = ""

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
            "tools": [VISION_TOOL],
            "thinking_config": thinking_cfg,
            "temperature": profile.temperature,
            "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
        }
        if media_res is not None:
            cfg_kwargs["media_resolution"] = media_res
        self._config = types.GenerateContentConfig(**cfg_kwargs)
        fast_bytes, fast_mime = _to_fast_vision_jpeg(jpeg_bytes, image_mime_type)
        self._history = [
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(text=goal),
                    types.Part.from_bytes(data=fast_bytes, mime_type=fast_mime),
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
            raise ValueError("VisionToolsProvider.advance called before start().")

        # All text FunctionResponses FIRST (in exact call order), then ONE labeled final frame!
        parts: list[types.Part] = []
        for res in ordered_results:
            fr_kwargs: dict[str, Any] = {
                "name": res.name,
                "response": dict(res.observed),
            }
            if res.provider_id is not None:
                fr_kwargs["id"] = res.provider_id
            parts.append(types.Part(function_response=types.FunctionResponse(**fr_kwargs)))

        if ordered_results:
            last = ordered_results[-1]
            fast_bytes, fast_mime = _to_fast_vision_jpeg(last.post_jpeg, last.image_mime_type or "image/png")
            parts.append(types.Part.from_text(text="Latest post-action screenshot:"))
            parts.append(
                types.Part.from_bytes(data=fast_bytes, mime_type=fast_mime)
            )

        trimmed_history = _prune_old_history_images(self._history, keep_last_user_images=1)
        candidate_history = [*trimmed_history, types.Content(role="user", parts=parts)]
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
        return next_turn

    def close(self) -> None:
        if self._owns_client:
            try:
                self._client.close()
            except Exception:
                pass
