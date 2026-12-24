"""High-thinking delegated worker backed by `gemini-3.5-flash-lite` (v1.14.0).

Handles long-form writing (detailed prompts, specs, code, emails, reports) and deep
multi-step reasoning without slowing down the fast Live voice model or fast Computer Use loop.

Invariants:
- Strictly uses `gemini-3.5-flash-lite` with `ThinkingLevel.HIGH` and generous `max_output_tokens`.
- Never passes deprecated sampling parameters (`temperature`, `top_p`, `top_k`) or `thinking_budget`.
- Preserves `PrivacyShield` masking whenever `include_screen=True`.
- Never auto-presses Enter when pasting unless `press_enter=True` is explicitly requested.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from google import genai
from google.genai import types

from .outcomes import scrub_sensitive_text

logger = logging.getLogger(__name__)

DEEP_THINK_MODEL = "gemini-3.5-flash-lite"
MAX_CLIPBOARD_CHARS = 32_000
DEFAULT_MAX_OUTPUT_TOKENS = 16384


def _build_system_instruction(memory_brief: str = "", *, paste_into_active_app: bool = False) -> str:
    if paste_into_active_app:
        base = (
            "You are a deep-thinking specialist assistant delegated by a fast voice interface. "
            "Think thoroughly before writing and produce complete, high-craft output ready to be pasted directly "
            "into the user's active application. Do not add conversational preamble or sign-off (like 'Sure, here is...'). "
            "Use clean, natural formatting appropriate for direct pasting — avoid raw Markdown clutter (like `###`, `---`, "
            "or `#### **Heading**`) unless the user explicitly asked for Markdown or code."
        )
    else:
        base = (
            "You are a deep-thinking specialist assistant delegated by a fast voice interface. "
            "Think thoroughly before writing and produce complete, well-structured, high-craft output ready for direct use. "
            "Do not add conversational preamble or filler (like 'Sure, here is...'). "
            "Format cleanly using standard Markdown: concise headings (`##` or `###` without wrapping headings in `**`), "
            "clean bullet lists, fenced code blocks with language tags, and tables where helpful. "
            "Do not insert unnecessary `---` horizontal dividers between every section."
        )
    brief = (memory_brief or "").strip()
    if brief:
        return f"{base}\n\n<user_memory_and_rules>\n{brief[:2000]}\n</user_memory_and_rules>"
    return base


def _call_gemini_high_thinking(
    *,
    prompt: str,
    api_key: str,
    system_instruction: str,
    image_png: bytes | None = None,
    model: str = DEEP_THINK_MODEL,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    timeout_ms: int = 110_000,
    client: genai.Client | None = None,
) -> tuple[str, dict[str, Any]]:
    """Run a single `ThinkingLevel.HIGH` Gemini call with optional screen context."""
    t0 = time.perf_counter()
    owns_client = client is None
    active = client or genai.Client(
        api_key=api_key.strip(),
        http_options=types.HttpOptions(
            api_version="v1",
            timeout=timeout_ms,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    try:
        parts: list[types.Part] = [types.Part.from_text(text=prompt)]
        if image_png is not None:
            parts.append(types.Part.from_bytes(data=image_png, mime_type="image/png"))
        cfg = types.GenerateContentConfig(
            system_instruction=system_instruction,
            thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.HIGH),
            max_output_tokens=max_output_tokens,
        )
        reply = active.models.generate_content(
            model=model,
            contents=[types.Content(role="user", parts=parts)],
            config=cfg,
        )
        text = getattr(reply, "text", None) or ""
        if not text and getattr(reply, "candidates", None):
            c_parts = getattr(reply.candidates[0].content, "parts", None) or []
            text = "\n".join(
                p.text.strip()
                for p in c_parts
                if getattr(p, "text", None) and not getattr(p, "thought", False)
            )
        usage = getattr(reply, "usage_metadata", None)
        return text.strip(), {
            "model": model,
            "thinking_level": "high",
            "inference_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "input_tokens": getattr(usage, "prompt_token_count", None),
            "cached_tokens": getattr(usage, "cached_content_token_count", None),
            "output_tokens": getattr(usage, "candidates_token_count", None),
            "thinking_tokens": getattr(usage, "thoughts_token_count", None),
        }
    finally:
        if owns_client:
            try:
                active.close()
            except Exception:
                pass


def run_deep_think(
    *,
    prompt: str,
    context: str = "",
    include_screen: bool = False,
    include_clipboard: bool = False,
    paste_into_active_app: bool = False,
    press_enter: bool = False,
    monitor_index: int = 1,
    api_key: str | None = None,
    controller: Any = None,
    screen_service: Any = None,
    memory_brief: str = "",
    client: genai.Client | None = None,
) -> dict[str, Any]:
    """Execute a high-thinking task with `gemini-3.5-flash-lite` and optional active-app paste."""
    if not (api_key or "").strip() and client is None:
        return {
            "ok": False,
            "output": "",
            "pasted": False,
            "pressed_enter": False,
            "summary": "Gemini API key is required for deep_think.",
        }

    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        return {
            "ok": False,
            "output": "",
            "pasted": False,
            "pressed_enter": False,
            "summary": "Prompt cannot be empty.",
        }

    sections: list[str] = [clean_prompt]
    extra_ctx = (context or "").strip()
    if extra_ctx:
        sections.append(f"Additional context:\n{scrub_sensitive_text(extra_ctx)[:16000]}")

    if include_clipboard and controller is not None:
        try:
            from .schemas import ClipboardActionArgs

            clip = controller.clipboard_action(ClipboardActionArgs(action="read"))
            clip_text = scrub_sensitive_text(str(clip.get("text", "")))[:MAX_CLIPBOARD_CHARS].strip()
            if clip_text:
                sections.append(f"Clipboard content:\n{clip_text}")
        except Exception as exc:
            logger.warning("deep_think: clipboard read failed: %s", exc)

    image_png: bytes | None = None
    if include_screen and screen_service is not None:
        try:
            frame = screen_service.capture_png_bytes(monitor_index=monitor_index)
            raw_png = frame[0] if isinstance(frame, (tuple, list)) and frame else frame
            if isinstance(raw_png, (bytes, bytearray)) and len(raw_png) > 0:
                image_png = bytes(raw_png)
        except Exception as exc:
            logger.warning("deep_think: screen capture failed (monitor=%s): %s", monitor_index, exc)

    full_prompt = "\n\n".join(sections)
    sys_inst = _build_system_instruction(memory_brief, paste_into_active_app=paste_into_active_app)

    output, telemetry = _call_gemini_high_thinking(
        prompt=full_prompt,
        api_key=api_key or "",
        system_instruction=sys_inst,
        image_png=image_png,
        client=client,
    )

    pasted = False
    pressed_enter = False
    paste_error: str | None = None
    if paste_into_active_app and output and controller is not None:
        try:
            from .schemas import ClipboardActionArgs, KeyboardHotkeyArgs

            controller.clipboard_action(ClipboardActionArgs(action="write", text=output))
            controller.keyboard_hotkey(KeyboardHotkeyArgs(keys=["ctrl", "v"]))
            pasted = True
            if press_enter:
                controller.keyboard_hotkey(KeyboardHotkeyArgs(keys=["enter"]))
                pressed_enter = True
        except Exception as exc:
            paste_error = str(exc)

    summary = f"Generated {len(output):,} chars with {DEEP_THINK_MODEL} (high thinking)"
    if pasted:
        summary += " and pasted into active app"
        if pressed_enter:
            summary += " + pressed Enter"
    elif paste_error:
        summary += f" (paste failed: {paste_error})"

    return {
        "ok": bool(output),
        "output": output,
        "output_chars": len(output),
        "pasted": pasted,
        "pressed_enter": pressed_enter,
        "paste_error": paste_error,
        "model": DEEP_THINK_MODEL,
        "thinking_level": "high",
        "summary": summary,
        "telemetry": telemetry,
    }
