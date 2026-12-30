"""Autonomous Gemini Computer Use orchestrator backed by Phase 1-5 architecture.

Integrates:
- Phase 0: Canonical `ComputerUseOutcome` (`ok == completed == (state == "succeeded")`) +
  allowlisted rotating `RunTrace` JSONL logging.
- Phase 1: Pre-execution `evaluate_policy(...)` + `InputGuard` lease-generation fencing +
  transactional SQLite `ActionLedger`.
- Phase 2: Unified `providers/` adapter (`generate` default control, `generate_ref`,
  `interactions` behind explicit server-storage consent, and explicit `vision` fallback)
  with single retry owner (`call_with_bounded_retry`, SDK `attempts=1`).
- Phase 3: Strict `0..999` geometry contract (`actions.py` / `geometry.py`), masked ROI
  verification, and `StuckLoopDetector` (oscillation + no-progress recovery).
- Phase 4: Per-owner 15-minute `TaskCheckpointStore` continuity and live steering revisions.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
import io
import logging
import math
import os
import re
import threading
import time
from typing import Any, Callable, Literal
import uuid

from google import genai
from PIL import Image, ImageChops, ImageStat

logger = logging.getLogger(__name__)

_win_user32: Any = None
if os.name == "nt":
    import ctypes as _ctypes
    from ctypes import wintypes as _wintypes

    _win_user32 = _ctypes.WinDLL("user32", use_last_error=True)
    _win_user32.GetWindowRect.argtypes = [_wintypes.HWND, _ctypes.POINTER(_wintypes.RECT)]
    _win_user32.GetWindowRect.restype = _wintypes.BOOL
    _win_user32.GetWindowThreadProcessId.argtypes = [_wintypes.HWND, _ctypes.POINTER(_wintypes.DWORD)]
    _win_user32.GetWindowThreadProcessId.restype = _wintypes.DWORD

from .actions import KEY_ALIASES, validate_desktop_action
from .geometry import RectPx
from .goal_verifier import (
    GoalSpec,
    VisualGoalJudgment,
    infer_goal_spec,
    is_destructive_or_submit_goal,
    verify_goal_with_visual_judge,
)
from .input_arbiter import InputArbiter
from .input_guard import ElevatedWindowBlockedError
from .screen_capture import CaptureFenceError
from .structured_uia import format_uia_context_lines
from .outcomes import (
    ActionRecord,
    ActionStatus,
    ComputerUseOutcome,
    EffectStatus,
    ProviderDiagnostic,
    evaluate_no_call_outcome,
    extract_provider_diagnostic,
    scrub_sensitive_text,
)
from .policy import SafetyMode, evaluate_policy
from .providers import (
    ProviderCallFailed,
    ProviderProfile,
    ProviderResult,
    RouteKind,
    call_with_bounded_retry,
    create_provider,
    default_provider_route,
)
from .run_manager import ActionLedger
from .schemas import (
    InspectUiArgs,
    KeyboardHotkeyArgs,
    KeyboardTypeArgs,
    ListWindowsArgs,
    MonitorInfo,
    MouseClickArgs,
    MouseMoveDragArgs,
    MouseScrollArgs,
    OpenUrlArgs,
    WebSearchArgs,
    WindowInfo,
)
from .task_store import TaskCheckpoint
from .trace import RunTrace
from .verify import StuckLoopDetector, compute_roi_fingerprint, verify_roi_change
from .win32_controller import APP_ALIASES, BROWSER_SPECS, VK_MAP, Win32Controller

DEFAULT_COMPUTER_USE_MODEL = "gemini-3.5-flash-lite"
# Strictly pinned to gemini-3.5-flash-lite per user requirement (never switch to other models).
COMPUTER_USE_MODEL_CASCADE: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
)
VISION_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
)

# Per-(route, model) TTL circuit breaker: prevents re-paying 3-8s 5xx/503/429 timeouts
# on every command when a specific Gemini endpoint route is temporarily degraded.
_ROUTE_HEALTH_LOCK = threading.Lock()
_ROUTE_COOLDOWN_UNTIL: dict[tuple[str, str], float] = {}


def clear_route_health_cache() -> None:
    """Reset the in-memory Computer Use route cooldown cache (useful for tests/manual retry)."""
    with _ROUTE_HEALTH_LOCK:
        _ROUTE_COOLDOWN_UNTIL.clear()


def _mark_route_unhealthy(route: str, model: str, error_code: str) -> None:
    ttl_s = 600.0 if error_code == "model_unavailable" else 180.0
    with _ROUTE_HEALTH_LOCK:
        _ROUTE_COOLDOWN_UNTIL[(route, model)] = time.monotonic() + ttl_s


def _is_route_cooled_down(route: str, model: str) -> bool:
    now = time.monotonic()
    with _ROUTE_HEALTH_LOCK:
        until = _ROUTE_COOLDOWN_UNTIL.get((route, model), 0.0)
        if until <= now:
            _ROUTE_COOLDOWN_UNTIL.pop((route, model), None)
            return False
        return True


def route_health_snapshot() -> dict[str, float]:
    """Return remaining cooldown seconds for any currently unhealthy `(route, model)` entries."""
    now = time.monotonic()
    with _ROUTE_HEALTH_LOCK:
        return {
            f"{route}:{model}": round(until - now, 2)
            for (route, model), until in _ROUTE_COOLDOWN_UNTIL.items()
            if until > now
        }


def _scrub_secret(text: str, extra: tuple[str, ...] = ()) -> str:
    return scrub_sensitive_text(text, extra_secrets=extra)


def normalize_key_tokens(raw_keys: Any) -> list[str]:
    """Convert Computer Use key tokens (`"Ctrl+L"`, `"Ctrl++"`, `["Control_L", "c"]`, `"Return"`) to VK_MAP tokens."""
    parts: list[str] = []
    if isinstance(raw_keys, list):
        for item in raw_keys:
            parts.extend(normalize_key_tokens(item))
        return parts
    if not isinstance(raw_keys, str):
        return []
    raw = raw_keys.strip()
    if not raw:
        return []
    if raw == "+":
        tokens = ["plus"]
    else:
        # Preserve literal '+' key in chords like "Ctrl++" or "Ctrl+Shift++"
        sentinel = "\x00PLUS\x00"
        normalized = re.sub(r"\+\s*\+$", f"+{sentinel}", raw)
        tokens = [
            ("plus" if t == sentinel else t)
            for t in (p.strip() for p in re.split(r"\s*\+\s*", normalized))
            if t
        ]
    out: list[str] = []
    for tok in tokens:
        low_tok = tok.lower()
        mapped = KEY_ALIASES.get(low_tok, low_tok)
        if mapped not in VK_MAP and low_tok in VK_MAP:
            mapped = low_tok
        elif mapped == "+" and "plus" in VK_MAP:
            mapped = "plus"
        elif mapped == "=" and "equal" in VK_MAP:
            mapped = "equal"
        if mapped in VK_MAP:
            out.append(mapped)
        elif len(mapped) == 1 and mapped.isalnum():
            out.append(mapped)
    return out


def normalize_coord(val: Any, axis_pixels: int) -> int:
    """Legacy normalized coordinate helper retained for direct-tool compatibility tests."""
    if isinstance(val, bool):
        return 500
    try:
        num = float(val)
    except (TypeError, ValueError):
        return 500
    if not math.isfinite(num):
        return 500
    if num > 1000.0 and axis_pixels > 0:
        num = (num / float(axis_pixels)) * 1000.0
    return max(0, min(1000, int(round(num))))


COMPUTER_USE_SYSTEM_INSTRUCTION = (
    "You are a fast, general-purpose Windows 11 Desktop Computer Use agent executing any user GUI goal across browsers, native apps, editors, Office tools, and Windows Settings.\n"
    "Rules:\n"
    "1. Coordinates are strict normalized integers 0..999 across the captured monitor (top-left=(0,0), bottom-right=(999,999)).\n"
    "2. Inspect the screenshot and visible UIA controls carefully before acting — target the interior center of buttons, links, inputs, or menus.\n"
    "3. MEMORY, ERROR AVOIDANCE & SHORTCUTS: If <memory> includes [AVOID — LEARNED ERRORS], strictly obey them and never repeat listed dead-ends. If [VERIFIED PROCESS / PLAYBOOK] or App Card shortcuts match the goal, prefer those verified steps and shortcuts instead of blind clicking.\n"
    "4. SPEED: On stable screens/forms/dialogs, batch 1 to 4 sequential dependent actions in a single turn (e.g., click input + type text + press Enter) instead of spending one turn per micro-click.\n"
    "5. Never click the assistant's floating pill bar at the edge of the screen.\n"
    "6. If a choice is ambiguous, or login/CAPTCHA/payment/permission is required, stop and ask ONLY for the missing choice.\n"
    "7. Report only confirmed effects visible in the latest screenshot. Never claim success without visible confirmation."
)

_GOAL_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "onto", "your",
        "click", "open", "type", "press", "select", "go", "navigate", "please", "screen",
        "window", "button", "link", "page", "site", "app", "make", "turn", "start",
    }
)

_FULL_MONITOR_GOAL_HINTS: tuple[str, ...] = (
    "taskbar",
    "start menu",
    "system tray",
    "desktop",
    "switch window",
    "switch to",
    "alt+tab",
    "notification",
    "wallpaper",
)

CaptureScope = Literal["auto", "window", "monitor"]


def compute_smart_window_rect(
    goal: str,
    window_rect: RectPx | None,
    monitor: MonitorInfo,
    *,
    capture_scope: CaptureScope = "auto",
) -> RectPx:
    """Choose between active-window smart crop and full-monitor capture safely.

    Strategy:
        - Returns the full monitor rect when `capture_scope == "monitor"`, when no
          valid foreground window rect is available, or when an `"auto"` goal targets
          shell/cross-app regions (taskbar, Start menu, desktop, switching windows).
        - Clamps `window_rect` strictly inside `monitor` (preserving negative-origin
          multi-monitor coordinates).
        - In `"auto"` mode, activates window cropping when the active window is at
          least `420x300` px and occupies `< 85%` of the monitor area (so windowed
          dense apps like Blender/VS Code/Excel get crisp 1:1 pixels instead of
          shrinking across the whole display).
    """
    mon_rect = RectPx(monitor.left, monitor.top, monitor.width, monitor.height)
    if capture_scope == "monitor" or window_rect is None:
        return mon_rect

    low_goal = (goal or "").strip().lower()
    if capture_scope == "auto" and any(hint in low_goal for hint in _FULL_MONITOR_GOAL_HINTS):
        return mon_rect

    left = max(mon_rect.left, window_rect.left)
    top = max(mon_rect.top, window_rect.top)
    right = min(mon_rect.right, window_rect.right)
    bottom = min(mon_rect.bottom, window_rect.bottom)
    w = right - left
    h = bottom - top
    if w <= 0 or h <= 0:
        return mon_rect

    if capture_scope == "window":
        return RectPx(left, top, w, h) if (w >= 200 and h >= 200) else mon_rect

    mon_area = max(1, mon_rect.width * mon_rect.height)
    win_area = w * h
    if w >= 420 and h >= 300 and (win_area / float(mon_area)) < 0.85:
        return RectPx(left, top, w, h)
    return mon_rect


def compute_zoom_rect(
    px: int,
    py: int,
    monitor: MonitorInfo,
    *,
    zoom_factor: float = 2.0,
) -> RectPx:
    """Compute a clamped 2x zoom viewport centered on physical pixel `(px, py)`."""
    factor = max(1.5, min(4.0, float(zoom_factor)))
    zw = max(320, min(monitor.width, int(round(monitor.width / factor))))
    zh = max(240, min(monitor.height, int(round(monitor.height / factor))))
    left = int(round(px - zw / 2.0))
    top = int(round(py - zh / 2.0))
    left = max(monitor.left, min(monitor.left + monitor.width - zw, left))
    top = max(monitor.top, min(monitor.top + monitor.height - zh, top))
    return RectPx(left, top, zw, zh)


class _RouteUnavailableError(RuntimeError):
    """Raised ONLY before any mutation when a Gemini model/route fails with a retryable/unavailable error."""

    def __init__(self, message: str, diagnostic: ProviderDiagnostic | None = None) -> None:
        super().__init__(message)
        self.diagnostic = diagnostic


class ComputerUseAgent:
    """Orchestrates multi-step visual GUI goals through Phase 1-4 providers, policy, and verification."""

    def __init__(self, controller: Win32Controller, *, ledger: ActionLedger | None = None) -> None:
        self.controller = controller
        self.ledger = ledger
        self._stats_lock = threading.Lock()
        self._stats: dict[str, int] = {
            "runs_started": 0,
            "runs_succeeded": 0,
            "runs_failed": 0,
            "runs_cancelled": 0,
            "route_fallbacks": 0,
            "step_callback_errors": 0,
            "uia_hint_timeouts": 0,
        }

    def debug_snapshot(self) -> dict[str, Any]:
        """Return privacy-safe run & health counters for testing-mode diagnostics."""
        with self._stats_lock:
            stats = dict(self._stats)
        return {
            "pinned_model": DEFAULT_COMPUTER_USE_MODEL,
            "active_cooldowns": route_health_snapshot(),
            "stats": stats,
        }

    def format_debug_report(self) -> str:
        """Return a compact single-line testing-mode summary."""
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"ComputerUseAgent model={snap['pinned_model']} runs={s['runs_started']} "
            f"(ok={s['runs_succeeded']} fail={s['runs_failed']} cancel={s['runs_cancelled']}) "
            f"fallbacks={s['route_fallbacks']} cb_err={s['step_callback_errors']} "
            f"uia_timeouts={s['uia_hint_timeouts']} cooldowns={len(snap['active_cooldowns'])}"
        )

    def _emit_step(self, on_step: Callable[[dict[str, Any]], None] | None, payload: dict[str, Any]) -> None:
        """Invoke `on_step` safely so a disconnected UI listener never aborts an in-flight run."""
        if on_step is None:
            return
        try:
            on_step(payload)
        except Exception as exc:
            with self._stats_lock:
                self._stats["step_callback_errors"] += 1
            logger.debug("computer_use_agent: on_step callback failed (%s)", exc)

    def _interruptible_sleep(self, seconds: float, cancel_event: threading.Event | None) -> bool:
        dur = float(seconds) if math.isfinite(seconds) else 0.0
        if dur <= 0.0:
            return not (self.controller._abort_event.is_set() or (cancel_event is not None and cancel_event.is_set()))
        deadline = time.perf_counter() + dur
        while True:
            if self.controller._abort_event.is_set() or (cancel_event is not None and cancel_event.is_set()):
                return False
            rem = deadline - time.perf_counter()
            if rem <= 0.0:
                return True
            slice_s = min(0.05, rem)
            if cancel_event is not None:
                if cancel_event.wait(timeout=slice_s):
                    return False
            else:
                if self.controller._abort_event.wait(timeout=slice_s):
                    return False

    def _get_process_name_for_hwnd(self, hwnd: int) -> str:
        """Resolve process basename for a Win32 HWND safely with 64-bit ctypes signatures."""
        if not hwnd or _win_user32 is None:
            return ""
        try:
            import ctypes

            pid_v = ctypes.c_uint32(0)
            _win_user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid_v))
            pid = int(pid_v.value)
            if pid <= 0:
                return ""
            return str(self.controller._get_process_name(pid) or "")
        except Exception:
            return ""

    def _get_window_rect(self, hwnd: int) -> RectPx | None:
        """Return physical `RectPx` for a live Windows HWND (or None if unavailable/mocked)."""
        if not hwnd or _win_user32 is None or not isinstance(self.controller, Win32Controller):
            return None
        try:
            import ctypes
            from ctypes import wintypes

            rc = wintypes.RECT()
            if not _win_user32.GetWindowRect(int(hwnd), ctypes.byref(rc)):
                return None
            w = int(rc.right) - int(rc.left)
            h = int(rc.bottom) - int(rc.top)
            if w <= 0 or h <= 0:
                return None
            return RectPx(int(rc.left), int(rc.top), w, h)
        except Exception:
            return None

    def _capture_frame(
        self,
        monitor_index: int,
        *,
        crop_rect: RectPx | None = None,
        monitor: MonitorInfo | None = None,
    ) -> tuple[bytes, Image.Image | None, int, int, float]:
        """Capture a lossless PNG frame for Computer Use (Gemini strictly requires `image/png`).

        When `crop_rect` is a strict sub-region of `monitor`, captures only that
        physical `RectPx` (active-window smart crop or 2x click-zoom viewport) so
        small toolbar buttons render with 2x-4x higher pixel clarity.
        """
        t0 = time.perf_counter()
        is_subrect = (
            crop_rect is not None
            and monitor is not None
            and (
                crop_rect.left != monitor.left
                or crop_rect.top != monitor.top
                or crop_rect.width != monitor.width
                or crop_rect.height != monitor.height
            )
        )
        # Support unit-test stubs that specifically mock `capture_jpeg`
        capture_jpeg_fn = getattr(self.controller.screen, "capture_jpeg", None)
        if capture_jpeg_fn is not None and type(capture_jpeg_fn).__module__.startswith("unittest.mock"):
            frame = capture_jpeg_fn(
                monitor_index=monitor_index,
                max_width=1280,
                jpeg_quality=80,
                high_quality_resize=True,
                skip_if_unchanged=False,
            )
            raw = base64.b64decode(frame.base64_jpeg)
            rgb: Image.Image | None = None
            try:
                rgb = Image.open(io.BytesIO(raw)).convert("RGB")
                if is_subrect and crop_rect is not None and monitor is not None:
                    sx = rgb.width / float(max(1, monitor.width))
                    sy = rgb.height / float(max(1, monitor.height))
                    x1 = max(0, min(rgb.width - 1, int((crop_rect.left - monitor.left) * sx)))
                    y1 = max(0, min(rgb.height - 1, int((crop_rect.top - monitor.top) * sy)))
                    x2 = max(x1 + 1, min(rgb.width, int(round((crop_rect.right - monitor.left) * sx))))
                    y2 = max(y1 + 1, min(rgb.height, int(round((crop_rect.bottom - monitor.top) * sy))))
                    rgb = rgb.crop((x1, y1, x2, y2))
                    buf = io.BytesIO()
                    rgb.save(buf, format="PNG", compress_level=1)
                    raw = buf.getvalue()
                    return raw, rgb, rgb.width, rgb.height, round((time.perf_counter() - t0) * 1000.0, 2)
                if not raw.startswith(b"\x89PNG"):
                    buf = io.BytesIO()
                    rgb.save(buf, format="PNG", compress_level=1)
                    raw = buf.getvalue()
            except Exception:
                rgb = None
            return raw, rgb, frame.width, frame.height, round((time.perf_counter() - t0) * 1000.0, 2)

        if is_subrect and crop_rect is not None and hasattr(self.controller.screen, "capture_rect_png_bytes"):
            return self.controller.screen.capture_rect_png_bytes(
                crop_rect,
                monitor=monitor,
                max_width=1280,
                compress_level=1,
            )

        return self.controller.screen.capture_png_bytes(
            monitor_index=monitor_index,
            max_width=1280,
            compress_level=1,
        )

    def _gather_ui_context_hint(self) -> tuple[str, float]:
        t0 = time.perf_counter()
        hwnd = self.controller._get_active_hwnd()
        active = self.controller._get_window_title(hwnd) or "Desktop"
        hints: list[str] = [f"Active window: {active}"]
        # Skip expensive ~250-310ms full UIA tree walk on browser windows (webpage DOM is not in UIA)
        is_browser = False
        if hwnd and isinstance(self.controller, Win32Controller):
            proc = self._get_process_name_for_hwnd(hwnd).lower()
            is_browser = proc in ("chrome.exe", "msedge.exe", "brave.exe", "firefox.exe")
        if not is_browser:
            try:
                elems: list[dict[str, Any]] = []
                if hwnd and isinstance(self.controller, Win32Controller) and hasattr(self.controller, "uia"):
                    mon = self.controller._monitor_for_hwnd(hwnd)
                    elems = self.controller.uia.inspect_hwnds(
                        hwnds=[("active_window", hwnd)],
                        monitor=mon,
                        max_elements=18,
                        deadline_ms=120.0,
                        include_metadata=True,
                    )
                else:
                    uia = self.controller.inspect_ui(InspectUiArgs(scope="active_window", max_elements=18))
                    elems = list(uia.get("elements") or [])
                if elems:
                    controls_line, shortcuts_line = format_uia_context_lines(elems, max_items=16)
                    if controls_line:
                        hints.append(controls_line)
                    if shortcuts_line:
                        hints.append(shortcuts_line)
            except Exception:
                pass
        return "\n".join(hints), round((time.perf_counter() - t0) * 1000.0, 2)

    @staticmethod
    def _action_roi(
        name: str,
        args: dict[str, Any],
        monitor: MonitorInfo,
        image: Image.Image,
        *,
        source_rect: RectPx | None = None,
    ) -> RectPx | None:
        rect = source_rect or RectPx(monitor.left, monitor.top, monitor.width, monitor.height)
        try:
            action = validate_desktop_action(name, args, rect)
        except ValueError:
            return None
        if action.pixel_x is None or action.pixel_y is None:
            return None
        x = int((action.pixel_x - rect.left) * image.width / max(1, rect.width))
        y = int((action.pixel_y - rect.top) * image.height / max(1, rect.height))
        radius = 64 if action.kind in ("scroll", "drag") else 36
        x2 = int((action.pixel_x2 - rect.left) * image.width / max(1, rect.width)) if action.pixel_x2 is not None else x
        y2 = int((action.pixel_y2 - rect.top) * image.height / max(1, rect.height)) if action.pixel_y2 is not None else y
        left, top = max(0, min(x, x2) - radius), max(0, min(y, y2) - radius)
        right, bottom = min(image.width, max(x, x2) + radius + 1), min(image.height, max(y, y2) + radius + 1)
        return RectPx(left, top, right - left, bottom - top)

    def _execute_action(
        self,
        name: str,
        args: dict[str, Any],
        monitor: MonitorInfo,
        cancel_event: threading.Event | None,
        *,
        arbiter: InputArbiter | None = None,
        source_rect: RectPx | None = None,
    ) -> tuple[ActionStatus, EffectStatus, dict[str, Any], float]:
        """Validate schema strictly (Phase 3) and execute one desktop action."""
        fn = name.strip().lower()
        source_rect = source_rect or RectPx(monitor.left, monitor.top, monitor.width, monitor.height)

        if (cancel_event and cancel_event.is_set()) or self.controller._abort_event.is_set():
            return "ignored", "none", {"status": "cancelled"}, 0.0
        if fn in ("mouse_down", "mouse_up", "press_mouse_button", "release_mouse_button", "key_down", "key_up"):
            return "ignored", "none", {"status": "error", "error": "Use a complete drag or hotkey; standalone held input is disabled."}, 0.0

        # Browser-environment aliases still supported cleanly when requested
        if fn in ("navigate", "open_web_browser", "search", "go_back", "go_forward") and arbiter is not None:
            arbiter.set_independent_mode(False)
            if arbiter.is_preempted:
                return "skipped_stale", "none", {"status": "physical_input_busy"}, 0.0
        if fn == "navigate":
            url = str(args.get("url", "")).strip()
            if not url:
                return "error", "none", {"status": "error", "error": "Missing url"}, 0.05
            res = self.controller.open_url(OpenUrlArgs(url=url, browser="default"))
            return "issued", "issued", {"status": "navigated", **res}, 1.0
        if fn == "open_web_browser":
            res = self.controller.open_url(OpenUrlArgs(url="https://www.google.com", browser="default"))
            return "issued", "issued", {"status": "opened_browser", **res}, 0.9
        if fn == "search":
            q = str(args.get("query", "")).strip()
            if not q:
                return "error", "none", {"status": "error", "error": "Missing query"}, 0.05
            res = self.controller.web_search(WebSearchArgs(query=q, engine="google", browser="default"))
            return "issued", "issued", {"status": "searched", **res}, 1.0
        if fn == "go_back":
            self.controller.keyboard_hotkey(KeyboardHotkeyArgs(keys=["alt", "left"]))
            return "issued", "issued", {"status": "went_back"}, 0.5
        if fn == "go_forward":
            self.controller.keyboard_hotkey(KeyboardHotkeyArgs(keys=["alt", "right"]))
            return "issued", "issued", {"status": "went_forward"}, 0.5

        try:
            validated = validate_desktop_action(name, args, source_rect)
        except ValueError as exc:
            msg = str(exc)
            if "Unsupported desktop action" in msg:
                return "unknown_action", "none", {"status": "unsupported_action", "error": msg}, 0.05
            return "ignored", "none", {"status": "invalid_schema", "error": msg}, 0.05

        def to_norm(px: int, py: int) -> tuple[int, int]:
            nx = max(0, min(1000, int(round(((px - monitor.left) / max(1, monitor.width - 1)) * 1000))))
            ny = max(0, min(1000, int(round(((py - monitor.top) / max(1, monitor.height - 1)) * 1000))))
            return nx, ny

        # UI Automation and the virtual cursor do not require the system pointer.
        # An unsupported pattern falls back only before any independent effect was attempted.
        if validated.pixel_x is not None and validated.pixel_y is not None:
            independent_op = None
            options: dict[str, Any] = {}
            if validated.kind == "click" and validated.button == "left" and validated.clicks == 1:
                independent_op = "click"
            elif validated.kind == "move" and fn != "hover_at":
                independent_op = "move"
            elif validated.kind == "type" and not validated.press_enter:
                independent_op = "type"
                options = {"text": validated.text, "replace": validated.clear_first}
            elif validated.kind == "scroll":
                independent_op = "scroll"
                options = {"direction": validated.direction, "amount": max(1, round(validated.magnitude_px / 120))}
            if independent_op and callable(getattr(self.controller, "independent_pointer_action", None)):
                if arbiter is not None:
                    arbiter.set_independent_mode(True)
                result = self.controller.independent_pointer_action(
                    monitor, validated.pixel_x, validated.pixel_y, operation=independent_op, **options,
                )
                if isinstance(result, dict) and result.get("independent") is True:
                    if result.get("effect_unknown"):
                        return "unverified", "unknown", {"status": "uncertain_independent_effect", **result}, 0.05
                    if result.get("verified"):
                        return "verified", "verified", {"status": f"{independent_op}_verified", **result}, 0.05
                    return "issued", "issued", {"status": f"{independent_op}_issued", **result}, 0.25

        if validated.kind not in ("wait", "take_screenshot") and arbiter is not None:
            arbiter.set_independent_mode(False)
            if arbiter.is_preempted:
                return "skipped_stale", "none", {"status": "physical_input_busy"}, 0.0

        if validated.kind == "click":
            assert validated.pixel_x is not None and validated.pixel_y is not None
            nx, ny = to_norm(validated.pixel_x, validated.pixel_y)
            res = self.controller.mouse_click(
                MouseClickArgs(x=nx, y=ny, button=validated.button, clicks=validated.clicks, monitor_index=monitor.index),  # type: ignore[arg-type]
                show_ripple=False,
                pixel_target=(validated.pixel_x, validated.pixel_y),
            )
            return "issued", "issued", {"status": "clicked", "x": nx, "y": ny, "pixel": [res["pixel_x"], res["pixel_y"]]}, 0.35

        if validated.kind in ("mouse_down", "mouse_up"):
            assert validated.pixel_x is not None and validated.pixel_y is not None
            nx, ny = to_norm(validated.pixel_x, validated.pixel_y)
            res = self.controller.mouse_button_hold(
                nx, ny, button=validated.button, down=(validated.kind == "mouse_down"), monitor_index=monitor.index
            )
            return "issued", "issued", {"status": validated.kind, **res}, 0.12

        if validated.kind == "move":
            assert validated.pixel_x is not None and validated.pixel_y is not None
            nx, ny = to_norm(validated.pixel_x, validated.pixel_y)
            res = self.controller.mouse_move_drag(MouseMoveDragArgs(x1=nx, y1=ny, drag=False, monitor_index=monitor.index))
            return "verified", "verified", {"status": "moved", **res}, 0.15

        if validated.kind == "drag":
            assert validated.pixel_x is not None and validated.pixel_y is not None
            assert validated.pixel_x2 is not None and validated.pixel_y2 is not None
            nx1, ny1 = to_norm(validated.pixel_x, validated.pixel_y)
            nx2, ny2 = to_norm(validated.pixel_x2, validated.pixel_y2)
            res = self.controller.mouse_move_drag(
                MouseMoveDragArgs(x1=nx1, y1=ny1, x2=nx2, y2=ny2, drag=True, monitor_index=monitor.index)
            )
            return "issued", "issued", {"status": "dragged", **res}, 0.30

        if validated.kind == "type":
            if validated.pixel_x is not None and validated.pixel_y is not None:
                nx, ny = to_norm(validated.pixel_x, validated.pixel_y)
                self.controller.mouse_click(
                    MouseClickArgs(x=nx, y=ny, button="left", clicks=1, monitor_index=monitor.index),
                    show_ripple=False,
                    pixel_target=(validated.pixel_x, validated.pixel_y),
                )
                if not self._interruptible_sleep(0.10, cancel_event):
                    return "error", "unknown", {"status": "cancelled"}, 0.0
            res = self.controller.keyboard_type(
                KeyboardTypeArgs(text=validated.text, press_enter=validated.press_enter, clear_first=validated.clear_first, use_clipboard_paste=False)
            )
            return "issued", "issued", {"status": "typed", **res}, (0.55 if validated.press_enter else 0.25)

        if validated.kind == "hotkey":
            res = self.controller.keyboard_hotkey(KeyboardHotkeyArgs(keys=list(validated.keys)))
            return "issued", "issued", {"status": "key_pressed", **res}, 0.30

        if validated.kind in ("key_down", "key_up"):
            res = self.controller.key_hold(validated.keys[0], down=(validated.kind == "key_down"))
            return "issued", "issued", {"status": validated.kind, **res}, 0.10

        if validated.kind == "scroll":
            assert validated.pixel_x is not None and validated.pixel_y is not None
            nx, ny = to_norm(validated.pixel_x, validated.pixel_y)
            ticks = max(2, min(15, int(round(validated.magnitude_px / 120.0))))
            dy = ticks if validated.direction == "up" else (-ticks if validated.direction == "down" else 0)
            dx = ticks if validated.direction == "right" else (-ticks if validated.direction == "left" else 0)
            res = self.controller.mouse_scroll(
                MouseScrollArgs(delta_y=dy, delta_x=dx, x=nx, y=ny, monitor_index=monitor.index)
            )
            return "issued", "issued", {"status": "scrolled", "direction": validated.direction, **res}, 0.30

        if validated.kind == "wait":
            self._interruptible_sleep(validated.wait_seconds, cancel_event)
            return "verified", "verified", {"status": "waited", "seconds": validated.wait_seconds}, 0.05

        if validated.kind == "take_screenshot":
            return "verified", "verified", {"status": "screenshot_captured"}, 0.05

        return "unknown_action", "none", {"status": "unsupported_action", "action": fn}, 0.05

    def _wait_for_ui_settle(
        self,
        before_rgb: Image.Image | None,
        monitor_index: int,
        max_wait_s: float,
        cancel_event: threading.Event | None,
    ) -> tuple[bytes, Image.Image | None, int, int, float]:
        """Event-driven fast settle: polls every 45ms and returns early once pixels change & stabilize."""
        t0 = time.perf_counter()
        if max_wait_s <= 0.05:
            return self._capture_frame(monitor_index)

        if isinstance(self.controller, Win32Controller):
            # Poll inexpensive RGB frames; encode only the final observation sent to the model.
            # Uses C-native ImageChops.difference + ImageStat instead of pure-Python pixel loops.
            def thumbnail_img(image: Image.Image) -> Image.Image:
                small = image.resize((160, 90), resample=Image.Resampling.BILINEAR).convert("L")
                # Progress pill and taskbar animations are unrelated to the effect.
                small.paste(0, (0, 0, 160, 6))
                return small

            previous = thumbnail_img(before_rgb) if before_rgb is not None else None
            baseline = previous
            changed = False
            last_rgb = before_rgb
            deadline = t0 + max_wait_s
            while time.perf_counter() < deadline:
                if not self._interruptible_sleep(0.035, cancel_event):
                    break
                last_rgb = self.controller.screen.capture_rgb_image(monitor_index=monitor_index, max_width=1280)
                current = thumbnail_img(last_rgb)
                if baseline is not None and not changed:
                    diff_base = ImageChops.difference(baseline, current)
                    max_delta = ImageStat.Stat(diff_base).extrema[0][1]
                    changed = max_delta >= 12
                if changed and previous is not None:
                    diff_prev = ImageChops.difference(previous, current)
                    mean_delta = float(ImageStat.Stat(diff_prev).mean[0])
                    if mean_delta < 0.25:
                        break
                previous = current
            if last_rgb is not None:
                buf = io.BytesIO()
                last_rgb.save(buf, format="PNG", compress_level=1)
                return buf.getvalue(), last_rgb, last_rgb.width, last_rgb.height, round((time.perf_counter() - t0) * 1000, 2)
            return self._capture_frame(monitor_index)

        # Wait initial 45ms slice so immediate click/key animations begin
        if not self._interruptible_sleep(0.045, cancel_event):
            return self._capture_frame(monitor_index)

        deadline = t0 + max(0.09, max_wait_s)
        saw_change = False
        prev_thumb: Image.Image | None = None
        last_frame = self._capture_frame(monitor_index)
        raw_img, rgb, img_w, img_h, _ = last_frame

        if before_rgb is not None and rgb is not None and before_rgb.size == rgb.size:
            pill_mask = (RectPx(0, 0, rgb.width, min(68, rgb.height)),)
            full_roi = RectPx(0, 0, rgb.width, rgb.height)
            if verify_roi_change(before_rgb, rgb, full_roi, mask_rects=pill_mask, min_changed_ratio=0.002).changed:
                saw_change = True
            prev_thumb = rgb.resize((64, 36), resample=Image.Resampling.NEAREST).convert("L")

        while time.perf_counter() < deadline:
            if not self._interruptible_sleep(0.05, cancel_event):
                break
            last_frame = self._capture_frame(monitor_index)
            raw_img, rgb, img_w, img_h, _ = last_frame
            if rgb is None:
                continue
            cur_thumb = rgb.resize((64, 36), resample=Image.Resampling.NEAREST).convert("L")
            if not saw_change and before_rgb is not None and before_rgb.size == rgb.size:
                pill_mask = (RectPx(0, 0, rgb.width, min(68, rgb.height)),)
                full_roi = RectPx(0, 0, rgb.width, rgb.height)
                if verify_roi_change(before_rgb, rgb, full_roi, mask_rects=pill_mask, min_changed_ratio=0.002).changed:
                    saw_change = True
            if saw_change and prev_thumb is not None and prev_thumb.size == cur_thumb.size:
                diff_avg = float(ImageStat.Stat(ImageChops.difference(prev_thumb, cur_thumb)).mean[0])
                if diff_avg < 1.0:
                    break  # UI changed and settled cleanly!
            prev_thumb = cur_thumb

        return raw_img, rgb, img_w, img_h, round((time.perf_counter() - t0) * 1000.0, 2)

    def _evaluate_independent_evidence(
        self,
        *,
        goal_spec: GoalSpec,
        initial_hwnd: int,
        initial_title: str,
        verified_actions: int,
        issued_mutations: int,
        actions_log: list[ActionRecord],
        goal_oracle: Callable[[], bool] | None = None,
    ) -> bool:
        """Determine objectively whether independent OS/oracle evidence confirms goal completion.

        Honors Sol Delivery 2 invariants:
        - A prior click, pixel delta, or model "Done." text alone NEVER constitutes goal evidence.
        - Goals with explicit `required_predicates` (e.g. review/draw/forbid_submission) require
          an explicit `goal_oracle` verification.
        - Read-only goals with zero mutations succeed when the desktop was actually observed.
        - General navigation/UI goals succeed when an independent OS foreground window/title
          transition occurred and matches a non-trivial keyword from the user's goal, with no
          trailing failed/unverified actions.
        """
        if goal_oracle is not None:
            try:
                return bool(goal_oracle())
            except Exception:
                return False

        if goal_spec.required_predicates:
            return False

        if goal_spec.read_only and issued_mutations == 0:
            return True

        if verified_actions < 1 or not actions_log:
            return False

        # Reject if the most recent mutating action was not verified
        last_rec = actions_log[-1]
        if last_rec.status != "verified":
            return False

        final_hwnd = int(self.controller._get_active_hwnd() or 0)
        final_title = (self.controller._get_window_title(final_hwnd) or "").strip() if final_hwnd else ""
        if not initial_hwnd or not final_hwnd:
            return False

        title_changed = bool(final_title and final_title.lower() != initial_title.strip().lower())
        hwnd_changed = final_hwnd != initial_hwnd
        if not (title_changed or hwnd_changed):
            return False

        goal_tokens = [
            tok
            for tok in re.findall(r"[a-z0-9]{4,}", goal_spec.goal_text.lower())
            if tok not in _GOAL_STOPWORDS
        ]
        if not goal_tokens:
            return False
        low_title = final_title.lower()
        return any(tok in low_title for tok in goal_tokens)

    def _run_with_route(
        self,
        *,
        route: RouteKind,
        model: str,
        goal: str,
        api_key: str,
        monitor: MonitorInfo,
        max_steps: int,
        allow_server_storage: bool,
        safety_mode: SafetyMode,
        speed_mode: Literal["turbo", "balanced", "precise"] = "turbo",
        action_speed: Literal["deliberate", "balanced", "fast"] | None = None,
        capture_scope: CaptureScope = "auto",
        memory_context: str = "",
        arbiter: InputArbiter | None = None,
        goal_oracle: Callable[[], bool] | None = None,
        visual_judge_fn: Callable[..., VisualGoalJudgment] | None = None,
        enable_visual_judge: bool = True,
        trace: RunTrace,
        owner_id: str,
        request_id: str,
        revision: int,
        deadline_monotonic: float,
        checkpoint: TaskCheckpoint | None,
        cancel_event: threading.Event | None,
        on_step: Callable[[dict[str, Any]], None] | None,
        on_confirm: Callable[[str, str, dict[str, Any]], bool] | None,
        get_steer_instruction: Callable[[], str | None] | None,
        max_initial_retries: int = 2,
    ) -> ComputerUseOutcome:
        """Execute a run on a single unified provider adapter with adaptive thinking, memory, & arbiter."""
        extra_secrets = (api_key,)
        if action_speed and hasattr(self.controller, "set_action_speed"):
            try:
                self.controller.set_action_speed(action_speed)
            except Exception:
                pass
        if arbiter is not None:
            arbiter.set_agent_active(True)
            if isinstance(self.controller, Win32Controller):
                arbiter.set_independent_mode(True)
        goal_spec = infer_goal_spec(goal)
        initial_hwnd = int(self.controller._get_active_hwnd() or 0)
        initial_title = (self.controller._get_window_title(initial_hwnd) or "") if initial_hwnd else ""

        base_thinking = (
            "medium"
            if speed_mode == "precise"
            else ("low" if speed_mode == "balanced" else "minimal")
        )
        active_thinking = base_thinking
        profile = ProviderProfile(
            model=model,
            system_instruction=COMPUTER_USE_SYSTEM_INSTRUCTION,
            thinking_level=base_thinking,
            temperature=0.1,
            environment="desktop",
            enable_prompt_injection_detection=True,
            named_image_refs=(route == "generate_ref"),
            allow_server_storage=allow_server_storage,
            media_resolution=("high" if speed_mode == "precise" else "medium"),
        )

        provider = create_provider(route, api_key=api_key)
        trace.set_route(model=model, mode=provider.route_name, api_version=provider.api_version)

        # Pillar 3: Active-Window Smart Crop (uses crisp 1:1 window capture when working in windowed apps)
        full_monitor_rect = RectPx(monitor.left, monitor.top, monitor.width, monitor.height)
        base_source_rect = compute_smart_window_rect(
            goal,
            self._get_window_rect(initial_hwnd),
            monitor,
            capture_scope=capture_scope,
        )
        active_source_rect = base_source_rect

        def capture_source_rgb() -> Image.Image:
            if active_source_rect == full_monitor_rect:
                return self.controller.screen.capture_rgb_image(monitor_index=monitor.index, max_width=1280)
            return self.controller.screen.capture_rect_rgb(active_source_rect, monitor=monitor, max_width=1280)
        zoom_active = False

        # Parallel Turn-0 capture + UIA inspection saves ~60-150ms immediately without risking UIA stalls
        pool = ThreadPoolExecutor(max_workers=2)
        try:
            cap_fut = pool.submit(self._capture_frame, monitor.index, crop_rect=active_source_rect, monitor=monitor)
            uia_fut = pool.submit(self._gather_ui_context_hint)
            raw_img, prev_rgb, img_w, img_h, cap_ms = cap_fut.result()
            try:
                ui_hint, ins_ms = uia_fut.result(timeout=1.5)
            except FuturesTimeoutError:
                with self._stats_lock:
                    self._stats["uia_hint_timeouts"] += 1
                logger.debug("computer_use_agent: turn-0 UIA hint timed out after 1.5s")
                ui_hint, ins_ms = f"Active window: {initial_title or 'Desktop'}", 1500.0
        except CaptureFenceError:
            trace.emit("terminal", turn=0, state="failed", stopped_reason="capture_unavailable", safe_message="Screen capture failed repeatedly; stopped safely.")
            return ComputerUseOutcome(
                run_id=trace.run_id,
                task_id=checkpoint.task_id if checkpoint else None,
                state="failed",
                summary="Screen capture failed repeatedly; stopped safely.",
                model=model,
                mode=provider.route_name,
                turns=0,
                proposed_calls=0,
                issued_mutations=0,
                verified_actions=0,
                model_attempts=0,
                stopped_reason="capture_unavailable",
                phase_timings_ms=dict(trace.phase_totals_ms),
                logging_healthy=trace.logging_healthy,
            )
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        last_frame_seq = int(getattr(self.controller.screen, "last_frame_seq", 0) or 0)
        last_frame_mono_us = int(getattr(self.controller.screen, "last_frame_mono_us", 0) or 0)
        if last_frame_mono_us <= 0:
            last_frame_mono_us = time.monotonic_ns() // 1000
        executed_call_ids: set[str] = set()
        active_directive_id = int(revision)
        trace.emit("capture", turn=0, duration_ms=cap_ms, image_width=img_w, image_height=img_h, jpeg_bytes=len(raw_img))
        trace.emit("inspect", turn=0, duration_ms=ins_ms)
        observed_hwnd = initial_hwnd

        checkpoint_note = ""
        if checkpoint and checkpoint.verified_facts:
            checkpoint_note = (
                f"\nContinuing task '{checkpoint.task_id}' (rev {checkpoint.revision}). "
                f"Already verified: {'; '.join(checkpoint.verified_facts[-5:])}. "
                "Do NOT repeat already completed actions."
            )

        memory_block = ""
        if memory_context and memory_context.strip():
            memory_block = f"\n<memory>\n{memory_context.strip()[:1200]}\n</memory>"

        crop_note = (
            f" [Cropped to active window {active_source_rect.width}x{active_source_rect.height}px — 0..999 maps onto this window]"
            if active_source_rect != full_monitor_rect
            else ""
        )
        initial_prompt = (
            f"Goal: {goal}{checkpoint_note}{memory_block}\n"
            f"Screen: monitor {monitor.index} ({monitor.width}x{monitor.height}, encoded {img_w}x{img_h}){crop_note}.\n"
            f"{ui_hint}\n"
            "Inspect the screenshot and execute the necessary GUI actions step-by-step."
        )

        actions_log: list[ActionRecord] = []
        stuck = StuckLoopDetector(max_unresolved_repeats=2)
        turns = 0
        proposed_calls = 0
        issued_mutations = 0
        verified_actions = 0
        model_attempts = 0
        last_verified: str | None = None
        last_effect: EffectStatus = "none"
        pending_action: str | None = None
        verification_evidence: str | None = None
        missing_steps_out: list[str] = []
        recovery_attempts = 0
        max_turns = min(30, max_steps + 5)

        def _finish(state, summary: str, stopped_reason: str | None = None, diagnostic=None, pending: str | None = None) -> ComputerUseOutcome:
            trace.emit(
                "terminal",
                turn=turns,
                state=state,
                stopped_reason=stopped_reason,
                effect=last_effect,
                http_status=diagnostic.http_status if diagnostic else None,
                provider_status=diagnostic.provider_status if diagnostic else None,
                error_code=diagnostic.error_code if diagnostic else None,
                field_path=diagnostic.field_path if diagnostic else None,
                retry_after_ms=diagnostic.retry_after_ms if diagnostic else None,
                request_id_from_provider=diagnostic.request_id_from_provider if diagnostic else None,
                safe_message=diagnostic.safe_message if diagnostic else summary,
            )
            return ComputerUseOutcome(
                run_id=trace.run_id,
                task_id=checkpoint.task_id if checkpoint else None,
                state=state,
                summary=summary,
                model=model,
                mode=provider.route_name,
                turns=turns,
                proposed_calls=proposed_calls,
                issued_mutations=issued_mutations,
                verified_actions=verified_actions,
                model_attempts=model_attempts,
                effect=last_effect,
                last_verified=last_verified,
                pending_action=pending,
                stopped_reason=stopped_reason,
                diagnostic=diagnostic,
                actions=actions_log,
                phase_timings_ms=dict(trace.phase_totals_ms),
                logging_healthy=trace.logging_healthy,
                verification_evidence=verification_evidence,
                missing_steps=list(missing_steps_out),
                recovery_attempts=recovery_attempts,
            )

        def _call_interruptible(fn: Callable[[], Any]) -> Any:
            """Execute a blocking provider HTTP call on a daemon thread so cancel_event aborts within <=40ms."""
            if cancel_event is None and not self.controller._abort_event.is_set():
                return fn()
            box: dict[str, Any] = {}
            done = threading.Event()

            def _worker() -> None:
                try:
                    box["value"] = fn()
                except BaseException as exc:
                    box["error"] = exc
                finally:
                    done.set()

            t = threading.Thread(target=_worker, name="cu-http-predict", daemon=True)
            t.start()
            next_sample = time.monotonic()
            while not done.wait(timeout=0.04):
                if self.controller._abort_event.is_set() or (cancel_event and cancel_event.is_set()):
                    try:
                        provider.close()
                    except Exception:
                        pass
                    raise ProviderCallFailed(
                        ProviderDiagnostic(
                            stage="predict",
                            error_code="cancelled",
                            safe_message="Cancelled while awaiting provider prediction.",
                        ),
                        attempts=1,
                    )
                # Maintain a fresh local observation while waiting for model output.
                # Only the selected monitor is sampled; no extra screen images are
                # sent to the provider or persisted during inference.
                if isinstance(self.controller, Win32Controller) and time.monotonic() >= next_sample:
                    try:
                        samples["image"] = capture_source_rgb()
                        samples["rect"] = active_source_rect
                        samples["hwnd"] = self.controller._get_active_hwnd()
                        samples["time"] = time.monotonic()
                    except Exception:
                        samples.clear()
                    next_sample = time.monotonic() + 0.12
            if "error" in box:
                raise box["error"]
            return box["value"]

        samples: dict[str, Any] = {}
        try:
            current_turn = None
            pending_results: list[ProviderResult] = []
            chain_turns = 0
            last_input_tokens = 0
            last_cap_ms = cap_ms
            last_inj_ms = 0.0

            for turn_num in range(1, max_turns + 1):
                if self.controller._abort_event.is_set() or (cancel_event and cancel_event.is_set()):
                    return _finish("cancelled", "Computer Use cancelled by user.", stopped_reason="cancelled", pending=pending_action)
                if time.monotonic() >= deadline_monotonic:
                    return _finish("timed_out", "Run exceeded its wall-clock deadline.", stopped_reason="deadline_exceeded", pending=pending_action)

                # v0.7.0 Cache-Preserving History Window: keep Gemini's implicit KV prompt cache warm
                # up to 10 turns or 20,000 input tokens before rolling over to a fresh checkpoint chain.
                if (
                    current_turn is not None
                    and (chain_turns >= 10 or last_input_tokens >= 20_000)
                    and route in ("generate", "generate_ref", "vision")
                    and pending_results
                ):
                    provider.close()
                    provider = create_provider(route, api_key=api_key)
                    current_turn = None
                    chain_turns = 0
                    last_input_tokens = 0
                    done_steps = "; ".join(
                        f"{a.action}({a.intent})" for a in actions_log[-6:] if a.status == "verified"
                    )
                    ui_hint_now, _ = self._gather_ui_context_hint()
                    initial_prompt = (
                        f"User goal: {goal}{memory_block}\n"
                        f"Completed steps so far: {done_steps or 'none'}.\n"
                        "Continue from the current screenshot below without repeating completed actions.\n"
                        f"{ui_hint_now}"
                    )
                    pending_results = []

                turns = turn_num
                self._emit_step(
                    on_step,
                    {
                        "run_id": trace.run_id,
                        "step": issued_mutations + 1,
                        "turn": turn_num,
                        "max_steps": max_steps,
                        "phase": "thinking",
                        "model": model,
                        "mode": provider.route_name,
                        "intent": f"Analyzing screen (turn {turn_num})…",
                    },
                )

                rem_s = max(3.0, deadline_monotonic - time.monotonic())
                trace.emit("request_start", turn=turn_num, attempt=model_attempts + 1)

                def _predict_call():
                    if current_turn is None:
                        return _call_interruptible(
                            lambda: provider.start(goal=initial_prompt, jpeg_bytes=raw_img, profile=profile, deadline_s=rem_s)
                        )
                    return _call_interruptible(
                        lambda: provider.advance(turn=current_turn, ordered_results=pending_results, deadline_s=rem_s)
                    )

                try:
                    turn_retries = max_initial_retries if (turn_num == 1 and issued_mutations == 0) else 2
                    current_turn, used_attempts = call_with_bounded_retry(
                        _predict_call,
                        stage="predict",
                        deadline_monotonic=deadline_monotonic,
                        cancel_event=cancel_event,
                        extra_secrets=extra_secrets,
                        model=model,
                        max_retries=turn_retries,
                        on_retry=lambda att, delay, d: trace.emit(
                            "retry", turn=turn_num, attempt=att, retry_after_ms=int(delay * 1000), error_code=d.error_code
                        ),
                    )
                    model_attempts += used_attempts
                    chain_turns += 1
                except ProviderCallFailed as exc:
                    model_attempts += exc.attempts
                    diag = exc.diagnostic
                    trace.emit(
                        "response",
                        turn=turn_num,
                        attempt=model_attempts,
                        http_status=diag.http_status,
                        provider_status=diag.provider_status,
                        error_code=diag.error_code,
                        field_path=diag.field_path,
                        quota_bucket=diag.quota_bucket,
                        retry_after_ms=diag.retry_after_ms,
                        request_id_from_provider=diag.request_id_from_provider,
                        safe_message=diag.safe_message,
                    )
                    if diag.error_code == "cancelled":
                        return _finish("cancelled", "Computer Use cancelled by user.", stopped_reason="cancelled", pending=pending_action)
                    # Before ANY desktop mutation has occurred, safely cascade to the next healthy Gemini
                    # model/route on 404 model_unavailable, 5xx outages (500/503), timeouts, or rate/quota limits.
                    if issued_mutations == 0 and diag.error_code in (
                        "model_unavailable",
                        "provider_5xx",
                        "timeout",
                        "rate_limited",
                        "quota_exhausted",
                    ):
                        raise _RouteUnavailableError(diag.safe_message, diagnostic=diag) from exc
                    prefix = (
                        f"Stopped after {issued_mutations} issued action(s): "
                        if issued_mutations > 0
                        else "Prediction failed before any action: "
                    )
                    return _finish("failed", f"{prefix}{diag.safe_message}", stopped_reason=diag.error_code, diagnostic=diag)

                if current_turn.usage.input_tokens:
                    last_input_tokens = int(current_turn.usage.input_tokens)
                trace.emit(
                    "response",
                    turn=turn_num,
                    attempt=model_attempts,
                    duration_ms=current_turn.duration_ms,
                    http_status=200,
                    input_tokens=current_turn.usage.input_tokens,
                    cached_tokens=current_turn.usage.cached_tokens,
                    output_tokens=current_turn.usage.output_tokens,
                    thinking_tokens=current_turn.usage.thinking_tokens,
                    thinking_level=active_thinking,
                    inference_ms=current_turn.duration_ms,
                    capture_ms=last_cap_ms,
                    inject_ms=last_inj_ms,
                )
                self._emit_step(
                    on_step,
                    {
                        "run_id": trace.run_id,
                        "step": issued_mutations + 1,
                        "turn": turn_num,
                        "max_steps": max_steps,
                        "phase": "telemetry",
                        "model": model,
                        "mode": provider.route_name,
                        "thinking_level": active_thinking,
                        "input_tokens": current_turn.usage.input_tokens,
                        "cached_tokens": current_turn.usage.cached_tokens,
                        "output_tokens": current_turn.usage.output_tokens,
                        "thinking_tokens": current_turn.usage.thinking_tokens,
                        "inference_ms": current_turn.duration_ms,
                        "capture_ms": last_cap_ms,
                        "inject_ms": last_inj_ms,
                        "intent": f"Turn {turn_num} · {round(current_turn.duration_ms)}ms",
                    },
                )

                if current_turn.status in ("blocked", "failed", "incomplete", "budget_exceeded", "cancelled"):
                    st = "blocked" if current_turn.status == "blocked" else ("cancelled" if current_turn.status == "cancelled" else ("partial" if issued_mutations > 0 else "failed"))
                    msg = (current_turn.diagnostic.safe_message if current_turn.diagnostic else None) or current_turn.public_text or f"Provider ended with '{current_turn.status}'."
                    stop_reason = (
                        current_turn.diagnostic.error_code
                        if current_turn.diagnostic
                        else ("truncated_output" if (current_turn.finish_reason or "").upper() == "MAX_TOKENS" else current_turn.status)
                    )
                    return _finish(st, msg, stopped_reason=stop_reason, diagnostic=current_turn.diagnostic)

                calls = current_turn.calls
                if len(calls) > 4:
                    return _finish("partial" if issued_mutations else "failed", "Provider returned too many actions in one turn.", stopped_reason="action_budget")
                trace.emit("decision", turn=turn_num, call_index=len(calls))

                if not calls:
                    has_indep = self._evaluate_independent_evidence(
                        goal_spec=goal_spec,
                        initial_hwnd=initial_hwnd,
                        initial_title=initial_title,
                        verified_actions=verified_actions,
                        issued_mutations=issued_mutations,
                        actions_log=actions_log,
                        goal_oracle=goal_oracle,
                    )
                    state, reason, summary = evaluate_no_call_outcome(
                        public_text=current_turn.public_text,
                        verified_actions=verified_actions,
                        issued_mutations=issued_mutations,
                        finish_reason=current_turn.finish_reason,
                        has_independent_evidence=has_indep,
                    )
                    should_run_visual_judge = (
                        (
                            visual_judge_fn is not None
                            or (
                                enable_visual_judge
                                and isinstance(self.controller, Win32Controller)
                                and not os.environ.get("PYTEST_CURRENT_TEST")
                            )
                        )
                        and goal_oracle is None
                        and not goal_spec.read_only
                        and not goal_spec.required_predicates
                        and state not in ("needs_user", "blocked", "cancelled")
                        and issued_mutations > 0
                    )
                    if should_run_visual_judge:
                        if on_step:
                            on_step(
                                {
                                    "run_id": trace.run_id,
                                    "step": issued_mutations,
                                    "turn": turn_num,
                                    "max_steps": max_steps,
                                    "phase": "verifying",
                                    "model": model,
                                    "mode": provider.route_name,
                                    "intent": "Verifying final screen against goal…",
                                }
                            )
                        try:
                            v_img, _v_rgb, _vw, _vh, _vms = self._capture_frame(
                                monitor.index,
                                crop_rect=full_monitor_rect,
                                monitor=monitor,
                            )
                        except Exception:
                            v_img = raw_img
                        v_hwnd = int(self.controller._get_active_hwnd() or 0)
                        v_title = (self.controller._get_window_title(v_hwnd) or "") if v_hwnd else ""
                        v_proc = self._get_process_name_for_hwnd(v_hwnd) if hasattr(self, "_get_process_name_for_hwnd") else ""
                        act_brief = "; ".join(f"{a.action}({a.status})" for a in actions_log[-6:])
                        judge_callable = visual_judge_fn or verify_goal_with_visual_judge
                        judgment = judge_callable(
                            goal=goal,
                            api_key=api_key,
                            screenshot_png=v_img,
                            active_window_title=v_title,
                            active_process=v_proc,
                            actions_summary=act_brief,
                            ui_context=ui_hint[:600],
                            extra_secrets=extra_secrets,
                        )
                        verification_evidence = judgment.observed_evidence or summary
                        missing_steps_out = list(judgment.missing_steps)
                        if judgment.satisfied and judgment.confidence >= 0.72 and not judgment.contradictions:
                            state = "succeeded"
                            reason = None
                            summary = judgment.observed_evidence or summary
                            return _finish(state, summary, stopped_reason=reason)
                        # Not satisfied: attempt at most 1 safe recovery retry for non-destructive goals
                        can_retry_safely = (
                            recovery_attempts < 1
                            and not is_destructive_or_submit_goal(goal, act_brief)
                            and issued_mutations < max_steps
                            and turn_num < max_turns
                            and time.monotonic() < deadline_monotonic - 5.0
                        )
                        if can_retry_safely:
                            recovery_attempts += 1
                            if on_step:
                                on_step(
                                    {
                                        "run_id": trace.run_id,
                                        "step": issued_mutations + 1,
                                        "turn": turn_num,
                                        "max_steps": max_steps,
                                        "phase": "recovering",
                                        "model": model,
                                        "mode": provider.route_name,
                                        "intent": "Verification found missing steps — attempting 1 safe recovery…",
                                    }
                                )
                            miss_txt = "; ".join(judgment.missing_steps) or "Finish the remaining steps visible on screen."
                            initial_prompt = (
                                f"Goal: {goal}{memory_block}\n"
                                f"RECOVERY ATTEMPT 1/1: An independent verifier inspected the screen and confirmed the goal is NOT finished yet.\n"
                                f"Observed on screen: {judgment.observed_evidence}\n"
                                f"Missing steps to complete now: {miss_txt}\n"
                                f"Screen: monitor {monitor.index} ({monitor.width}x{monitor.height}).\n"
                                "Complete ONLY the missing steps and stop once visibly confirmed."
                            )
                            raw_img = v_img
                            active_source_rect = full_monitor_rect
                            current_turn = None
                            pending_results = []
                            continue
                        fail_state = "partial" if issued_mutations > 0 else "failed"
                        miss_note = f" Missing: {'; '.join(judgment.missing_steps)}." if judgment.missing_steps else ""
                        contra_note = f" Contradiction: {'; '.join(judgment.contradictions)}." if judgment.contradictions else ""
                        honest_summary = (
                            f"Goal not verified complete. Observed: {judgment.observed_evidence or 'no confirmation visible'}."
                            f"{miss_note}{contra_note}"
                        )
                        return _finish(fail_state, honest_summary, stopped_reason="goal_verification_failed")
                    return _finish(state, summary, stopped_reason=reason)

                if issued_mutations >= max_steps:
                    return _finish("partial", f"Reached mutation budget ({max_steps} actions); goal not confirmed complete.", stopped_reason="max_steps_reached", pending=calls[0].name)

                pending_results = []
                batch_start_hwnd = observed_hwnd
                batch_aborted_stale = False
                for c_idx, call in enumerate(calls):
                    if issued_mutations >= max_steps:
                        return _finish("partial", "Mutation budget reached.", stopped_reason="max_steps_reached")
                    proposed_calls += 1
                    fn_name = call.name
                    fn_args = dict(call.args or {})
                    intent = scrub_sensitive_text(str(fn_args.get("intent") or fn_name), max_len=100)
                    action_id = f"a_{turn_num}_{c_idx}_{uuid.uuid4().hex[:6]}"
                    pending_action = f"{fn_name}: {intent}"

                    if self.controller._abort_event.is_set() or (cancel_event and cancel_event.is_set()):
                        return _finish("cancelled", "Computer Use cancelled by user.", stopped_reason="cancelled", pending=pending_action)

                    # Idempotent command-ID deduplication (Skydive protocol contract)
                    if call.provider_id and call.provider_id in executed_call_ids:
                        pending_results.append(
                            ProviderResult(
                                ordinal=c_idx,
                                provider_id=call.provider_id,
                                name=fn_name,
                                status="skipped_duplicate",
                                effect="none",
                                observed={
                                    "status": "skipped_duplicate",
                                    "reason": "duplicate_command_id",
                                    "provider_id": call.provider_id,
                                    "directive_id": active_directive_id,
                                },
                                post_jpeg=raw_img,
                                approved_for_this_call=False,
                                evidence_id=None,
                            )
                        )
                        continue

                    # v1.0.0 Skydive Human-Input Priority: yield immediately when the physical user moves mouse or types!
                    if arbiter is not None and arbiter.is_preempted and not isinstance(self.controller, Win32Controller):
                        if hasattr(self.controller, "input_guard") and self.controller.input_guard is not None:
                            self.controller.input_guard.release_all_owned()
                        if on_step:
                            st_pre = arbiter.get_state()
                            on_step(
                                {
                                    "run_id": trace.run_id,
                                    "step": issued_mutations + 1,
                                    "turn": turn_num,
                                    "max_steps": max_steps,
                                    "phase": "preempted",
                                    "intent": (
                                        "Paused — you typed. Say Resume or Cancel."
                                        if st_pre.requires_explicit_resume
                                        else "Paused — you took control. Wait 2s or say Resume."
                                    ),
                                    "model": model,
                                    "mode": provider.route_name,
                                }
                            )
                        wait_status = arbiter.wait_if_preempted(cancel_event=cancel_event, max_wait_s=60.0)
                        if (
                            wait_status == "cancelled"
                            or self.controller._abort_event.is_set()
                            or (cancel_event and cancel_event.is_set())
                        ):
                            return _finish("cancelled", "Computer Use cancelled by user.", stopped_reason="cancelled", pending=pending_action)
                        if wait_status == "timed_out":
                            return _finish(
                                "partial",
                                "Paused while you held physical control. Ask me to continue when ready.",
                                stopped_reason="user_preempted",
                                pending=pending_action,
                            )
                        # User yielded control back — enforce fresh-picture fence strictly newer than user input!
                        if on_step:
                            on_step(
                                {
                                    "run_id": trace.run_id,
                                    "step": issued_mutations + 1,
                                    "turn": turn_num,
                                    "max_steps": max_steps,
                                    "phase": "observing",
                                    "intent": "Waiting for a fresh picture after user input",
                                    "model": model,
                                    "mode": provider.route_name,
                                }
                            )
                        min_us = int(getattr(arbiter, "last_physical_input_mono_us", 0) or 0)
                        try:
                            if hasattr(self.controller.screen, "wait_for_fresh_frame_after") and not type(getattr(self.controller.screen, "wait_for_fresh_frame_after")).__module__.startswith("unittest.mock"):
                                raw_img, prev_rgb, img_w, img_h, last_cap_ms, last_frame_seq, last_frame_mono_us = (
                                    self.controller.screen.wait_for_fresh_frame_after(
                                        min_us,
                                        monitor_index=monitor.index,
                                        crop_rect=active_source_rect,
                                        monitor=monitor,
                                    )
                                )
                            else:
                                raw_img, prev_rgb, img_w, img_h, last_cap_ms = self._capture_frame(monitor.index, crop_rect=active_source_rect, monitor=monitor)
                                last_frame_seq += 1
                                last_frame_mono_us = max(min_us + 1, time.monotonic_ns() // 1000)
                        except CaptureFenceError:
                            return _finish("failed", "Screen capture failed repeatedly; stopped safely.", stopped_reason="capture_unavailable", pending=pending_action)
                        observed_hwnd = self.controller._get_active_hwnd()
                        batch_aborted_stale = True
                        pending_results.append(
                            ProviderResult(
                                ordinal=c_idx,
                                provider_id=call.provider_id,
                                name=fn_name,
                                status="skipped_stale",
                                effect="none",
                                observed={
                                    "status": "skipped_stale",
                                    "reason": "user_took_control_then_resumed",
                                    "frame_seq": last_frame_seq,
                                    "frame_mono_us": last_frame_mono_us,
                                },
                                post_jpeg=raw_img,
                                approved_for_this_call=False,
                                evidence_id=None,
                            )
                        )
                        continue

                    # Directive-ID mid-run steering: invalidate stale remaining queued calls without aborting warm KV cache!
                    steer_note = get_steer_instruction() if get_steer_instruction else None
                    if steer_note:
                        active_directive_id += 1
                        batch_aborted_stale = True
                        try:
                            raw_img, prev_rgb, img_w, img_h, last_cap_ms = self._capture_frame(monitor.index, crop_rect=active_source_rect, monitor=monitor)
                            last_frame_seq = int(getattr(self.controller.screen, "last_frame_seq", last_frame_seq + 1) or (last_frame_seq + 1))
                            last_frame_mono_us = int(getattr(self.controller.screen, "last_frame_mono_us", 0) or (time.monotonic_ns() // 1000))
                        except CaptureFenceError:
                            return _finish("failed", "Screen capture failed repeatedly; stopped safely.", stopped_reason="capture_unavailable", pending=pending_action)
                        pending_results.append(
                            ProviderResult(
                                ordinal=c_idx,
                                provider_id=call.provider_id,
                                name=fn_name,
                                status="skipped_stale",
                                effect="none",
                                observed={
                                    "status": "skipped_stale",
                                    "reason": "directive_superseded",
                                    "directive_id": active_directive_id,
                                    "user_steering_update": steer_note,
                                    "frame_seq": last_frame_seq,
                                    "frame_mono_us": last_frame_mono_us,
                                },
                                post_jpeg=raw_img,
                                approved_for_this_call=False,
                                evidence_id=None,
                            )
                        )
                        continue

                    # v0.7.0 Mid-batch stop-on-change guard: if active window shifted unexpectedly after
                    # an earlier action in this batch (or directive superseded), skip remaining stale calls!
                    if c_idx > 0:
                        cur_hwnd_check = self.controller._get_active_hwnd()
                        if batch_aborted_stale or (
                            batch_start_hwnd
                            and cur_hwnd_check
                            and cur_hwnd_check != batch_start_hwnd
                        ):
                            batch_aborted_stale = True
                            pending_results.append(
                                ProviderResult(
                                    ordinal=c_idx,
                                    provider_id=call.provider_id,
                                    name=fn_name,
                                    status="skipped_stale",
                                    effect="none",
                                    observed={
                                        "status": "skipped_stale",
                                        "reason": "directive_superseded" if active_directive_id > revision else "active_window_changed_mid_batch",
                                        "directive_id": active_directive_id,
                                    },
                                    post_jpeg=raw_img,
                                    approved_for_this_call=False,
                                    evidence_id=None,
                                )
                            )
                            continue

                    # Phase 1: Unified backend policy check BEFORE EVERY EFFECT!
                    active_hwnd = self.controller._get_active_hwnd()
                    active_title_before = self.controller._get_window_title(active_hwnd) if active_hwnd else ""
                    active_proc = self._get_process_name_for_hwnd(active_hwnd) if active_hwnd else ""

                    policy_intent = intent
                    uia_target_name: str | None = None
                    if isinstance(self.controller, Win32Controller):
                        try:
                            candidate = validate_desktop_action(fn_name, fn_args, active_source_rect)
                            if candidate.pixel_x is not None and candidate.pixel_y is not None and candidate.kind in ("click", "type"):
                                target = self.controller.uia.element_from_point(candidate.pixel_x, candidate.pixel_y, monitor)
                                if target and target.get("name"):
                                    uia_target_name = scrub_sensitive_text(str(target["name"]), max_len=120)
                                    policy_intent = f"{intent} · target: {target['name']}"
                        except Exception:
                            pass

                    pol = evaluate_policy(
                        fn_name,
                        fn_args,
                        safety_mode=safety_mode,
                        active_process=active_proc,
                        intent=policy_intent,
                        provider_safety_decision=call.safety_decision,
                    )
                    if pol.action == "block":
                        trace.emit("approval", turn=turn_num, call_index=c_idx, action_id=action_id, state="blocked", error_code=pol.reason_code)
                        return _finish("blocked", pol.explanation, stopped_reason=pol.reason_code, pending=pending_action)

                    approved_for_call = False
                    if pol.action == "confirm":
                        if on_step:
                            on_step(
                                {
                                    "run_id": trace.run_id,
                                    "step": issued_mutations + 1,
                                    "turn": turn_num,
                                    "max_steps": max_steps,
                                    "phase": "confirm",
                                    "action": fn_name,
                                    "intent": pol.explanation,
                                    "model": model,
                                }
                            )
                        approved = bool(on_confirm(pol.explanation, fn_name, fn_args)) if on_confirm else False
                        trace.emit("approval", turn=turn_num, call_index=c_idx, action_id=action_id, state="approved" if approved else "denied")
                        if not approved:
                            return _finish("denied", f"Stopped: confirmation declined ({pol.explanation}).", stopped_reason="user_denied", pending=pending_action)
                        approved_for_call = True

                    # A confirmation or intervening physical input may have changed the UI while the
                    # action was pending. Refresh before effect and require the original target to persist.
                    if isinstance(self.controller, Win32Controller):
                        capture_started = time.perf_counter()
                        sample_time = float(samples.get("time", 0))
                        can_reuse = (not approved_for_call and c_idx == 0 and time.monotonic() - sample_time <= 0.08
                                     and samples.get("rect") == active_source_rect
                                     and samples.get("hwnd") == self.controller._get_active_hwnd()
                                     and not (arbiter is not None and arbiter.is_preempted))
                        fresh_rgb = samples["image"] if can_reuse else capture_source_rgb()
                        samples.clear()
                        roi = self._action_roi(fn_name, fn_args, monitor, prev_rgb, source_rect=active_source_rect) if prev_rgb is not None else None
                        target_changed = bool((roi is None or active_source_rect != full_monitor_rect) and self.controller._get_active_hwnd() != batch_start_hwnd)
                        if prev_rgb is None or fresh_rgb is None or prev_rgb.size != fresh_rgb.size:
                            target_changed = True
                        else:
                            check_rect = roi or RectPx(0, 0, prev_rgb.width, prev_rgb.height)
                            target_changed = target_changed or verify_roi_change(
                                prev_rgb, fresh_rgb, check_rect, min_changed_ratio=0.02,
                                mask_rects=(RectPx(0, 0, prev_rgb.width, min(68, prev_rgb.height)),) if roi is None and active_source_rect == full_monitor_rect else (),
                            ).changed
                        if target_changed:
                            if active_source_rect != full_monitor_rect and self.controller._get_active_hwnd() != batch_start_hwnd:
                                active_source_rect = full_monitor_rect
                                base_source_rect = full_monitor_rect
                                zoom_active = False
                                fresh_rgb = capture_source_rgb()
                            buf = io.BytesIO()
                            fresh_rgb.save(buf, format="PNG", compress_level=1)
                            raw_img, prev_rgb, img_w, img_h = buf.getvalue(), fresh_rgb, fresh_rgb.width, fresh_rgb.height
                            observed_hwnd = self.controller._get_active_hwnd()
                            last_cap_ms = round((time.perf_counter() - capture_started) * 1000, 2)
                            batch_aborted_stale = True
                            pending_results.append(ProviderResult(
                                ordinal=c_idx, provider_id=call.provider_id, name=fn_name,
                                status="skipped_stale", effect="none", observed={"status": "skipped_stale", "reason": "target_changed_while_pending", "viewport_note": f"Coordinates now map to the current {active_source_rect.width}x{active_source_rect.height} physical viewport."},
                                post_jpeg=raw_img, approved_for_this_call=False, evidence_id=None,
                            ))
                            continue
                        # Use the fresh pixel observation as the independent before-state without encoding twice.
                        prev_rgb = fresh_rgb

                    # Persist action in SQLite ledger BEFORE injection!
                    if self.ledger:
                        self.ledger.record_action_prepared(
                            owner_id=owner_id,
                            request_id=request_id,
                            revision=revision,
                            turn=turn_num,
                            ordinal=c_idx,
                            provider_call_id=call.provider_id,
                            action_kind=fn_name,
                            target_fingerprint=f"hwnd:{active_hwnd}:{active_proc}",
                        )

                    if on_step:
                        on_step(
                            {
                                "run_id": trace.run_id,
                                "step": issued_mutations + 1,
                                "turn": turn_num,
                                "max_steps": max_steps,
                                "phase": "acting",
                                "action": fn_name,
                                "intent": intent[:72],
                                "model": model,
                                "mode": provider.route_name,
                            }
                        )

                    inj_t0 = time.perf_counter()
                    act_start_mono_us = time.monotonic_ns() // 1000
                    before_bytes = raw_img
                    before_rgb = prev_rgb
                    if call.provider_id:
                        executed_call_ids.add(call.provider_id)
                    try:
                        act_status, act_effect, action_res, settle_sec = self._execute_action(
                            fn_name,
                            fn_args,
                            monitor,
                            cancel_event,
                            arbiter=arbiter,
                            source_rect=active_source_rect,
                        )
                    except ElevatedWindowBlockedError:
                        return _finish(
                            "needs_user",
                            "An elevated (Administrator) window blocked input. Interact with it directly or switch to another window.",
                            stopped_reason="elevated_window_blocked",
                            pending=pending_action,
                        )
                    except Exception as exc:
                        diag = extract_provider_diagnostic(exc, stage="execute", extra_secrets=extra_secrets)
                        if str(exc) == "Paused before physical pointer input.":
                            act_status, act_effect = "skipped_stale", "none"
                            action_res = {"status": "physical_input_busy"}
                            settle_sec = 0.0
                        else:
                            act_status = "error"
                            act_effect = "unknown"
                            action_res = {"status": "error", "error": diag.safe_message}
                            settle_sec = 0.10
                    act_finish_mono_us = time.monotonic_ns() // 1000
                    held_mods: list[str] = []
                    ig = getattr(self.controller, "input_guard", None)
                    if ig is not None and callable(getattr(ig, "get_held_modifiers", None)):
                        try:
                            held_mods = list(ig.get_held_modifiers())
                        except Exception:
                            held_mods = []
                    action_res["started_mono_us"] = act_start_mono_us
                    action_res["finished_mono_us"] = act_finish_mono_us
                    action_res["frame_seq"] = last_frame_seq
                    action_res["frame_mono_us"] = last_frame_mono_us
                    action_res["directive_id"] = active_directive_id
                    action_res["held_modifiers"] = held_mods
                    if action_res.get("status") == "physical_input_busy" and arbiter is not None:
                        if on_step:
                            on_step({"run_id": trace.run_id, "step": issued_mutations + 1,
                                     "turn": turn_num, "max_steps": max_steps, "phase": "preempted",
                                     "intent": "Waiting briefly for your physical input to become idle.", "model": model})
                        wait_status = arbiter.wait_if_preempted(
                            cancel_event=cancel_event, max_wait_s=min(60.0, max(0.1, deadline_monotonic - time.monotonic())),
                        )
                        if wait_status == "cancelled" or self.controller._abort_event.is_set():
                            return _finish("cancelled", "Computer Use cancelled by user.", stopped_reason="cancelled")
                        if wait_status == "timed_out":
                            return _finish("partial", "Physical input still busy; resume when ready.", stopped_reason="user_preempted")
                        # Re-observe with fresh-frame fence rather than executing a stale click after handoff.
                        if on_step:
                            on_step({"run_id": trace.run_id, "step": issued_mutations + 1,
                                     "turn": turn_num, "max_steps": max_steps, "phase": "observing",
                                     "intent": "Waiting for a fresh picture after user input", "model": model})
                        min_us = int(getattr(arbiter, "last_physical_input_mono_us", 0) or 0)
                        try:
                            if hasattr(self.controller.screen, "wait_for_fresh_frame_after") and not type(getattr(self.controller.screen, "wait_for_fresh_frame_after")).__module__.startswith("unittest.mock"):
                                raw_img, prev_rgb, img_w, img_h, last_cap_ms, last_frame_seq, last_frame_mono_us = (
                                    self.controller.screen.wait_for_fresh_frame_after(
                                        min_us,
                                        monitor_index=monitor.index,
                                        crop_rect=active_source_rect,
                                        monitor=monitor,
                                    )
                                )
                            else:
                                raw_img, prev_rgb, img_w, img_h, last_cap_ms = self._capture_frame(monitor.index, crop_rect=active_source_rect, monitor=monitor)
                                last_frame_seq += 1
                                last_frame_mono_us = max(min_us + 1, time.monotonic_ns() // 1000)
                        except CaptureFenceError:
                            return _finish("failed", "Screen capture failed repeatedly; stopped safely.", stopped_reason="capture_unavailable")
                        arbiter.set_independent_mode(True)
                        batch_aborted_stale = True
                        action_res["reason"] = "human_input_yielded_reobserve"
                        action_res["frame_seq"] = last_frame_seq
                        action_res["frame_mono_us"] = last_frame_mono_us
                    inj_ms = round((time.perf_counter() - inj_t0) * 1000.0, 2)
                    last_inj_ms = inj_ms

                    is_mut = (act_status in ("issued", "verified") or act_effect == "unknown") and fn_name.lower() not in ("wait", "pause", "wait_5_seconds", "take_screenshot", "move", "hover_at", "mouse_move")
                    if is_mut:
                        issued_mutations += 1
                    if self.ledger:
                        self.ledger.update_action_status(
                            owner_id=owner_id,
                            request_id=request_id,
                            revision=revision,
                            turn=turn_num,
                            ordinal=c_idx,
                            status="possibly_issued" if act_status == "issued" or act_effect == "unknown" else ("verified" if act_status == "verified" else "failed"),
                        )

                    trace.emit("inject", turn=turn_num, call_index=c_idx, action_id=action_id, action=fn_name, action_status=act_status, effect=act_effect, duration_ms=inj_ms)

                    # v0.7.0 Event-driven fast settle (exits early at ~50-95ms once UI stabilizes)
                    try:
                        if active_source_rect == full_monitor_rect and speed_mode == "turbo" and settle_sec > 0.05 and c_idx == len(calls) - 1:
                            raw_img, prev_rgb, img_w, img_h, cap_ms = self._wait_for_ui_settle(
                                before_rgb, monitor.index, settle_sec, cancel_event
                            )
                            if self.controller._abort_event.is_set() or (cancel_event and cancel_event.is_set()):
                                return _finish("cancelled", "Computer Use cancelled by user.", stopped_reason="cancelled", pending=pending_action)
                        else:
                            if not self._interruptible_sleep(min(settle_sec, 0.08) if (speed_mode == "turbo" and c_idx + 1 < len(calls)) else settle_sec, cancel_event):
                                return _finish("cancelled", "Computer Use cancelled by user.", stopped_reason="cancelled", pending=pending_action)
                            raw_img, prev_rgb, img_w, img_h, cap_ms = self._capture_frame(
                                monitor.index, crop_rect=active_source_rect, monitor=monitor
                            )
                    except CaptureFenceError:
                        return _finish("failed", "Screen capture failed repeatedly; stopped safely.", stopped_reason="capture_unavailable", pending=pending_action)
                    last_frame_seq = int(getattr(self.controller.screen, "last_frame_seq", last_frame_seq + 1) or (last_frame_seq + 1))
                    last_frame_mono_us = int(getattr(self.controller.screen, "last_frame_mono_us", 0) or (time.monotonic_ns() // 1000))
                    last_cap_ms = cap_ms
                    trace.emit("capture", turn=turn_num, call_index=c_idx, action_id=action_id, duration_ms=cap_ms, image_width=img_w, image_height=img_h, jpeg_bytes=len(raw_img))
                    after_hwnd = self.controller._get_active_hwnd()
                    observed_hwnd = after_hwnd
                    active_title = self.controller._get_window_title(after_hwnd) or "Desktop"
                    action_res["active_window"] = active_title

                    roi_fp = "raw"
                    made_progress = False
                    evidence: str | None = None
                    target_roi = None
                    if before_rgb is not None and prev_rgb is not None and before_rgb.size == prev_rgb.size:
                        target_roi = self._action_roi(fn_name, fn_args, monitor, prev_rgb, source_rect=active_source_rect)
                        full_roi = target_roi or RectPx(0, 0, prev_rgb.width, prev_rgb.height)
                        # Mask top floating pill band (0..64px) so Pill progress text never counts as screen progress!
                        pill_mask = (RectPx(0, 0, prev_rgb.width, min(68, prev_rgb.height)),) if active_source_rect.top == monitor.top else ()
                        diff = verify_roi_change(before_rgb, prev_rgb, full_roi, mask_rects=pill_mask, min_changed_ratio=0.01 if target_roi else 0.002)
                        roi_fp = diff.roi_fingerprint
                        made_progress = diff.changed
                    else:
                        made_progress = (raw_img != before_bytes)
                        roi_fp = compute_roi_fingerprint(prev_rgb, RectPx(0, 0, prev_rgb.width, prev_rgb.height)) if prev_rgb else str(len(raw_img))

                    if act_status == "issued":
                        window_transition = bool(active_hwnd and after_hwnd and (after_hwnd != active_hwnd or active_title != active_title_before))
                        if (made_progress and target_roi is not None) or window_transition:
                            act_status = "verified"
                            act_effect = "verified"
                            evidence = "window_transition" if window_transition else "target_roi_changed"
                            made_progress = True
                        else:
                            act_status = "unverified"
                            act_effect = "issued"
                            evidence = "no_visual_delta"
                    elif act_status == "verified":
                        made_progress = True
                        evidence = "completed_locally"

                    # Pillar 3: Auto-widen on foreground window switch, or 2x Click Zoom on unverified click!
                    hwnd_switched = bool(active_hwnd and after_hwnd and after_hwnd != active_hwnd)
                    if hwnd_switched and active_source_rect != full_monitor_rect:
                        active_source_rect = full_monitor_rect
                        base_source_rect = full_monitor_rect
                        batch_aborted_stale = True
                        zoom_active = False
                        raw_img, prev_rgb, img_w, img_h, cap_ms = self._capture_frame(
                            monitor.index, crop_rect=active_source_rect, monitor=monitor
                        )
                        action_res["viewport_widened"] = "full_monitor"
                    elif act_status == "verified" and zoom_active:
                        active_source_rect = base_source_rect
                        batch_aborted_stale = True
                        zoom_active = False
                        raw_img, prev_rgb, img_w, img_h, cap_ms = self._capture_frame(
                            monitor.index, crop_rect=active_source_rect, monitor=monitor
                        )
                    elif (
                        act_status == "unverified"
                        and not zoom_active
                        and c_idx == len(calls) - 1
                        and isinstance(action_res.get("pixel"), list)
                        and len(action_res["pixel"]) == 2
                    ):
                        px_z, py_z = int(action_res["pixel"][0]), int(action_res["pixel"][1])
                        active_source_rect = compute_zoom_rect(px_z, py_z, monitor, zoom_factor=2.0)
                        zoom_active = True
                        raw_img, prev_rgb, img_w, img_h, cap_ms = self._capture_frame(
                            monitor.index, crop_rect=active_source_rect, monitor=monitor
                        )
                        action_res["viewport_zoomed"] = True
                        action_res["viewport_note"] = (
                            f"2x zoomed crop around ({px_z},{py_z}); 0..999 now maps to this close-up region."
                        )

                    if act_status == "verified":
                        verified_actions += 1
                        last_verified = f"{fn_name} ({intent})"
                        # Adaptive thinking: return to fast LOW once an action is verified
                        if speed_mode == "turbo" and active_thinking != base_thinking and hasattr(provider, "set_thinking_level"):
                            active_thinking = base_thinking
                            provider.set_thinking_level(active_thinking)
                        if self.ledger:
                            self.ledger.update_action_status(
                                owner_id=owner_id, request_id=request_id, revision=revision, turn=turn_num, ordinal=c_idx, status="verified"
                            )
                    elif act_status in ("unverified", "error") and speed_mode == "turbo" and hasattr(provider, "set_thinking_level"):
                        # Adaptive escalation: bump to MEDIUM only when an action stalls or fails
                        if active_thinking != "medium":
                            active_thinking = "medium"
                            provider.set_thinking_level("medium")

                    last_effect = act_effect
                    pending_action = None
                    trace.emit("verify", turn=turn_num, call_index=c_idx, action_id=action_id, action=fn_name, action_status=act_status, effect=act_effect)

                    compact_args: dict[str, Any] = {}
                    for ak, av in fn_args.items():
                        lak = str(ak).lower()
                        if lak in ("safety_decision", "password", "passwd", "pwd", "secret", "token", "api_key"):
                            continue
                        if isinstance(av, (bool, int, float)):
                            compact_args[ak] = av
                        elif isinstance(av, str):
                            compact_args[ak] = scrub_sensitive_text(av, max_len=120)
                        elif isinstance(av, list) and len(av) <= 6:
                            compact_args[ak] = [scrub_sensitive_text(str(x), max_len=32) for x in av]

                    actions_log.append(
                        ActionRecord(
                            turn=turn_num,
                            call_index=c_idx,
                            action_id=action_id,
                            action=fn_name,
                            intent=intent,
                            status=act_status,
                            effect=act_effect,
                            detail=str(action_res.get("error") or action_res.get("status") or ""),
                            evidence=evidence,
                            duration_ms=inj_ms,
                            args_summary=compact_args,
                            target_name=uia_target_name,
                            app_process=(active_proc or "").lower(),
                            window_title=scrub_sensitive_text(active_title_before, max_len=120),
                        )
                    )
                    if act_effect == "unknown" and is_mut:
                        return _finish("partial", "An action may have taken effect. Verify its result before retrying.",
                                       stopped_reason="uncertain_effect", pending=pending_action)

                    # Check mid-run steering instruction if delivered
                    steer_note = get_steer_instruction() if get_steer_instruction else None
                    if steer_note:
                        active_directive_id += 1
                        batch_aborted_stale = True
                        action_res["directive_id"] = active_directive_id
                        action_res["user_steering_update"] = steer_note

                    pending_results.append(
                        ProviderResult(
                            ordinal=c_idx,
                            provider_id=call.provider_id,
                            name=fn_name,
                            status=act_status,
                            effect=act_effect,
                            observed=action_res,
                            post_jpeg=raw_img,
                            approved_for_this_call=approved_for_call,
                            evidence_id=evidence,
                        )
                    )

                    # Stuck / oscillation check (Phase 3 Item 8)
                    loop_status = stuck.record(
                        goal_revision=revision,
                        target_id=f"{active_hwnd}:{fn_name}",
                        action_norm=f"{fn_name}:{fn_args.get('x')},{fn_args.get('y')}",
                        predicate="roi_changed",
                        roi_fingerprint=roi_fp,
                        made_progress=made_progress,
                    )
                    if loop_status == "stuck":
                        return _finish(
                            "partial" if verified_actions > 0 else "failed",
                            f"Stopped: detected repeated no-progress or oscillation on '{fn_name}'.",
                            stopped_reason="stuck",
                        )

            return _finish("partial", f"Reached maximum turns ({max_turns}) before goal verification.", stopped_reason="max_turns_reached")
        finally:
            if arbiter is not None:
                try:
                    arbiter.set_agent_active(False)
                except Exception:
                    pass
            if hasattr(self.controller, "overlay") and self.controller.overlay is not None:
                try:
                    self.controller.overlay.clear_agent_cursor()
                except Exception:
                    pass
            if hasattr(self.controller, "input_guard") and self.controller.input_guard is not None:
                try:
                    self.controller.input_guard.release_all_owned()
                except Exception:
                    pass
            # Network client cleanup can lag; desktop feedback and held input
            # must already be released when the task stops.
            try:
                provider.close()
            except Exception:
                pass

    def _ensure_goal_target_window_visible(
        self,
        goal: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> WindowInfo | None:
        """Restore and bring a minimized or explicitly named target window to front before step 1.

        Strategy
        --------
        - Prevents Computer Use from capturing an obscured desktop or unrelated app when
          the user asks to act on an app/browser that is currently minimized.
        - Matches open windows (skipping the assistant's own windows) when `goal` names an
          installed app alias, an open window's process stem, or a web/site target while a
          browser window is minimized.
        - Uses `_present_browser_window` for browser processes and `_force_foreground` for
          native desktop apps, then settles briefly so frame 1 captures the restored UI.

        Parameters
        ----------
        goal:
            Natural-language Computer Use task description.
        cancel_event:
            Optional cooperative cancellation event.

        Returns
        -------
        WindowInfo | None
            The restored/focused target window if one was brought forward, else ``None``.
        """
        low_goal = (goal or "").strip().lower()
        if not low_goal or self.controller._abort_event.is_set() or (cancel_event and cancel_event.is_set()):
            return None
        try:
            wins = self.controller.list_windows(ListWindowsArgs(max_results=50))
            if not isinstance(wins, list) or not wins:
                return None
            valid_wins = [
                w for w in wins
                if isinstance(w, WindowInfo) and not Win32Controller._is_own_overlay_window(w.title)
            ]
            if not valid_wins:
                return None

            browser_procs = {spec["proc"].lower() for spec in BROWSER_SPECS.values()}

            def _present(win: WindowInfo) -> WindowInfo | None:
                is_browser = win.process_name.lower() in browser_procs
                ok = (
                    self.controller._present_browser_window(win.hwnd)
                    if is_browser
                    else self.controller._force_foreground(win.hwnd)
                )
                if ok:
                    self._interruptible_sleep(0.12, cancel_event)
                    return win
                return None

            # 1. Explicit app alias match in goal (e.g. "in chrome", "open notepad", "spotify")
            alias_matches: list[WindowInfo] = []
            for alias_key in sorted(APP_ALIASES.keys(), key=len, reverse=True):
                if len(alias_key) < 3:
                    continue
                if re.search(rf"\b{re.escape(alias_key)}\b", low_goal):
                    for w in valid_wins:
                        if self.controller._launch_window_matches(w, alias_key, APP_ALIASES[alias_key]):
                            if w not in alias_matches:
                                alias_matches.append(w)
                    if alias_matches:
                        break

            # 2. Direct open-window process stem or title segment match for minimized windows
            if not alias_matches:
                goal_tokens = {
                    t for t in re.findall(r"[a-z0-9]{3,}", low_goal)
                    if t not in _GOAL_STOPWORDS
                }
                for w in valid_wins:
                    proc_stem = w.process_name.lower().removesuffix(".exe")
                    title_low = w.title.lower()
                    title_segs = [s.strip() for s in re.split(r"\s+[-–—|]\s+", title_low) if len(s.strip()) >= 3]
                    if (len(proc_stem) >= 4 and re.search(rf"\b{re.escape(proc_stem)}\b", low_goal)) or any(
                        seg in low_goal for seg in title_segs
                    ) or (w.is_minimized and goal_tokens and any(tok in title_low for tok in goal_tokens)):
                        alias_matches.append(w)

            if alias_matches:
                # Prefer already-active non-minimized window (no-op) before restoring a minimized one
                for w in alias_matches:
                    if w.is_active and not w.is_minimized:
                        return None
                alias_matches.sort(key=lambda w: (not w.is_minimized, not w.is_active))
                for w in alias_matches:
                    restored = _present(w)
                    if restored is not None:
                        return restored

            # 3. Web/site goal while a browser window is minimized and no browser is active
            web_signals = (
                "http://", "https://", ".com", ".org", ".io", ".net",
                "instagram", "youtube", "gmail", "github", "twitter", "reddit",
                "linkedin", "facebook", "amazon", "netflix", "whatsapp",
                "website", "webpage", "browser", "tab",
            )
            if any(sig in low_goal for sig in web_signals):
                browser_wins = [w for w in valid_wins if w.process_name.lower() in browser_procs]
                if browser_wins and not any(w.is_active and not w.is_minimized for w in browser_wins):
                    minimized_browsers = [w for w in browser_wins if w.is_minimized]
                    targets = minimized_browsers or browser_wins
                    for w in targets:
                        restored = _present(w)
                        if restored is not None:
                            return restored
            return None
        except Exception:
            return None

    def run(
        self,
        *,
        goal: str,
        api_key: str,
        preferred_model: str = DEFAULT_COMPUTER_USE_MODEL,
        provider_route: RouteKind | None = None,
        allow_server_storage: bool = False,
        safety_mode: SafetyMode = "tiered",
        speed_mode: Literal["turbo", "balanced", "precise"] = "turbo",
        action_speed: Literal["deliberate", "balanced", "fast"] | None = None,
        capture_scope: CaptureScope = "auto",
        memory_context: str = "",
        arbiter: InputArbiter | None = None,
        goal_oracle: Callable[[], bool] | None = None,
        visual_judge_fn: Callable[..., VisualGoalJudgment] | None = None,
        enable_visual_judge: bool = True,
        monitor_index: int = 1,
        max_steps: int = 14,
        run_id: str | None = None,
        owner_id: str = "local",
        request_id: str = "req_local",
        revision: int = 1,
        deadline_seconds: float = 150.0,
        checkpoint: TaskCheckpoint | None = None,
        cancel_event: threading.Event | None = None,
        on_step: Callable[[dict[str, Any]], None] | None = None,
        on_confirm: Callable[[str, str, dict[str, Any]], bool] | None = None,
        get_steer_instruction: Callable[[], str | None] | None = None,
    ) -> ComputerUseOutcome:
        """Run Computer Use through the unified Phase 2 provider adapter and return a truthful outcome."""
        cleaned_key = api_key.strip() if isinstance(api_key, str) else ""
        if not cleaned_key or len(cleaned_key) < 8:
            raise ValueError("AI Studio API key is required in memory to run Computer Use.")
        cleaned_goal = str(goal or "").strip()
        if not cleaned_goal:
            raise ValueError("Goal must not be empty.")
        safe_max_steps = max(1, min(60, int(max_steps)))
        safe_deadline_s = float(deadline_seconds) if math.isfinite(deadline_seconds) else 150.0
        with self._stats_lock:
            self._stats["runs_started"] += 1

        monitor = self.controller.screen.get_monitor(monitor_index)
        route: RouteKind = provider_route or default_provider_route()
        # Strictly pin to gemini-3.5-flash-lite only (never switch to other models).
        pinned_model = DEFAULT_COMPUTER_USE_MODEL
        trace = RunTrace(
            run_id=run_id,
            model=pinned_model,
            mode=route,
            sdk=getattr(genai, "__version__", "unknown"),
            api_version="v1",
            extra_secrets=(cleaned_key,),
        )
        trace.emit("accepted", turn=0)
        deadline_mono = time.monotonic() + max(15.0, safe_deadline_s)

        # Build pure gemini-3.5-flash-lite route list:
        # 1. Primary Computer Use route (`generate` / `generate_cu`, strictly image/png)
        # 2. Automatic pre-mutation fallback to `vision` (`vision_tools`) on the SAME model
        #    (`gemini-3.5-flash-lite`) if native CU hits 500/503/429/timeout.
        raw_candidates: list[tuple[RouteKind, str]] = [(route, pinned_model)]
        if route != "vision":
            raw_candidates.append(("vision", pinned_model))

        # Apply TTL circuit breaker: move cooled-down routes behind healthy ones so repeat commands
        # jump straight to the working route in 0ms instead of re-waiting on 500/503 every run.
        healthy = [c for c in raw_candidates if not _is_route_cooled_down(c[0], c[1])]
        cooled = [c for c in raw_candidates if _is_route_cooled_down(c[0], c[1])]
        candidates = healthy + cooled if healthy else raw_candidates

        # Un-minimize and raise any explicitly targeted or minimized browser/app window before frame 1
        self._ensure_goal_target_window_visible(cleaned_goal, cancel_event=cancel_event)

        errors: list[str] = []
        last_diag: ProviderDiagnostic | None = None
        for idx, (cand_route, cand_model) in enumerate(candidates):
            if time.monotonic() >= deadline_mono:
                break
            if cand_route == "vision" and route != "vision":
                with self._stats_lock:
                    self._stats["route_fallbacks"] += 1
                self._emit_step(
                    on_step,
                    {
                        "run_id": trace.run_id,
                        "step": 1,
                        "turn": 1,
                        "max_steps": safe_max_steps,
                        "phase": "thinking",
                        "model": cand_model,
                        "mode": "vision_tools",
                        "intent": f"Using fast Gemini Vision ({cand_model})…",
                    },
                )
            has_more_fallbacks = idx + 1 < len(candidates)
            try:
                outcome = self._run_with_route(
                    route=cand_route,
                    model=cand_model,
                    goal=cleaned_goal,
                    api_key=cleaned_key,
                    monitor=monitor,
                    max_steps=safe_max_steps,
                    allow_server_storage=allow_server_storage,
                    safety_mode=safety_mode,
                    speed_mode=speed_mode,
                    action_speed=action_speed,
                    capture_scope=capture_scope,
                    memory_context=memory_context,
                    arbiter=arbiter,
                    goal_oracle=goal_oracle,
                    visual_judge_fn=visual_judge_fn,
                    enable_visual_judge=enable_visual_judge,
                    trace=trace,
                    owner_id=owner_id,
                    request_id=request_id,
                    revision=revision,
                    deadline_monotonic=deadline_mono,
                    checkpoint=checkpoint,
                    cancel_event=cancel_event,
                    on_step=on_step,
                    on_confirm=on_confirm,
                    get_steer_instruction=get_steer_instruction,
                    max_initial_retries=(0 if (has_more_fallbacks and cand_route != "vision") else 1),
                )
                with self._stats_lock:
                    if outcome.state == "succeeded":
                        self._stats["runs_succeeded"] += 1
                    elif outcome.state == "cancelled":
                        self._stats["runs_cancelled"] += 1
                    else:
                        self._stats["runs_failed"] += 1
                return outcome
            except _RouteUnavailableError as exc:
                errors.append(f"{cand_model} ({cand_route}): {exc}")
                if exc.diagnostic is not None:
                    last_diag = exc.diagnostic
                    _mark_route_unhealthy(cand_route, cand_model, exc.diagnostic.error_code)
                continue

        with self._stats_lock:
            self._stats["runs_failed"] += 1
        summary = "No configured Computer Use route is available for gemini-3.5-flash-lite: " + " | ".join(errors[:2])
        final_reason = (
            last_diag.error_code
            if (last_diag is not None and last_diag.error_code != "model_unavailable")
            else "no_supported_route"
        )
        trace.emit("terminal", state="failed", stopped_reason=final_reason, safe_message=summary)
        return ComputerUseOutcome(
            run_id=trace.run_id,
            task_id=checkpoint.task_id if checkpoint else None,
            state="failed",
            summary=summary,
            model=pinned_model,
            mode=route,
            turns=0,
            proposed_calls=0,
            issued_mutations=0,
            verified_actions=0,
            model_attempts=len(errors),
            stopped_reason=final_reason,
            diagnostic=last_diag,
            phase_timings_ms=dict(trace.phase_totals_ms),
            logging_healthy=trace.logging_healthy,
        )
