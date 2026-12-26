"""Strict schema-before-motion validator for Desktop Computer Use actions (Phase 3).

Eliminates raw-pixel guessing, implicit `(500, 500)` coordinate defaults, string booleans,
NaN wait durations, NUL-injected typing, and partially recognized hotkeys before ANY OS
pointer or keyboard event is issued.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import threading
from typing import Any

from .geometry import RectPx, cu_desktop_to_pixel, require_strict_bool, require_strict_int
from .win32_controller import VK_MAP

KEY_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "control_l": "ctrl",
    "control_r": "ctrl",
    "lcontrol": "ctrl",
    "rcontrol": "ctrl",
    "ctrl_l": "ctrl",
    "ctrl_r": "ctrl",
    "shift_l": "shift",
    "shift_r": "shift",
    "lshift": "shift",
    "rshift": "shift",
    "alt_l": "alt",
    "alt_r": "alt",
    "lalt": "alt",
    "ralt": "alt",
    "option": "alt",
    "windows": "win",
    "lwin": "win",
    "rwin": "win",
    "winleft": "win",
    "winright": "win",
    "super": "win",
    "super_l": "win",
    "super_r": "win",
    "meta": "win",
    "meta_l": "win",
    "meta_r": "win",
    "command": "ctrl",
    "cmd": "ctrl",
    "return": "enter",
    "kp_enter": "enter",
    "escape": "esc",
    "backspace": "backspace",
    "back_space": "backspace",
    "del": "delete",
    "delete": "delete",
    "tab": "tab",
    "iso_left_tab": "tab",
    "space": "space",
    "spacebar": "space",
    " ": "space",
    "arrowup": "up",
    "arrow_up": "up",
    "arrowdown": "down",
    "arrow_down": "down",
    "arrowleft": "left",
    "arrow_left": "left",
    "arrowright": "right",
    "arrow_right": "right",
    "page_up": "pageup",
    "pageup": "pageup",
    "prior": "pageup",
    "page_down": "pagedown",
    "pagedown": "pagedown",
    "next": "pagedown",
    "home": "home",
    "end": "end",
    "insert": "insert",
    "caps_lock": "capslock",
    "print": "printscreen",
    "minus": "-",
    "equal": "=",
    "plus": "plus",
    "+": "plus",
    "comma": ",",
    "period": ".",
    "slash": "/",
    "backslash": "\\",
    "bracketleft": "[",
    "bracketright": "]",
    "apostrophe": "'",
    "grave": "`",
}

VALID_BUTTONS: frozenset[str] = frozenset({"left", "right", "middle"})
VALID_DIRECTIONS: frozenset[str] = frozenset({"up", "down", "left", "right"})

_CLICK_ACTIONS: frozenset[str] = frozenset(
    {
        "click",
        "click_at",
        "left_click",
        "double_click",
        "double_click_at",
        "triple_click",
        "triple_click_at",
        "right_click",
        "right_click_at",
        "middle_click",
        "middle_click_at",
    }
)
_MOUSE_BUTTON_ACTIONS: frozenset[str] = frozenset({"mouse_down", "press_mouse_button", "mouse_up", "release_mouse_button"})
_MOVE_ACTIONS: frozenset[str] = frozenset({"move", "hover_at", "mouse_move"})
_DRAG_ACTIONS: frozenset[str] = frozenset({"drag", "drag_and_drop"})
_TYPE_ACTIONS: frozenset[str] = frozenset({"type", "type_text", "type_text_at"})
_HOTKEY_ACTIONS: frozenset[str] = frozenset({"hotkey", "key_combination", "press_key", "key_press"})
_KEY_HOLD_ACTIONS: frozenset[str] = frozenset({"key_down", "key_up"})
_SCROLL_ACTIONS: frozenset[str] = frozenset({"scroll", "scroll_at", "scroll_document"})
_WAIT_ACTIONS: frozenset[str] = frozenset({"wait", "pause", "wait_5_seconds"})

_STATS_LOCK = threading.Lock()
_ACTION_STATS: dict[str, int] = {"validated": 0, "rejected": 0}


@dataclass(frozen=True)
class ValidatedDesktopAction:
    """Validated, pixel-resolved Desktop CU action ready for policy & execution."""

    kind: str
    mutating: bool
    pixel_x: int | None = None
    pixel_y: int | None = None
    pixel_x2: int | None = None
    pixel_y2: int | None = None
    button: str = "left"
    clicks: int = 1
    text: str = ""
    press_enter: bool = False
    clear_first: bool = False
    keys: tuple[str, ...] = ()
    direction: str = "down"
    magnitude_px: int = 300
    wait_seconds: float = 1.0


def _split_hotkey_string(raw: str) -> list[str]:
    """Split a chord string on `+` without losing literal `+` keys (e.g. `+` or `ctrl++`)."""
    stripped = raw.strip()
    if not stripped:
        return []
    if stripped == "+":
        return ["plus"]
    tokens: list[str] = []
    # Handle trailing `++` (e.g. `ctrl++` or `ctrl+shift++`) where the final token is literal `+`.
    trailing_plus = stripped.endswith("++")
    body = stripped[:-2] if trailing_plus else stripped
    for part in body.split("+"):
        tok = part.strip()
        if tok:
            tokens.append(tok)
    if trailing_plus:
        tokens.append("plus")
    return tokens


def _strict_keys(raw: Any) -> tuple[str, ...]:
    """Normalize key list/tuple/chord strictly — rejects ANY unrecognized key token instead of partial chords!"""
    if isinstance(raw, str):
        tokens = _split_hotkey_string(raw)
    elif isinstance(raw, (list, tuple)) and raw and all(isinstance(x, str) for x in raw):
        tokens = [x.strip() for x in raw if x.strip()]
    else:
        raise ValueError("Keys must be a non-empty string or list/tuple of key strings.")

    if not tokens or len(tokens) > 5:
        raise ValueError("Key chord must contain between 1 and 5 tokens.")

    resolved: list[str] = []
    for tok in tokens:
        low = tok.lower()
        mapped = KEY_ALIASES.get(low, low)
        if mapped not in VK_MAP:
            raise ValueError(f"Unrecognized key token '{tok}' — refusing partial chord.")
        resolved.append(mapped)
    return tuple(resolved)


def _validate_desktop_action_inner(name: str, args: dict[str, Any], source_rect: RectPx) -> ValidatedDesktopAction:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Action name must be a non-empty string.")
    if not isinstance(args, dict):
        raise ValueError("Action arguments must be a JSON object.")
    fn = name.strip().lower()

    if fn in _CLICK_ACTIONS:
        px, py = cu_desktop_to_pixel(args.get("x"), args.get("y"), source_rect)
        if "double" in fn:
            btn, clicks = "left", 2
        elif "triple" in fn:
            btn, clicks = "left", 3
        elif "right" in fn:
            btn, clicks = "right", 1
        elif "middle" in fn:
            btn, clicks = "middle", 1
        else:
            raw_btn = args.get("button", "left")
            if not isinstance(raw_btn, str):
                raise ValueError(f"Mouse button must be a string, got {type(raw_btn).__name__}.")
            btn = raw_btn.strip().lower()
            if btn not in VALID_BUTTONS:
                raise ValueError(f"Unknown mouse button '{btn}'.")
            clicks = 1
        return ValidatedDesktopAction(kind="click", mutating=True, pixel_x=px, pixel_y=py, button=btn, clicks=clicks)

    if fn in _MOUSE_BUTTON_ACTIONS:
        px, py = cu_desktop_to_pixel(args.get("x"), args.get("y"), source_rect)
        raw_btn = args.get("button", "left")
        if not isinstance(raw_btn, str):
            raise ValueError(f"Mouse button must be a string, got {type(raw_btn).__name__}.")
        btn = raw_btn.strip().lower()
        if btn not in VALID_BUTTONS:
            raise ValueError(f"Unknown mouse button '{btn}'.")
        kind = "mouse_down" if ("down" in fn or "press" in fn) else "mouse_up"
        return ValidatedDesktopAction(kind=kind, mutating=True, pixel_x=px, pixel_y=py, button=btn)

    if fn in _MOVE_ACTIONS:
        px, py = cu_desktop_to_pixel(args.get("x"), args.get("y"), source_rect)
        return ValidatedDesktopAction(kind="move", mutating=False, pixel_x=px, pixel_y=py)

    if fn in _DRAG_ACTIONS:
        sx = args.get("start_x", args.get("x"))
        sy = args.get("start_y", args.get("y"))
        ex = args.get("end_x", args.get("destination_x", args.get("x2")))
        ey = args.get("end_y", args.get("destination_y", args.get("y2")))
        p1x, p1y = cu_desktop_to_pixel(sx, sy, source_rect)
        p2x, p2y = cu_desktop_to_pixel(ex, ey, source_rect)
        return ValidatedDesktopAction(kind="drag", mutating=True, pixel_x=p1x, pixel_y=p1y, pixel_x2=p2x, pixel_y2=p2y)

    if fn in _TYPE_ACTIONS:
        raw_text = args.get("text")
        if not isinstance(raw_text, str) or len(raw_text) == 0 or len(raw_text) > 2000:
            raise ValueError("Type action requires non-empty text (1..2000 chars).")
        if "\x00" in raw_text:
            raise ValueError("Type action text must not contain NUL bytes.")
        press_enter = require_strict_bool(args["press_enter"], "press_enter") if "press_enter" in args else False
        clear_key = "clear_before_typing" if "clear_before_typing" in args else ("clear_first" if "clear_first" in args else None)
        clear_first = require_strict_bool(args[clear_key], clear_key) if clear_key else False
        px = py = None
        if "x" in args or "y" in args:
            px, py = cu_desktop_to_pixel(args.get("x"), args.get("y"), source_rect)
        return ValidatedDesktopAction(
            kind="type", mutating=True, pixel_x=px, pixel_y=py, text=raw_text, press_enter=press_enter, clear_first=clear_first
        )

    if fn in _HOTKEY_ACTIONS:
        raw_k = args.get("keys") if "keys" in args else args.get("key")
        keys = _strict_keys(raw_k)
        return ValidatedDesktopAction(kind="hotkey", mutating=True, keys=keys)

    if fn in _KEY_HOLD_ACTIONS:
        keys = _strict_keys(args.get("key", args.get("keys")))
        if len(keys) != 1:
            raise ValueError(f"{fn} requires exactly one key.")
        return ValidatedDesktopAction(kind=fn, mutating=True, keys=keys)

    if fn in _SCROLL_ACTIONS:
        raw_dir = args.get("direction")
        if not isinstance(raw_dir, str):
            raise ValueError("Scroll direction must be a string.")
        direction = raw_dir.strip().lower()
        if direction not in VALID_DIRECTIONS:
            raise ValueError(f"Invalid scroll direction '{direction}'.")
        px, py = cu_desktop_to_pixel(args.get("x"), args.get("y"), source_rect)
        mag_val = args.get("magnitude_in_pixels", args.get("magnitude", 300))
        mag = require_strict_int(mag_val, "magnitude_in_pixels", lo=1, hi=5000)
        return ValidatedDesktopAction(kind="scroll", mutating=True, pixel_x=px, pixel_y=py, direction=direction, magnitude_px=mag)

    if fn in _WAIT_ACTIONS:
        if fn == "wait_5_seconds":
            secs = 5.0
        else:
            raw_s = args.get("seconds", 1.0)
            if type(raw_s) not in (int, float) or not math.isfinite(raw_s) or raw_s <= 0 or raw_s > 10:
                raise ValueError("wait seconds must be a finite number in (0, 10].")
            secs = float(raw_s)
        return ValidatedDesktopAction(kind="wait", mutating=False, wait_seconds=secs)

    if fn == "take_screenshot":
        return ValidatedDesktopAction(kind="take_screenshot", mutating=False)

    raise ValueError(f"Unsupported desktop action '{name}'.")


def validate_desktop_action(name: str, args: dict[str, Any], source_rect: RectPx) -> ValidatedDesktopAction:
    """Strictly validate a Desktop CU action against schema before any input motion."""
    try:
        validated = _validate_desktop_action_inner(name, args, source_rect)
    except Exception:
        with _STATS_LOCK:
            _ACTION_STATS["rejected"] += 1
        raise
    with _STATS_LOCK:
        _ACTION_STATS["validated"] += 1
    return validated


def get_actions_debug_snapshot() -> dict[str, int]:
    """Return thread-safe desktop action validation counters."""
    with _STATS_LOCK:
        return dict(_ACTION_STATS)


def reset_actions_debug_stats() -> None:
    """Reset desktop action validation counters (for isolated tests)."""
    with _STATS_LOCK:
        _ACTION_STATS["validated"] = 0
        _ACTION_STATS["rejected"] = 0
