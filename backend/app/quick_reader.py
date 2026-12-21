"""Zero-multi-step 1-shot reader for clipboard, local text files, and live screen OCR/summary (v0.7.0).

Security invariants:
- Strictly blocks sensitive files (`.env`, SSH keys, DPAPI vault, credentials, browser cookies).
- Bounds raw file reads to 64 KiB and clipboard reads to 32 KiB, scrubbing secrets before returning
  or sending to Gemini.
- Runs screen capture and UIA hint inspection in parallel for ~1.2s total 1-shot screen summaries.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import time
from typing import Any, Literal

from google import genai
from google.genai import types

from .outcomes import scrub_sensitive_text

READER_MODEL = "gemini-3.5-flash-lite"
MAX_FILE_BYTES = 64 * 1024
MAX_CLIPBOARD_CHARS = 32_000

_BLOCKED_NAME_TOKENS: tuple[str, ...] = (
    ".env",
    "id_rsa",
    "id_ed25519",
    "cred.dpapi",
    "credentials",
    "cookies",
    "login data",
    "local state",
    "wallet",
    ".pem",
    ".pfx",
    ".key",
)


def _is_sensitive_path(path: Path) -> bool:
    """Return True if a path matches known credential/secret stores that must never be read."""
    low = str(path).lower()
    name = path.name.lower()
    return any(tok in name or tok in low for tok in _BLOCKED_NAME_TOKENS)


def _ask_gemini_oneshot(
    *,
    prompt: str,
    api_key: str,
    image_png: bytes | None = None,
    model: str = READER_MODEL,
    timeout_ms: int = 15000,
    client: genai.Client | None = None,
) -> tuple[str, dict[str, Any]]:
    """Run a single low-thinking Gemini call with optional inline PNG image."""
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
            system_instruction="Be accurate, direct, and concise. Extract exact visible text or answer the question clearly with zero fluff.",
            thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW),
            temperature=0.1,
        )
        reply = active.models.generate_content(
            model=model,
            contents=[types.Content(role="user", parts=parts)],
            config=cfg,
        )
        text = getattr(reply, "text", None) or ""
        if not text and getattr(reply, "candidates", None):
            c_parts = getattr(reply.candidates[0].content, "parts", None) or []
            text = " ".join(p.text.strip() for p in c_parts if getattr(p, "text", None) and not getattr(p, "thought", False))
        usage = getattr(reply, "usage_metadata", None)
        return text.strip(), {
            "model": model,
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


def quick_read(
    *,
    source: Literal["active_window", "screen", "clipboard", "file"],
    question: str = "Summarize the key information and any actionable text or code visible.",
    path: str | None = None,
    monitor_index: int = 1,
    api_key: str | None = None,
    controller: Any = None,
    screen_service: Any = None,
    client: genai.Client | None = None,
) -> dict[str, Any]:
    """Execute a 1-shot read/OCR/summary without invoking the multi-turn Computer Use loop."""
    started = time.perf_counter()
    clean_q = (question or "Summarize clearly and concisely.").strip()[:600]

    if source == "clipboard":
        from .schemas import ClipboardActionArgs

        if controller is None:
            raise RuntimeError("Controller unavailable for clipboard read.")
        clip = controller.clipboard_action(ClipboardActionArgs(action="read"))
        raw_text = scrub_sensitive_text(str(clip.get("text", "")), max_len=MAX_CLIPBOARD_CHARS)
        if (api_key or client) and raw_text:
            ans, tele = _ask_gemini_oneshot(
                prompt=f"Question: {clean_q}\n\nClipboard content:\n{raw_text[:16000]}",
                api_key=api_key or "",
                client=client,
            )
            return {
                "source": "clipboard",
                "summary": ans,
                "char_count": len(raw_text),
                "total_ms": round((time.perf_counter() - started) * 1000.0, 2),
                "telemetry": tele,
            }
        return {
            "source": "clipboard",
            "text": raw_text[:8000],
            "char_count": len(raw_text),
            "total_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }

    if source == "file":
        if not path or not path.strip():
            raise ValueError("File path is required when source='file'.")
        target = Path(path.strip()).expanduser().resolve()
        if _is_sensitive_path(target):
            raise ValueError(f"Blocked sensitive file path: '{target.name}'.")
        if not target.is_file():
            raise ValueError(f"File not found: '{target}'.")
        raw_bytes = target.read_bytes()[:MAX_FILE_BYTES]
        if b"\x00" in raw_bytes[:1024]:
            raise ValueError("Binary file cannot be read as text.")
        raw_text = scrub_sensitive_text(raw_bytes.decode("utf-8", errors="replace"), max_len=MAX_FILE_BYTES)
        if (api_key or client) and clean_q:
            ans, tele = _ask_gemini_oneshot(
                prompt=f"File: {target.name}\nQuestion: {clean_q}\n\nContent:\n{raw_text[:20000]}",
                api_key=api_key or "",
                client=client,
            )
            return {
                "source": "file",
                "path": str(target),
                "summary": ans,
                "char_count": len(raw_text),
                "total_ms": round((time.perf_counter() - started) * 1000.0, 2),
                "telemetry": tele,
            }
        return {
            "source": "file",
            "path": str(target),
            "text": raw_text[:8000],
            "char_count": len(raw_text),
            "total_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }

    # active_window / screen: capture PNG + active UIA text concurrently in ~50-100 ms
    if screen_service is None or controller is None:
        raise RuntimeError("Screen capture service unavailable.")

    def _cap() -> tuple[bytes, int, int, float]:
        png, _rgb, w, h, cap_ms = screen_service.capture_png_bytes(
            monitor_index=monitor_index, max_width=1280, compress_level=1
        )
        return png, w, h, cap_ms

    def _uia() -> tuple[str, list[str]]:
        from .schemas import InspectUiArgs

        title = controller._get_window_title(controller._get_active_hwnd()) or "Desktop"
        labels: list[str] = []
        try:
            res = controller.inspect_ui(InspectUiArgs(scope="active_window", max_elements=30))
            for el in res.get("elements") or []:
                nm = str(el.get("name", "")).strip()
                if nm:
                    labels.append(nm[:80])
        except Exception:
            pass
        return title, labels

    with ThreadPoolExecutor(max_workers=2) as pool:
        cap_fut = pool.submit(_cap)
        uia_fut = pool.submit(_uia)
        png_bytes, img_w, img_h, cap_ms = cap_fut.result()
        active_title, uia_labels = uia_fut.result()

    if not api_key and client is None:
        return {
            "source": source,
            "active_window": active_title,
            "uia_controls": uia_labels[:25],
            "capture_ms": cap_ms,
            "image_size": [img_w, img_h],
            "total_ms": round((time.perf_counter() - started) * 1000.0, 2),
            "summary": f"Active window '{active_title}' with {len(uia_labels)} detected UI controls (no API key for vision summary).",
        }

    uia_snippet = ", ".join(uia_labels[:25]) if uia_labels else "none"
    ans, tele = _ask_gemini_oneshot(
        prompt=(
            f"Active window: {active_title}\n"
            f"Detected UIA labels: {uia_snippet}\n"
            f"Question: {clean_q}"
        ),
        api_key=api_key or "",
        image_png=png_bytes,
        client=client,
    )
    tele["capture_ms"] = cap_ms
    return {
        "source": source,
        "active_window": active_title,
        "summary": ans,
        "image_size": [img_w, img_h],
        "total_ms": round((time.perf_counter() - started) * 1000.0, 2),
        "telemetry": tele,
    }
