"""Teach-by-Demonstration Task Recorder & Parameterized Routine Compiler (v1.10.0).

Records a user demonstrating a multi-step Windows task once using non-blocking
read-only hooks from ``InputArbiter``, enriches interactions with OS window
identity, UIA controls, Browser Extension DOM context, and ``PrivacyShield``-masked
keyframes, then compiles the demonstration into a parameterized, deterministic-first
``Routine`` with visual Computer Use fallbacks.

Privacy & Security Guarantees:
- Never records keystrokes or screenshots inside ``PrivacyShield``-blocked apps/titles/domains.
- Never records keystrokes inside password fields (``is_password`` or password control labels).
- Runs ``detect_secret_reason`` on every flushed text burst and compiled artifact.
- Auto-parameterizes variable user inputs (e.g. search queries, filenames, messages) into
  ``{{slot}}`` placeholders and drops raw literal values from compiled steps once parameterized.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import queue
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit
import uuid

from google import genai
from google.genai import types as genai_types
from pydantic import BaseModel, ConfigDict, Field

from .app_catalog import introspect_window_identity
from .gemini_schema import to_gemini_response_schema
from .memory_store import (
    MemoryStore,
    Routine,
    RoutineParameter,
    RoutineStep,
    RoutineUpsertRequest,
    detect_secret_reason,
)
from .outcomes import scrub_sensitive_text

logger = logging.getLogger(__name__)

DEMO_COMPILER_MODEL = "gemini-3.5-flash-lite"

_WM_LBUTTONDOWN = 0x0201
_WM_RBUTTONDOWN = 0x0204
_WM_MBUTTONDOWN = 0x0207

_MODIFIER_VKS: dict[int, str] = {
    0x10: "shift",
    0xA0: "shift",
    0xA1: "shift",
    0x11: "ctrl",
    0xA2: "ctrl",
    0xA3: "ctrl",
    0x12: "alt",
    0xA4: "alt",
    0xA5: "alt",
    0x5B: "win",
    0x5C: "win",
}

_SPECIAL_VK_NAMES: dict[int, str] = {
    0x08: "backspace",
    0x09: "tab",
    0x0D: "enter",
    0x1B: "esc",
    0x20: "space",
    0x21: "pageup",
    0x22: "pagedown",
    0x23: "end",
    0x24: "home",
    0x25: "left",
    0x26: "up",
    0x27: "right",
    0x28: "down",
    0x2E: "delete",
    0x70: "f1",
    0x71: "f2",
    0x72: "f3",
    0x73: "f4",
    0x74: "f5",
    0x75: "f6",
    0x76: "f7",
    0x77: "f8",
    0x78: "f9",
    0x79: "f10",
    0x7A: "f11",
    0x7B: "f12",
}

_OEM_CHAR_MAP: dict[int, tuple[str, str]] = {
    0xBA: (";", ":"),
    0xBB: ("=", "+"),
    0xBC: (",", "<"),
    0xBD: ("-", "_"),
    0xBE: (".", ">"),
    0xBF: ("/", "?"),
    0xC0: ("`", "~"),
    0xDB: ("[", "{"),
    0xDC: ("\\", "|"),
    0xDD: ("]", "}"),
    0xDE: ("'", '"'),
}

_DIGIT_SHIFT_MAP: dict[str, str] = {
    "1": "!",
    "2": "@",
    "3": "#",
    "4": "$",
    "5": "%",
    "6": "^",
    "7": "&",
    "8": "*",
    "9": "(",
    "0": ")",
}

_BROWSER_PROCS: frozenset[str] = frozenset({"chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"})
_PASSWORD_CONTROL_RE = re.compile(r"\b(password|passcode|pin|secret|otp|cvv|security\s+code)\b", re.I)
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)

_MAX_RECORDED_EVENTS = 60
_MAX_KEYFRAMES = 6
_MAX_QUEUE_SIZE = 512
_DEFAULT_GEMINI_TIMEOUT_MS = 25_000


def _strip_ctrl(value: str) -> str:
    return _CTRL_CHARS_RE.sub("", value)


def _normalize_safe_http_url(raw_url: str) -> str:
    """Return a control-char-free http(s) URL without userinfo, or empty string if unsafe."""
    cleaned = _strip_ctrl((raw_url or "").strip())
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return ""
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    if parsed.username is not None or parsed.password is not None:
        return ""
    return cleaned[:1024]


def _extract_gemini_json_text(resp: Any) -> str:
    """Extract JSON payload text from a Gemini response, stripping optional markdown fences."""
    raw = (getattr(resp, "text", None) or "").strip()
    if not raw:
        candidates = getattr(resp, "candidates", None) or []
        for cand in candidates:
            content = getattr(cand, "content", None)
            parts = getattr(content, "parts", None) or []
            chunks = [str(getattr(p, "text", "") or "") for p in parts if getattr(p, "text", None)]
            joined = "".join(chunks).strip()
            if joined:
                raw = joined
                break
    if not raw:
        return ""
    if raw.startswith("```"):
        raw = _FENCE_RE.sub("", raw).strip()
    return raw


def vk_to_printable_char(vk_code: int, *, shift: bool = False) -> str | None:
    """Convert a Win32 virtual key code into a printable ASCII character (or None)."""
    if 0x41 <= vk_code <= 0x5A:
        ch = chr(vk_code)
        return ch if shift else ch.lower()
    if 0x30 <= vk_code <= 0x39:
        ch = chr(vk_code)
        return _DIGIT_SHIFT_MAP.get(ch, ch) if shift else ch
    if vk_code == 0x20:
        return " "
    if vk_code in _OEM_CHAR_MAP:
        unshifted, shifted = _OEM_CHAR_MAP[vk_code]
        return shifted if shift else unshifted
    return None


def vk_to_hotkey_token(vk_code: int) -> str | None:
    """Convert a Win32 virtual key code into a normalized hotkey token."""
    if vk_code in _SPECIAL_VK_NAMES:
        return _SPECIAL_VK_NAMES[vk_code]
    if 0x41 <= vk_code <= 0x5A:
        return chr(vk_code).lower()
    if 0x30 <= vk_code <= 0x39:
        return chr(vk_code)
    return None


def _is_password_context(target_name: str, control_type: str, window_title: str) -> bool:
    """Return True if the focused/clicked UIA control appears to be a password or secret input."""
    blob = f"{target_name} {control_type}"
    if _PASSWORD_CONTROL_RE.search(blob):
        return True
    if "password" in control_type.lower():
        return True
    return False


def _infer_param_name(target_name: str, text: str, existing: set[str]) -> str:
    """Infer a clean, semantic parameter identifier (e.g. ``search_query``, ``filename``)."""
    low_t = (target_name or "").lower()
    if any(k in low_t for k in ("search", "find", "filter", "query")):
        base = "search_query"
    elif any(k in low_t for k in ("file", "path", "save", "folder")):
        base = "filename"
    elif any(k in low_t for k in ("to", "recipient", "contact", "email")):
        base = "recipient"
    elif any(k in low_t for k in ("subject", "title", "heading")):
        base = "title"
    elif any(k in low_t for k in ("address", "url", "website")):
        base = "url"
    elif any(k in low_t for k in ("message", "chat", "reply", "comment", "note", "body")):
        base = "message"
    elif text.startswith(("http://", "https://")):
        base = "url"
    else:
        base = "input_text"
    name = base
    idx = 2
    while name in existing:
        name = f"{base}_{idx}"
        idx += 1
    existing.add(name)
    return name


@dataclass
class RecordedDemoEvent:
    """Single enriched user interaction captured during Teach Mode."""

    kind: str  # "window_switch" | "click" | "type_text" | "hotkey" | "browser_url" | "redacted"
    timestamp_s: float
    process_name: str = ""
    window_title: str = ""
    exe_path: str = ""
    aumid: str = ""
    target_name: str = ""
    control_type: str = ""
    automation_id: str = ""
    url: str = ""
    text: str = ""
    keys: list[str] = field(default_factory=list)
    press_enter: bool = False
    x: int = 0
    y: int = 0
    redacted: bool = False

    def to_summary_dict(self) -> dict[str, Any]:
        """Return a secret-free summary dict for status polling and compilation."""
        return {
            "kind": self.kind,
            "process_name": self.process_name,
            "window_title": scrub_sensitive_text(self.window_title, max_len=90),
            "target_name": scrub_sensitive_text(self.target_name, max_len=80),
            "control_type": self.control_type,
            "automation_id": self.automation_id,
            "url": scrub_sensitive_text(self.url, max_len=140),
            "text": "" if self.redacted else scrub_sensitive_text(self.text, max_len=120),
            "keys": self.keys[:5],
            "press_enter": self.press_enter,
            "redacted": self.redacted,
        }


class CompiledDemoParameter(BaseModel):
    """Gemini structured-output schema for a compiled workflow parameter."""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    required: bool = True


class CompiledDemoStep(BaseModel):
    """Gemini structured-output schema for one compiled step in a taught routine."""

    model_config = ConfigDict(extra="forbid")

    kind: str
    label: str
    args_json: str = "{}"
    fallback_goal: str = ""
    delay_ms: int = 200
    optional: bool = False


class CompiledDemoPlan(BaseModel):
    """Gemini structured-output schema for a compiled Teach-by-Demonstration routine."""

    model_config = ConfigDict(extra="forbid")

    name: str
    trigger_phrases: list[str] = Field(default_factory=list)
    icon: str = "zap"
    parameters: list[CompiledDemoParameter] = Field(default_factory=list)
    steps: list[CompiledDemoStep] = Field(default_factory=list)


def compile_events_deterministically(
    *,
    task_name: str,
    events: list[RecordedDemoEvent],
    trigger_phrases: list[str] | None = None,
    auto_parameterize: bool = True,
) -> RoutineUpsertRequest:
    """Deterministically compile recorded user events into a parameterized ``RoutineUpsertRequest``.

    Works 100% offline with zero LLM latency, enforces Zero-Secret hygiene, and
    auto-parameterizes non-sensitive typed text into ``{{slot}}`` placeholders (dropping
    the raw typed text once parameterized).
    """
    steps: list[RoutineStep] = []
    parameters: list[RoutineParameter] = []
    used_param_names: set[str] = set()
    seen_app_proc: str = ""
    seen_url: str = ""
    last_clicked_target: str = ""
    last_clicked_auto_id: str = ""

    for ev in events:
        if ev.redacted or ev.kind == "redacted":
            continue

        # Track app switches into deterministic launch_app / focus_window steps
        proc_low = ev.process_name.strip().lower()
        if proc_low and proc_low != seen_app_proc and proc_low not in ("explorer.exe", "shellexperiencehost.exe"):
            seen_app_proc = proc_low
            target_app = ev.aumid or ev.exe_path or ev.process_name
            if target_app and len(steps) < 18:
                friendly = (ev.window_title.split(" - ")[-1].strip() if ev.window_title else "") or proc_low.removesuffix(".exe")
                steps.append(
                    RoutineStep(
                        kind="launch_app" if (ev.exe_path or ev.aumid) else "focus_window",
                        args=(
                            {"target": target_app, "wait_for_window": True}
                            if (ev.exe_path or ev.aumid)
                            else {"title_or_process": proc_low}
                        ),
                        label=f"Open {friendly[:48]}",
                        delay_ms=250,
                        fallback_goal=f"Open or focus {friendly[:60]} ({proc_low})",
                    )
                )

        safe_url = _normalize_safe_http_url(ev.url)
        if safe_url and safe_url != seen_url:
            seen_url = safe_url
            if not detect_secret_reason(safe_url) and len(steps) < 18:
                steps.append(
                    RoutineStep(
                        kind="open_url",
                        args={"url": safe_url, "same_tab": True},
                        label=f"Open {safe_url[:56]}",
                        delay_ms=300,
                        fallback_goal=f"Navigate to {safe_url[:140]}",
                    )
                )

        if ev.kind == "click":
            tgt = _strip_ctrl(ev.target_name).strip()
            last_clicked_target = tgt
            last_clicked_auto_id = _strip_ctrl(ev.automation_id).strip()
            if tgt and len(steps) < 18:
                if proc_low in _BROWSER_PROCS:
                    steps.append(
                        RoutineStep(
                            kind="browser_act",
                            args={"action": "click", "target": tgt[:120]},
                            label=f"Click '{tgt[:48]}'",
                            delay_ms=200,
                            fallback_goal=f"Click '{tgt[:80]}' in {ev.window_title[:60] or proc_low}",
                        )
                    )
                else:
                    args: dict[str, Any] = {"name": tgt[:120], "scope": "active_window"}
                    if last_clicked_auto_id:
                        args["automation_id"] = last_clicked_auto_id[:96]
                    steps.append(
                        RoutineStep(
                            kind="click_ui_element",
                            args=args,
                            label=f"Click '{tgt[:48]}'",
                            delay_ms=200,
                            fallback_goal=f"Click '{tgt[:80]}' in {ev.window_title[:60] or proc_low}",
                        )
                    )

        elif ev.kind == "type_text" and ev.text.strip():
            raw_txt = _strip_ctrl(ev.text).strip()
            if not raw_txt or detect_secret_reason(raw_txt):
                continue
            target_field = _strip_ctrl(ev.target_name).strip() or last_clicked_target
            auto_id = _strip_ctrl(ev.automation_id).strip() or last_clicked_auto_id
            if auto_parameterize:
                pname = _infer_param_name(target_field, raw_txt, used_param_names)
                parameters.append(
                    RoutineParameter(
                        name=pname,
                        description=f"Text to enter into {target_field or 'focused field'}"[:160],
                        default_value="",
                        required=True,
                    )
                )
                step_text = f"{{{{{pname}}}}}"
                step_label = f"Enter {{{{{pname}}}}}" + (f" into '{target_field[:36]}'" if target_field else "")
            else:
                step_text = raw_txt[:400]
                step_label = f"Type into '{target_field[:40]}'" if target_field else "Type text"

            if len(steps) < 18:
                if target_field and proc_low in _BROWSER_PROCS:
                    steps.append(
                        RoutineStep(
                            kind="browser_act",
                            args={
                                "action": "search" if ev.press_enter else "type",
                                "target": target_field[:120],
                                "text": step_text,
                                "press_enter": bool(ev.press_enter),
                            },
                            label=step_label[:120],
                            delay_ms=250,
                            fallback_goal=f"Type {step_text} into '{target_field[:80]}'" + (" and press Enter" if ev.press_enter else ""),
                        )
                    )
                elif target_field:
                    u_args: dict[str, Any] = {
                        "name": target_field[:120],
                        "value": step_text,
                        "press_enter": bool(ev.press_enter),
                    }
                    if auto_id:
                        u_args["automation_id"] = auto_id[:96]
                    steps.append(
                        RoutineStep(
                            kind="uia_set_value",
                            args=u_args,
                            label=step_label[:120],
                            delay_ms=220,
                            fallback_goal=f"Enter {step_text} into '{target_field[:80]}'" + (" and press Enter" if ev.press_enter else ""),
                        )
                    )
                else:
                    steps.append(
                        RoutineStep(
                            kind="keyboard_type",
                            args={"text": step_text, "press_enter": bool(ev.press_enter)},
                            label=step_label[:120],
                            delay_ms=200,
                            fallback_goal=f"Type {step_text}" + (" and press Enter" if ev.press_enter else ""),
                        )
                    )

        elif ev.kind == "hotkey" and ev.keys:
            clean_keys: list[str] = []
            for raw_k in ev.keys:
                tok = _strip_ctrl(str(raw_k or "")).strip().lower()
                if tok == "+":
                    tok = "plus"
                if tok:
                    clean_keys.append(tok)
                if len(clean_keys) >= 5:
                    break
            if clean_keys and len(steps) < 18:
                chord_label = "+".join(clean_keys)
                steps.append(
                    RoutineStep(
                        kind="keyboard_hotkey",
                        args={"keys": clean_keys},
                        label=f"Press {chord_label}",
                        delay_ms=150,
                        fallback_goal=f"Press keyboard shortcut {chord_label}",
                    )
                )

    if not steps:
        steps.append(
            RoutineStep(
                kind="computer_use_step",
                args={"goal": task_name[:300]},
                label=f"Perform '{task_name[:60]}'",
                fallback_goal=task_name[:300],
            )
        )

    clean_name = (task_name or "Taught Task").strip()[:80] or "Taught Task"
    triggers = [t.strip() for t in (trigger_phrases or []) if t and t.strip()]
    if clean_name.lower() not in {t.lower() for t in triggers}:
        triggers.insert(0, clean_name)

    return RoutineUpsertRequest(
        name=clean_name,
        trigger_phrases=triggers[:12],
        steps=steps[:20],
        parameters=parameters[:12],
        source="user_demo",
        icon="zap",
    )


def refine_demo_with_gemini(
    *,
    base_request: RoutineUpsertRequest,
    events: list[RecordedDemoEvent],
    narration: str,
    api_key: str,
    keyframes_png: list[bytes] | None = None,
    client: Any | None = None,
    timeout_ms: int = _DEFAULT_GEMINI_TIMEOUT_MS,
) -> RoutineUpsertRequest:
    """Optionally refine a deterministically compiled demo routine with ``gemini-3.5-flash-lite``.

    Cleans misclicks, names semantic ``{{parameters}}``, improves trigger phrases and
    ``fallback_goal`` wording, and falls back seamlessly to ``base_request`` on any error.
    """
    cleaned_key = (api_key or "").strip()
    if (client is None and not cleaned_key) or not events:
        return base_request

    valid_kinds = {
        "launch_app",
        "focus_window",
        "open_url",
        "web_search",
        "browser_switch_tab",
        "browser_act",
        "click_ui_element",
        "uia_set_value",
        "keyboard_hotkey",
        "keyboard_type",
        "wait",
        "computer_use_step",
    }
    valid_icons = {"paint", "browser", "scan", "layout", "settings", "zap"}

    trace_json = json.dumps([e.to_summary_dict() for e in events[:24]], ensure_ascii=False)
    base_json = json.dumps(base_request.model_dump(), ensure_ascii=False)
    prompt = (
        "You are compiling a user's Teach-by-Demonstration desktop recording into a clean, reusable Windows workflow.\n"
        f"Task Name: {base_request.name}\n"
        + (f"User Narration: {scrub_sensitive_text(narration, max_len=400)}\n" if narration else "")
        + f"Observed Events (secret-scrubbed): {trace_json[:2600]}\n"
        + f"Draft Deterministic Routine: {base_json[:2600]}\n"
        + "Rules:\n"
        "1. Keep steps deterministic-first using ONLY these kinds: "
        + ", ".join(sorted(valid_kinds))
        + ".\n"
        "2. Replace variable user text (search terms, filenames, messages, recipients) with {{param_name}} placeholders and list each parameter in `parameters`. NEVER keep raw personal text in steps once parameterized.\n"
        "3. Remove obvious accidental double-clicks or noise, and write a crisp `fallback_goal` on each step.\n"
        "4. Put step arguments as a compact JSON object string in `args_json`."
    )
    parts: list[Any] = [genai_types.Part.from_text(text=prompt)]
    for kf in (keyframes_png or [])[:3]:
        if kf:
            parts.append(genai_types.Part.from_bytes(data=kf, mime_type="image/png"))

    owned_client = client is None
    active_client = client
    try:
        if active_client is None:
            http_opts: dict[str, Any] = {
                "api_version": "v1",
                "timeout": max(1_000, int(timeout_ms)),
            }
            retry_cls = getattr(genai_types, "HttpRetryOptions", None)
            if retry_cls is not None:
                http_opts["retry_options"] = retry_cls(attempts=1)
            active_client = genai.Client(api_key=cleaned_key, http_options=http_opts)
        resp = active_client.models.generate_content(
            model=DEMO_COMPILER_MODEL,
            contents=[genai_types.Content(role="user", parts=parts)],
            config=genai_types.GenerateContentConfig(
                temperature=0.1,
                response_mime_type="application/json",
                response_schema=to_gemini_response_schema(CompiledDemoPlan),
            ),
        )
        raw = _extract_gemini_json_text(resp)
        if not raw:
            return base_request
        plan = CompiledDemoPlan.model_validate_json(raw)
        compiled_steps: list[RoutineStep] = []
        for cs in plan.steps[:20]:
            if cs.kind not in valid_kinds:
                continue
            try:
                args_obj = json.loads(cs.args_json) if cs.args_json.strip() else {}
                if not isinstance(args_obj, dict):
                    args_obj = {}
            except Exception:
                args_obj = {}
            if detect_secret_reason(json.dumps(args_obj, ensure_ascii=False)):
                continue
            if cs.kind == "open_url" and "url" in args_obj:
                safe_u = _normalize_safe_http_url(str(args_obj.get("url") or ""))
                if not safe_u:
                    continue
                args_obj["url"] = safe_u
            if cs.kind == "keyboard_hotkey" and isinstance(args_obj.get("keys"), list):
                args_obj["keys"] = [
                    "plus" if str(k).strip() == "+" else _strip_ctrl(str(k)).strip().lower()
                    for k in args_obj["keys"]
                    if str(k).strip()
                ][:5]
            try:
                compiled_steps.append(
                    RoutineStep(
                        kind=cs.kind,  # type: ignore[arg-type]
                        args=args_obj,
                        label=(_strip_ctrl(cs.label) or cs.kind)[:120],
                        delay_ms=max(0, min(10000, int(cs.delay_ms))),
                        optional=bool(cs.optional),
                        fallback_goal=(_strip_ctrl(cs.fallback_goal)[:400] if cs.fallback_goal else None),
                    )
                )
            except Exception:
                continue
        if not compiled_steps:
            return base_request
        compiled_params: list[RoutineParameter] = []
        seen_p: set[str] = set()
        for cp in plan.parameters[:12]:
            clean_p = re.sub(r"[^a-zA-Z0-9_]+", "_", cp.name.strip()).strip("_").lower()[:48]
            if clean_p and clean_p not in seen_p:
                seen_p.add(clean_p)
                compiled_params.append(
                    RoutineParameter(
                        name=clean_p,
                        description=scrub_sensitive_text(cp.description, max_len=160),
                        default_value="",
                        required=bool(cp.required),
                    )
                )
        icon = plan.icon if plan.icon in valid_icons else base_request.icon
        triggers = [scrub_sensitive_text(t, max_len=80) for t in plan.trigger_phrases if str(t).strip()][:12]
        name = scrub_sensitive_text(plan.name, max_len=80) or base_request.name
        if name.lower() not in {t.lower() for t in triggers}:
            triggers.insert(0, name)
        return RoutineUpsertRequest(
            name=name,
            trigger_phrases=triggers[:12],
            steps=compiled_steps,
            parameters=compiled_params or base_request.parameters,
            source="user_demo",
            icon=icon,  # type: ignore[arg-type]
        )
    except Exception as exc:
        logger.warning(
            "demo_recorder: Gemini refinement fell back to deterministic plan: %s",
            scrub_sensitive_text(str(exc), max_len=160),
        )
        return base_request
    finally:
        if owned_client and active_client is not None:
            close_fn = getattr(active_client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass


class DemoRecorder:
    """Thread-safe Teach Mode session manager capturing live user demonstrations."""

    def __init__(
        self,
        *,
        controller: Any,
        memory: MemoryStore,
        arbiter: Any | None = None,
        privacy_shield: Any | None = None,
        browser_ext: Any | None = None,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._controller = controller
        self._memory = memory
        self._arbiter = arbiter
        self._privacy = privacy_shield
        self._browser_ext = browser_ext
        self._on_update = on_update

        self._lock = threading.Lock()
        self._recording = False
        self._cancel_requested = False
        self._session_id = ""
        self._task_name = ""
        self._trigger_phrases: list[str] = []
        self._narrations: list[str] = []
        self._started_mono = 0.0
        self._events: list[RecordedDemoEvent] = []
        self._keyframes: list[bytes] = []
        self._last_keyframe_mono = 0.0

        # Active keystroke burst buffer & modifier tracking
        self._held_modifiers: set[str] = set()
        self._typing_chars: list[str] = []
        self._typing_ctx: dict[str, str] = {}
        self._typing_hwnd: int = 0
        self._typing_last_ts = 0.0

        # Privacy-safe testing-mode telemetry counters (zero raw text/URLs/secrets)
        self._sessions_started = 0
        self._sessions_saved = 0
        self._sessions_cancelled = 0
        self._events_captured = 0
        self._events_redacted = 0
        self._events_dropped_cap = 0
        self._queue_drops = 0
        self._worker_errors = 0
        self._keyframes_captured = 0
        self._typing_flushes = 0
        self._hwnd_switch_flushes = 0
        self._tab_flushes = 0
        self._gemini_refinements = 0
        self._gemini_refinement_fallbacks = 0
        self._last_compile_ms = 0.0
        self._last_error = ""

        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=_MAX_QUEUE_SIZE)
        self._worker: threading.Thread | None = None

    @property
    def is_recording(self) -> bool:
        """Return True while Teach Mode is actively recording user interactions."""
        with self._lock:
            return self._recording

    def start(
        self,
        task_name: str,
        *,
        narration: str = "",
        trigger_phrases: list[str] | None = None,
    ) -> dict[str, Any]:
        """Begin a new Teach Mode recording session and attach to ``InputArbiter``."""
        clean_name = scrub_sensitive_text(task_name or "Taught Task", max_len=80) or "Taught Task"
        with self._lock:
            if self._recording:
                return {
                    "ok": False,
                    "recording": True,
                    "error": f"Already recording '{self._task_name}'. Stop or cancel the current recording first.",
                    "session_id": self._session_id,
                    "task_name": self._task_name,
                }
            self._recording = True
            self._cancel_requested = False
            self._sessions_started += 1
            self._session_id = f"demo_{uuid.uuid4().hex[:10]}"
            self._task_name = clean_name
            self._trigger_phrases = [t.strip()[:80] for t in (trigger_phrases or []) if t and t.strip()][:10]
            self._narrations = [scrub_sensitive_text(narration, max_len=300)] if narration and narration.strip() else []
            self._started_mono = time.monotonic()
            self._events = []
            self._keyframes = []
            self._last_keyframe_mono = 0.0
            self._held_modifiers.clear()
            self._typing_chars.clear()
            self._typing_ctx.clear()
            self._typing_hwnd = 0
            self._typing_last_ts = 0.0
            self._queue = queue.Queue(maxsize=_MAX_QUEUE_SIZE)
            self._worker = threading.Thread(target=self._worker_loop, name="demo-recorder-worker", daemon=True)
            self._worker.start()

        if self._arbiter is not None and hasattr(self._arbiter, "set_input_observer"):
            self._arbiter.set_input_observer(self.on_raw_input)

        snap = self.status()
        self._emit_update("started", snap)
        return {"ok": True, **snap}

    def add_narration(self, note: str) -> dict[str, Any]:
        """Append spoken user context to the active demonstration session."""
        clean = scrub_sensitive_text(note, max_len=300)
        if not clean or detect_secret_reason(clean):
            return {"ok": False, "error": "Narration empty or contained sensitive content."}
        with self._lock:
            if not self._recording:
                return {"ok": False, "error": "Teach Mode is not currently recording."}
            self._narrations.append(clean)
            count = len(self._narrations)
        return {"ok": True, "narration_count": count}

    def on_raw_input(self, event: dict[str, Any]) -> None:
        """Non-blocking hook callback invoked by ``InputArbiter`` on physical clicks/keys."""
        if not self._recording:
            return
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            with self._lock:
                self._queue_drops += 1

    def record_synthetic_event(self, event: RecordedDemoEvent) -> None:
        """Append a pre-enriched event (useful for browser-extension DOM events and tests)."""
        with self._lock:
            if not self._recording:
                return
            if event.redacted or event.kind == "redacted":
                self._append_redacted_locked(event.process_name)
            elif len(self._events) < _MAX_RECORDED_EVENTS:
                self._events.append(event)
                self._events_captured += 1
            else:
                self._events_dropped_cap += 1
        self._emit_update("step", self.status())

    def status(self) -> dict[str, Any]:
        """Return a thread-safe live snapshot of Teach Mode status."""
        with self._lock:
            elapsed = round(max(0.0, time.monotonic() - self._started_mono), 1) if self._recording else 0.0
            return {
                "recording": self._recording,
                "session_id": self._session_id,
                "task_name": self._task_name,
                "step_count": len(self._events),
                "elapsed_s": elapsed,
                "recent_steps": [e.to_summary_dict() for e in self._events[-6:]],
            }

    def debug_snapshot(self) -> dict[str, Any]:
        """Return privacy-safe testing-mode telemetry (zero raw text, URLs, or secrets)."""
        with self._lock:
            return {
                "recording": self._recording,
                "session_id": self._session_id,
                "active_events": len(self._events),
                "active_keyframes": len(self._keyframes),
                "typing_buffer_len": len(self._typing_chars),
                "queue_depth": self._queue.qsize(),
                "sessions_started": self._sessions_started,
                "sessions_saved": self._sessions_saved,
                "sessions_cancelled": self._sessions_cancelled,
                "events_captured": self._events_captured,
                "events_redacted": self._events_redacted,
                "events_dropped_cap": self._events_dropped_cap,
                "queue_drops": self._queue_drops,
                "worker_errors": self._worker_errors,
                "keyframes_captured": self._keyframes_captured,
                "typing_flushes": self._typing_flushes,
                "hwnd_switch_flushes": self._hwnd_switch_flushes,
                "tab_flushes": self._tab_flushes,
                "gemini_refinements": self._gemini_refinements,
                "gemini_refinement_fallbacks": self._gemini_refinement_fallbacks,
                "last_compile_ms": round(self._last_compile_ms, 2),
                "last_error": self._last_error,
            }

    def format_debug_report(self) -> str:
        """Render a compact one-line human-readable telemetry summary for diagnostics."""
        snap = self.debug_snapshot()
        return (
            f"DemoRecorder[rec={snap['recording']} sess={snap['sessions_started']}/{snap['sessions_saved']}saved/"
            f"{snap['sessions_cancelled']}cancel ev={snap['events_captured']} redact={snap['events_redacted']} "
            f"qdrop={snap['queue_drops']} capdrop={snap['events_dropped_cap']} kf={snap['keyframes_captured']} "
            f"flush={snap['typing_flushes']}(tab={snap['tab_flushes']},hwnd={snap['hwnd_switch_flushes']}) "
            f"gemini={snap['gemini_refinements']}(fb={snap['gemini_refinement_fallbacks']}) "
            f"compile_ms={snap['last_compile_ms']}]"
        )

    def _enqueue_sentinel(self, *, drain_first: bool) -> None:
        if drain_first:
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            try:
                self._queue.get_nowait()
                with self._lock:
                    self._queue_drops += 1
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass

    def cancel(self) -> dict[str, Any]:
        """Abort the active Teach Mode recording without saving anything."""
        if self._arbiter is not None and hasattr(self._arbiter, "set_input_observer"):
            self._arbiter.set_input_observer(None)
        worker = None
        with self._lock:
            was = self._recording
            self._recording = False
            self._cancel_requested = True
            if was:
                self._sessions_cancelled += 1
            self._events.clear()
            self._keyframes.clear()
            self._typing_chars.clear()
            self._typing_ctx.clear()
            self._typing_hwnd = 0
            self._held_modifiers.clear()
            worker = self._worker
            self._worker = None
        self._enqueue_sentinel(drain_first=True)
        if worker is not None and worker.is_alive():
            worker.join(timeout=1.5)
        snap = self.status()
        self._emit_update("cancelled", snap)
        return {"ok": True, "cancelled": was, **snap}

    def stop(
        self,
        *,
        api_key: str | None = None,
        task_name: str | None = None,
        narration: str = "",
        save: bool = True,
        auto_parameterize: bool = True,
        compiler_fn: Callable[..., RoutineUpsertRequest] | None = None,
    ) -> dict[str, Any]:
        """Stop recording, compile the captured demonstration into a parameterized Routine, and persist it."""
        if self._arbiter is not None and hasattr(self._arbiter, "set_input_observer"):
            self._arbiter.set_input_observer(None)
        worker = None
        with self._lock:
            if not self._recording:
                return {"ok": False, "recording": False, "error": "Teach Mode is not currently recording."}
            self._recording = False
            worker = self._worker
            self._worker = None
        self._enqueue_sentinel(drain_first=False)
        if worker is not None and worker.is_alive():
            worker.join(timeout=2.5)

        t_compile0 = time.perf_counter()
        with self._lock:
            self._flush_typing_locked(press_enter=False)
            final_name = scrub_sensitive_text(task_name or self._task_name or "Taught Task", max_len=80) or "Taught Task"
            if narration and narration.strip() and not detect_secret_reason(narration):
                self._narrations.append(scrub_sensitive_text(narration, max_len=300))
            events_copy = list(self._events)
            keyframes_copy = list(self._keyframes)
            triggers_copy = list(self._trigger_phrases)
            narration_text = " ".join(self._narrations).strip()

        base_req = compile_events_deterministically(
            task_name=final_name,
            events=events_copy,
            trigger_phrases=triggers_copy,
            auto_parameterize=auto_parameterize,
        )
        compiled_req = base_req
        if compiler_fn is not None:
            try:
                compiled_req = compiler_fn(
                    base_request=base_req,
                    events=events_copy,
                    narration=narration_text,
                    api_key=api_key or "",
                    keyframes_png=keyframes_copy,
                )
            except Exception as exc:
                err_msg = scrub_sensitive_text(str(exc), max_len=160)
                logger.warning("demo_recorder: custom compiler_fn failed, using deterministic plan: %s", err_msg)
                with self._lock:
                    self._gemini_refinement_fallbacks += 1
                    self._last_error = err_msg
                compiled_req = base_req
        elif api_key and api_key.strip():
            refined = refine_demo_with_gemini(
                base_request=base_req,
                events=events_copy,
                narration=narration_text,
                api_key=api_key,
                keyframes_png=keyframes_copy,
            )
            with self._lock:
                if refined is base_req:
                    self._gemini_refinement_fallbacks += 1
                else:
                    self._gemini_refinements += 1
            compiled_req = refined

        compile_ms = (time.perf_counter() - t_compile0) * 1000.0
        saved_routine: Routine | None = None
        save_err: str | None = None
        if save:
            saved_routine, save_err = self._memory.upsert_routine(compiled_req)
        with self._lock:
            self._last_compile_ms = compile_ms
            if saved_routine is not None:
                self._sessions_saved += 1
            elif save_err:
                self._last_error = scrub_sensitive_text(save_err, max_len=160)

        out: dict[str, Any] = {
            "ok": saved_routine is not None if save else True,
            "recording": False,
            "captured_events": len(events_copy),
            "routine": saved_routine.model_dump() if saved_routine else compiled_req.model_dump(),
            "parameters": [p.model_dump() for p in (saved_routine.parameters if saved_routine else compiled_req.parameters)],
            "error": save_err,
            "summary": (
                f"Learned task '{saved_routine.name}' ({len(saved_routine.steps)} step(s)"
                + (f", params: {', '.join(p.name for p in saved_routine.parameters)}" if saved_routine.parameters else "")
                + ")."
                if saved_routine
                else (save_err or f"Compiled '{compiled_req.name}' ({len(compiled_req.steps)} step(s)).")
            ),
        }
        self._emit_update("stopped", out)
        return out

    # ------------------------------------------------------------------
    # Internal Worker Thread & Event Enrichment
    # ------------------------------------------------------------------

    def _emit_update(self, phase: str, payload: dict[str, Any]) -> None:
        if self._on_update is not None:
            try:
                self._on_update({"phase": phase, **payload})
            except Exception:
                pass

    def _worker_loop(self) -> None:
        while True:
            if self._cancel_requested:
                break
            try:
                raw = self._queue.get(timeout=0.35)
            except queue.Empty:
                with self._lock:
                    if self._typing_chars and (time.monotonic() - self._typing_last_ts) >= 1.2:
                        self._flush_typing_locked(press_enter=False)
                    if not self._recording:
                        break
                continue
            if raw is None or self._cancel_requested:
                break
            try:
                self._handle_raw_event(raw)
            except Exception as exc:
                err_msg = scrub_sensitive_text(str(exc), max_len=160)
                logger.warning("demo_recorder: failed to process raw event: %s", err_msg)
                with self._lock:
                    self._worker_errors += 1
                    self._last_error = err_msg
                continue

    def _get_active_hwnd_safe(self) -> int:
        try:
            return int(self._controller._get_active_hwnd() or 0)
        except Exception:
            return 0

    def _append_redacted_locked(self, process_name: str = "") -> None:
        self._events_redacted += 1
        if self._events and self._events[-1].kind == "redacted" and self._events[-1].process_name == process_name:
            return
        if len(self._events) < _MAX_RECORDED_EVENTS:
            self._events.append(
                RecordedDemoEvent(
                    kind="redacted",
                    timestamp_s=time.monotonic() - self._started_mono,
                    process_name=process_name,
                    redacted=True,
                )
            )
        else:
            self._events_dropped_cap += 1

    def _snapshot_window_context(self, x: int | None = None, y: int | None = None) -> dict[str, str]:
        """Inspect active window, UIA target, browser URL, and PrivacyShield block status."""
        ctx: dict[str, str] = {
            "hwnd": "0",
            "process_name": "",
            "window_title": "",
            "exe_path": "",
            "aumid": "",
            "target_name": "",
            "control_type": "",
            "automation_id": "",
            "url": "",
            "blocked": "",
        }
        try:
            hwnd = self._get_active_hwnd_safe()
            ctx["hwnd"] = str(hwnd)
            title = str(self._controller._get_window_title(hwnd) or "") if hwnd else ""
            proc = ""
            pid = 0
            if hwnd and hasattr(self._controller, "_get_window_pid"):
                pid = int(self._controller._get_window_pid(hwnd) or 0)
            if hwnd:
                try:
                    win_id = introspect_window_identity(hwnd, pid=pid, title=title, process_name=proc)
                    proc = win_id.process_name
                    ctx["exe_path"] = win_id.exe_path
                    ctx["aumid"] = win_id.aumid
                except Exception as exc:
                    logger.debug("demo_recorder: window identity introspection failed (hwnd=%s): %s", hwnd, exc)
            ctx["process_name"] = proc
            ctx["window_title"] = title
        except Exception as exc:
            logger.debug("demo_recorder: active window query failed: %s", exc)

        if self._privacy is not None:
            try:
                if hasattr(self._privacy, "is_window_blocked"):
                    win_res = self._privacy.is_window_blocked(ctx["process_name"], ctx["window_title"])
                    win_blocked = bool(win_res[0]) if isinstance(win_res, tuple) else bool(win_res)
                    if win_blocked:
                        ctx["blocked"] = "privacy_window"
                        return ctx
            except Exception as exc:
                logger.warning("demo_recorder: privacy window check failed (failing closed): %s", exc)
                ctx["blocked"] = "privacy_check_error"
                return ctx

        # Active browser URL via Companion Extension when available
        if ctx["process_name"].lower() in _BROWSER_PROCS and self._browser_ext is not None and self._browser_ext.is_connected:
            try:
                tabs_res = self._browser_ext.list_tabs_sync()
                tabs = tabs_res.get("tabs") if isinstance(tabs_res, dict) else None
                if isinstance(tabs, list):
                    active_tab = next((t for t in tabs if isinstance(t, dict) and t.get("active")), None)
                    if active_tab and active_tab.get("url"):
                        url_str = str(active_tab["url"])
                        if self._privacy is not None and hasattr(self._privacy, "is_url_blocked"):
                            try:
                                url_res = self._privacy.is_url_blocked(url_str)
                                url_blocked = bool(url_res[0]) if isinstance(url_res, tuple) else bool(url_res)
                            except Exception as exc:
                                logger.warning("demo_recorder: privacy URL check failed (failing closed): %s", exc)
                                ctx["blocked"] = "privacy_check_error"
                                return ctx
                            if url_blocked:
                                ctx["blocked"] = "privacy_url"
                                return ctx
                        ctx["url"] = url_str
            except Exception as exc:
                logger.debug("demo_recorder: browser tab URL lookup failed: %s", exc)

        # UIA hovered element metadata
        try:
            if hasattr(self._controller, "get_cursor_info"):
                info = self._controller.get_cursor_info()
                el = info.get("hovered_element") if isinstance(info, dict) else None
                if isinstance(el, dict):
                    ctx["target_name"] = str(el.get("name") or "")[:120]
                    ctx["control_type"] = str(el.get("type") or el.get("control_type") or "")[:64]
                    ctx["automation_id"] = str(el.get("automation_id") or "")[:96]
                    if el.get("is_password") is True:
                        ctx["blocked"] = "password_field"
        except Exception as exc:
            logger.debug("demo_recorder: cursor UIA lookup failed: %s", exc)

        if _is_password_context(ctx["target_name"], ctx["control_type"], ctx["window_title"]):
            ctx["blocked"] = "password_field"

        return ctx

    def _capture_keyframe_if_due(self) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._keyframes) >= _MAX_KEYFRAMES or (now - self._last_keyframe_mono) < 1.5:
                return
            self._last_keyframe_mono = now
        try:
            if hasattr(self._controller, "screen"):
                if hasattr(self._controller.screen, "capture_png_bytes"):
                    png_bytes, _img, _w, _h, _ms = self._controller.screen.capture_png_bytes(monitor_index=1, max_width=1024)
                elif hasattr(self._controller.screen, "capture_png"):
                    png_bytes, _w, _h = self._controller.screen.capture_png(monitor_index=1, max_width=1024)
                else:
                    png_bytes = b""
                if png_bytes:
                    with self._lock:
                        if len(self._keyframes) < _MAX_KEYFRAMES:
                            self._keyframes.append(png_bytes)
                            self._keyframes_captured += 1
        except Exception as exc:
            logger.warning("demo_recorder: keyframe capture failed: %s", exc)

    def _flush_typing_locked(self, *, press_enter: bool) -> None:
        if not self._typing_chars:
            return
        text = "".join(self._typing_chars)
        self._typing_chars.clear()
        ctx = dict(self._typing_ctx)
        self._typing_ctx.clear()
        self._typing_hwnd = 0
        self._typing_flushes += 1
        if not text.strip():
            return
        if ctx.get("blocked") or detect_secret_reason(text):
            self._append_redacted_locked(ctx.get("process_name", ""))
            return
        if len(self._events) < _MAX_RECORDED_EVENTS:
            self._events.append(
                RecordedDemoEvent(
                    kind="type_text",
                    timestamp_s=time.monotonic() - self._started_mono,
                    process_name=ctx.get("process_name", ""),
                    window_title=ctx.get("window_title", ""),
                    exe_path=ctx.get("exe_path", ""),
                    aumid=ctx.get("aumid", ""),
                    target_name=ctx.get("target_name", ""),
                    control_type=ctx.get("control_type", ""),
                    automation_id=ctx.get("automation_id", ""),
                    url=ctx.get("url", ""),
                    text=text[:400],
                    press_enter=press_enter,
                )
            )
            self._events_captured += 1
        else:
            self._events_dropped_cap += 1

    def _handle_raw_event(self, raw: dict[str, Any]) -> None:
        kind = str(raw.get("kind") or "")
        if kind == "mouse_click":
            if int(raw.get("msg") or 0) not in (_WM_LBUTTONDOWN, _WM_RBUTTONDOWN, _WM_MBUTTONDOWN):
                return
            x, y = int(raw.get("x") or 0), int(raw.get("y") or 0)
            ctx = self._snapshot_window_context(x, y)
            with self._lock:
                self._flush_typing_locked(press_enter=False)
                if ctx.get("blocked"):
                    self._append_redacted_locked(ctx.get("process_name", ""))
                elif len(self._events) < _MAX_RECORDED_EVENTS:
                    self._events.append(
                        RecordedDemoEvent(
                            kind="click",
                            timestamp_s=time.monotonic() - self._started_mono,
                            process_name=ctx.get("process_name", ""),
                            window_title=ctx.get("window_title", ""),
                            exe_path=ctx.get("exe_path", ""),
                            aumid=ctx.get("aumid", ""),
                            target_name=ctx.get("target_name", ""),
                            control_type=ctx.get("control_type", ""),
                            automation_id=ctx.get("automation_id", ""),
                            url=ctx.get("url", ""),
                            x=x,
                            y=y,
                        )
                    )
                    self._events_captured += 1
                else:
                    self._events_dropped_cap += 1
            if not ctx.get("blocked"):
                self._capture_keyframe_if_due()
            self._emit_update("step", self.status())
            return

        if kind == "key":
            vk = int(raw.get("vk_code") or 0)
            is_down = bool(raw.get("is_down"))
            if vk in _MODIFIER_VKS:
                mod = _MODIFIER_VKS[vk]
                with self._lock:
                    if is_down:
                        self._held_modifiers.add(mod)
                    else:
                        self._held_modifiers.discard(mod)
                return
            if not is_down:
                return

            with self._lock:
                mods = set(self._held_modifiers)
            non_shift_mods = [m for m in ("ctrl", "alt", "win") if m in mods]

            # Hotkey chord (Ctrl/Alt/Win + key)
            if non_shift_mods:
                tok = vk_to_hotkey_token(vk)
                if not tok:
                    return
                keys = [*non_shift_mods, *(["shift"] if "shift" in mods else []), tok]
                ctx = self._snapshot_window_context()
                with self._lock:
                    self._flush_typing_locked(press_enter=False)
                    if ctx.get("blocked"):
                        self._append_redacted_locked(ctx.get("process_name", ""))
                    elif len(self._events) < _MAX_RECORDED_EVENTS:
                        self._events.append(
                            RecordedDemoEvent(
                                kind="hotkey",
                                timestamp_s=time.monotonic() - self._started_mono,
                                process_name=ctx.get("process_name", ""),
                                window_title=ctx.get("window_title", ""),
                                exe_path=ctx.get("exe_path", ""),
                                aumid=ctx.get("aumid", ""),
                                keys=keys,
                            )
                        )
                        self._events_captured += 1
                    else:
                        self._events_dropped_cap += 1
                self._emit_update("step", self.status())
                return

            # Tab flushes the active typing burst so focus moving to a password field
            # always re-snapshots PrivacyShield & UIA context on the next keystroke.
            if vk == 0x09:  # Tab
                with self._lock:
                    had_chars = bool(self._typing_chars)
                    self._flush_typing_locked(press_enter=False)
                    self._typing_ctx.clear()
                    self._typing_hwnd = 0
                    if had_chars:
                        self._tab_flushes += 1
                if had_chars:
                    self._emit_update("step", self.status())
                return

            # Enter flushes the active typing burst
            if vk == 0x0D:  # Enter
                with self._lock:
                    had_chars = bool(self._typing_chars)
                    self._flush_typing_locked(press_enter=True)
                if not had_chars:
                    ctx = self._snapshot_window_context()
                    with self._lock:
                        if ctx.get("blocked"):
                            self._append_redacted_locked(ctx.get("process_name", ""))
                        elif len(self._events) < _MAX_RECORDED_EVENTS:
                            self._events.append(
                                RecordedDemoEvent(
                                    kind="hotkey",
                                    timestamp_s=time.monotonic() - self._started_mono,
                                    process_name=ctx.get("process_name", ""),
                                    window_title=ctx.get("window_title", ""),
                                    keys=["enter"],
                                )
                            )
                            self._events_captured += 1
                        else:
                            self._events_dropped_cap += 1
                self._emit_update("step", self.status())
                return

            if vk == 0x08:  # Backspace edits the current typing buffer cleanly
                with self._lock:
                    if self._typing_chars:
                        self._typing_chars.pop()
                        self._typing_last_ts = time.monotonic()
                return

            ch = vk_to_printable_char(vk, shift=("shift" in mods))
            if ch is not None:
                cur_hwnd = self._get_active_hwnd_safe()
                need_ctx = False
                with self._lock:
                    if self._typing_chars and cur_hwnd and self._typing_hwnd and cur_hwnd != self._typing_hwnd:
                        self._flush_typing_locked(press_enter=False)
                        self._hwnd_switch_flushes += 1
                    if not self._typing_chars:
                        need_ctx = True
                ctx = self._snapshot_window_context() if need_ctx else None
                with self._lock:
                    if ctx is not None:
                        self._typing_ctx = ctx
                        self._typing_hwnd = int(ctx.get("hwnd") or cur_hwnd or 0)
                    if self._typing_ctx.get("blocked"):
                        self._append_redacted_locked(self._typing_ctx.get("process_name", ""))
                        return
                    if len(self._typing_chars) < 400:
                        self._typing_chars.append(ch)
                        self._typing_last_ts = time.monotonic()
