"""Skydive-grade Windows hardware input preemption & double-Esc kill switch (v1.0.0).

Architecture:
- Installs low-level Win32 hooks (`WH_MOUSE_LL` + `WH_KEYBOARD_LL`) on a dedicated
  background message-pump thread (zero Administrator privileges required).
- Strictly filters out agent-synthesized `SendInput` events via `LLMHF_INJECTED` (`0x01`) /
  `LLMHF_LOWER_IL_INJECTED` (`0x02`) and `LLKHF_INJECTED` (`0x10`) /
  `LLKHF_LOWER_IL_INJECTED` (`0x02`) so the agent never preempts itself!
- Human-Input Priority:
  - Any physical mouse move exceeding `mouse_jitter_px` (`12 px`) or physical mouse click
    while an agent run is active immediately transitions to `preempted` (`physical_mouse`)
    and starts a configurable idle cooldown (`2000 ms`, extended while the user keeps moving).
  - Any physical non-Esc keystroke during an active run transitions to `preempted`
    (`physical_keyboard`, requiring explicit Resume so the agent never steals typing!).
- Double-`Esc` (`<= 1000 ms`) Global Kill Switch:
  - Two physical `VK_ESCAPE` key-downs within `1000 ms` fire `on_double_esc()` to stop the
    active task immediately without closing the Pill or killing voice!
  - Honors Skydive's text-field draft caveat: single `Esc` while the Pill text box is
    focused does NOT abort; double-`Esc` while an agent run is active ALWAYS stops!
- Global `Right Alt` Chords (v1.4.0):
  - `Right Alt + ,` (`VK_RMENU` + `VK_OEM_COMMA`): Hold-to-talk Push-to-Talk (`ptt_down`
    on press, `ptt_up` on either `,` release OR `Right Alt` release).
  - `Right Alt + .` (`VK_RMENU` + `VK_OEM_PERIOD`): Toggle Live session (`toggle_session`).
  - Only the exact `,` / `.` key events (both down and matching up) are swallowed from the
    foreground app; neither chord triggers `"physical_keyboard"` preemption.
  - Ignores Windows' synthetic `VK_LCONTROL` (`scanCode == 0x21D`) prefix emitted on AltGr
    keyboard layouts so AltGr chords never falsely pause Computer Use.
- Pure-Python state machine methods (`process_mouse_event`, `process_key_event`,
  `evaluate_key_event`) are fully unit-testable offline without installing live OS hooks.
"""

from __future__ import annotations

from collections import deque
import ctypes
from dataclasses import dataclass
import logging
import os
import threading
import time
from typing import Any, Callable, Literal

logger = logging.getLogger(__name__)

PreemptTrigger = Literal["physical_mouse", "physical_keyboard"]
ShortcutEvent = Literal["ptt_down", "ptt_up", "toggle_session"]

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
HC_ACTION = 0

WM_QUIT = 0x0012
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_RBUTTONDOWN = 0x0204
WM_MBUTTONDOWN = 0x0207
WM_MOUSEWHEEL = 0x020A

VK_ESCAPE = 0x1B
VK_LCONTROL = 0xA2
VK_RMENU = 0xA5
VK_OEM_COMMA = 0xBC
VK_OEM_PERIOD = 0xBE

# AltGr layouts emit a fake VK_LCONTROL with scanCode 0x21D immediately before VK_RMENU.
ALTGR_SYNTH_LCTRL_SCANCODE = 0x21D

# Win32 low-level hook injection flags
LLMHF_INJECTED = 0x00000001
LLMHF_LOWER_IL_INJECTED = 0x00000002
LLKHF_EXTENDED = 0x00000001
LLKHF_INJECTED = 0x00000010
LLKHF_LOWER_IL_INJECTED = 0x00000002

_MOUSE_INJECTED_MASK = LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED
_KEY_INJECTED_MASK = LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED
_CLICK_OR_WHEEL_MSGS = frozenset({WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN, WM_MOUSEWHEEL})
_OBSERVER_CLICK_MSGS = frozenset({WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN})

user32: Any = None
kernel32: Any = None
HOOKPROC: Any = None
_MSLLHOOKSTRUCT: Any = None
_KBDLLHOOKSTRUCT: Any = None

if os.name == "nt":
    from ctypes import wintypes

    class _MSLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("pt", wintypes.POINT),
            ("mouseData", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", wintypes.DWORD),
            ("scanCode", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
    user32.SetWindowsHookExW.restype = ctypes.c_void_p
    user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
    user32.UnhookWindowsHookEx.restype = wintypes.BOOL
    user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    user32.CallNextHookEx.restype = ctypes.c_ssize_t
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostThreadMessageW.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD


def _is_arbiter_debug_enabled() -> bool:
    flag = os.environ.get("PILL_DEBUG_ARBITER", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


@dataclass
class PreemptionState:
    """Snapshot of the current physical-user preemption state."""

    preempted: bool = False
    trigger: PreemptTrigger | None = None
    requires_explicit_resume: bool = False
    cooldown_remaining_ms: int = 0
    agent_active: bool = False
    hooks_installed: bool = False
    last_physical_input_mono_us: int = 0


class InputArbiter:
    """Real-time hardware input arbiter enforcing human-input priority & double-Esc stop."""

    def __init__(
        self,
        *,
        on_preempt: Callable[[PreemptTrigger], None] | None = None,
        on_resume: Callable[[str], None] | None = None,
        on_double_esc: Callable[[], None] | None = None,
        on_shortcut: Callable[[ShortcutEvent], None] | None = None,
        mouse_jitter_px: int = 12,
        mouse_cooldown_ms: int = 2000,
        double_esc_window_ms: int = 1000,
        auto_resume_mouse: bool = True,
        auto_resume_keyboard: bool = False,
        debug_mode: bool | None = None,
        max_debug_events: int = 128,
    ) -> None:
        self._on_preempt = on_preempt
        self._on_resume = on_resume
        self._on_double_esc = on_double_esc
        self._on_shortcut = on_shortcut
        self._mouse_jitter_px = max(2, int(mouse_jitter_px))
        self._mouse_jitter_sq = self._mouse_jitter_px * self._mouse_jitter_px
        self._mouse_cooldown_s = max(0.3, float(mouse_cooldown_ms) / 1000.0)
        self._double_esc_window_s = max(0.25, float(double_esc_window_ms) / 1000.0)
        self._auto_resume_mouse = bool(auto_resume_mouse)
        self._auto_resume_keyboard = bool(auto_resume_keyboard)
        self._debug_mode = _is_arbiter_debug_enabled() if debug_mode is None else bool(debug_mode)

        self._lock = threading.Lock()
        self._resume_event = threading.Event()
        self._resume_event.set()  # Not preempted initially

        self._independent_mode = False
        self._agent_active = False
        self._pill_text_focused = False
        self._preempted = False
        self._trigger: PreemptTrigger | None = None
        self._requires_explicit_resume = False
        self._last_physical_input_mono = 0.0
        self._last_physical_input_mono_us = 0
        self._anchor_mouse: tuple[int, int] | None = None
        self._last_esc_mono = 0.0

        # Global Right Alt chord state (protected by self._lock)
        self._ralt_down = False
        self._ptt_held = False
        self._toggle_chord_held = False
        self._swallowed_vks: set[int] = set()

        self._lifecycle_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()
        self._hooks_installed = False
        self._input_observer: Callable[[dict[str, Any]], None] | None = None
        # Keep ctypes callback references alive for the thread's lifetime
        self._mouse_proc_ref: Any = None
        self._kbd_proc_ref: Any = None

        self._started_mono = time.monotonic()
        self._trace: deque[dict[str, Any]] = deque(maxlen=max(16, int(max_debug_events)))
        self._stats: dict[str, int] = {
            "mouse_events": 0,
            "mouse_injected_ignored": 0,
            "mouse_jitter_ignored": 0,
            "key_events": 0,
            "key_injected_ignored": 0,
            "preemptions_mouse": 0,
            "preemptions_keyboard": 0,
            "resumes_explicit": 0,
            "resumes_auto": 0,
            "double_esc_triggers": 0,
            "shortcuts_ptt_down": 0,
            "shortcuts_ptt_up": 0,
            "shortcuts_toggle": 0,
            "callback_errors": 0,
        }

    def _trace_locked(self, kind: str, **detail: Any) -> None:
        """Record privacy-safe state transitions (never logs raw typed virtual keys)."""
        if self._debug_mode:
            entry: dict[str, Any] = {
                "t_ms": round((time.monotonic() - self._started_mono) * 1000.0, 3),
                "kind": kind,
            }
            if detail:
                entry["detail"] = detail
            self._trace.append(entry)
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("input_arbiter.%s %s", kind, detail or "")

    def _invoke_cb(self, name: str, fn: Callable[..., Any] | None, *args: Any) -> None:
        if fn is None:
            return
        try:
            fn(*args)
        except Exception as exc:
            logger.exception("input_arbiter.%s callback raised", name)
            with self._lock:
                self._stats["callback_errors"] += 1
                self._trace_locked("callback_error", callback=name, error=str(exc))

    def set_input_observer(self, observer: Callable[[dict[str, Any]], None] | None) -> None:
        """Register or clear a non-blocking read-only observer for physical mouse/keyboard events (Teach Mode)."""
        with self._lock:
            self._input_observer = observer

    # ------------------------------------------------------------------
    # State Control API
    # ------------------------------------------------------------------

    def set_agent_active(self, active: bool) -> None:
        """Enable or disable preemption tracking for an active desktop mutation run."""
        with self._lock:
            self._agent_active = bool(active)
            self._anchor_mouse = None
            if not active:
                self._independent_mode = False
                self._preempted = False
                self._trigger = None
                self._requires_explicit_resume = False
                self._resume_event.set()
            self._trace_locked("agent_active", active=self._agent_active)

    def set_independent_mode(self, independent: bool) -> None:
        """Track hardware activity without interrupting a background-capable action."""
        with self._lock:
            self._independent_mode = bool(independent)

    def set_pill_text_focused(self, focused: bool) -> None:
        """Track whether the user is actively typing in the Pill draft text box."""
        with self._lock:
            self._pill_text_focused = bool(focused)

    def resume(self, reason: str = "user_clicked_resume") -> bool:
        """Explicitly clear preemption so the paused agent can continue."""
        cb = None
        with self._lock:
            was = self._preempted
            self._preempted = False
            self._trigger = None
            self._requires_explicit_resume = False
            self._anchor_mouse = None
            self._resume_event.set()
            if was:
                self._stats["resumes_explicit"] += 1
                self._trace_locked("resumed", reason=reason)
                cb = self._on_resume
        self._invoke_cb("on_resume", cb, reason)
        return was

    @property
    def last_physical_input_mono_us(self) -> int:
        """Return the monotonic microsecond timestamp of the latest physical user input."""
        with self._lock:
            return self._last_physical_input_mono_us

    def get_state(self, now_mono: float | None = None) -> PreemptionState:
        """Return a thread-safe snapshot of effective preemption state without mutating callbacks."""
        now = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            preempted = self._preempted
            trigger = self._trigger
            rem_ms = 0
            if preempted and not self._requires_explicit_resume and self._auto_resume_mouse:
                rem = (self._last_physical_input_mono + self._mouse_cooldown_s) - now
                if rem <= 0.0:
                    preempted = False
                    trigger = None
                else:
                    rem_ms = int(round(rem * 1000.0))
            return PreemptionState(
                preempted=preempted,
                trigger=trigger,
                requires_explicit_resume=self._requires_explicit_resume if preempted else False,
                cooldown_remaining_ms=rem_ms,
                agent_active=self._agent_active,
                hooks_installed=self._hooks_installed,
                last_physical_input_mono_us=self._last_physical_input_mono_us,
            )

    def _check_preempted_and_cooldown(self) -> tuple[bool, float]:
        """Atomically evaluate preemption and auto-resume; returns `(still_preempted, cooldown_rem_s)`."""
        cb = None
        with self._lock:
            if not self._preempted:
                return False, 0.0
            if self._auto_resume_mouse and not self._requires_explicit_resume:
                rem = (self._last_physical_input_mono + self._mouse_cooldown_s) - time.monotonic()
                if rem <= 0.0:
                    self._preempted = False
                    self._trigger = None
                    self._anchor_mouse = None
                    self._resume_event.set()
                    self._stats["resumes_auto"] += 1
                    self._trace_locked("resumed_auto", reason="physical_input_idle")
                    if not self._independent_mode:
                        cb = self._on_resume
                else:
                    return True, rem
            else:
                return True, float("inf")
        self._invoke_cb("on_resume", cb, "physical_input_idle")
        return False, 0.0

    @property
    def is_preempted(self) -> bool:
        """Return True if the human user currently owns physical input."""
        preempted, _ = self._check_preempted_and_cooldown()
        return preempted

    def wait_if_preempted(
        self,
        cancel_event: threading.Event | None = None,
        *,
        max_wait_s: float = 30.0,
    ) -> Literal["ready", "cancelled", "timed_out"]:
        """Cooperatively pause until mouse cooldown expires, user resumes, or run cancels."""
        deadline = time.monotonic() + max(0.05, float(max_wait_s))
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return "cancelled"
            still_preempted, cooldown_rem = self._check_preempted_and_cooldown()
            if not still_preempted:
                return "ready"
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return "timed_out"
            # Wait for the exact remaining cooldown when no external cancel_event needs polling.
            wait_s = min(remaining, cooldown_rem)
            if cancel_event is not None:
                wait_s = min(wait_s, 0.05)
            self._resume_event.wait(timeout=max(0.001, wait_s))

    # ------------------------------------------------------------------
    # Pure-Python Deterministic Hook Event Logic (100% Unit-Testable)
    # ------------------------------------------------------------------

    def process_mouse_event(
        self,
        *,
        msg: int,
        x: int,
        y: int,
        flags: int,
        now_mono: float | None = None,
    ) -> str | None:
        """Process one low-level mouse event; ignores injected events and applies squared-distance jitter filter."""
        if flags & _MOUSE_INJECTED_MASK:
            with self._lock:
                self._stats["mouse_injected_ignored"] += 1
            return None  # Agent's own SendInput — never self-preempt!

        is_click_or_wheel = msg in _CLICK_OR_WHEEL_MSGS
        is_observer_click = msg in _OBSERVER_CLICK_MSGS
        fire_preempt = False
        suppress_cb = False
        observer = None
        now = 0.0

        with self._lock:
            self._stats["mouse_events"] += 1
            observer = self._input_observer
            if not self._agent_active:
                self._anchor_mouse = None
                if observer is None or not is_observer_click:
                    return None
                now = time.monotonic() if now_mono is None else now_mono
            elif is_click_or_wheel:
                if now_mono is not None:
                    now = now_mono
                    now_us = int(round(now_mono * 1_000_000))
                else:
                    now_ns = time.monotonic_ns()
                    now = now_ns / 1_000_000_000.0
                    now_us = now_ns // 1000
                self._last_physical_input_mono = now
                self._last_physical_input_mono_us = now_us
                if not self._preempted:
                    self._preempted = True
                    self._trigger = "physical_mouse"
                    self._requires_explicit_resume = False
                    self._resume_event.clear()
                    self._stats["preemptions_mouse"] += 1
                    self._trace_locked("preempted", trigger="physical_mouse", via="click")
                    fire_preempt = True
                    suppress_cb = self._independent_mode
            elif msg == WM_MOUSEMOVE:
                anchor = self._anchor_mouse
                if anchor is None:
                    self._anchor_mouse = (x, y)
                    return None
                dx = x - anchor[0]
                dy = y - anchor[1]
                if (dx * dx + dy * dy) < self._mouse_jitter_sq:
                    self._stats["mouse_jitter_ignored"] += 1
                    return None
                self._anchor_mouse = (x, y)
                if now_mono is not None:
                    now = now_mono
                    now_us = int(round(now_mono * 1_000_000))
                else:
                    now_ns = time.monotonic_ns()
                    now = now_ns / 1_000_000_000.0
                    now_us = now_ns // 1000
                self._last_physical_input_mono = now
                self._last_physical_input_mono_us = now_us
                if not self._preempted:
                    self._preempted = True
                    self._trigger = "physical_mouse"
                    self._requires_explicit_resume = False
                    self._resume_event.clear()
                    self._stats["preemptions_mouse"] += 1
                    self._trace_locked("preempted", trigger="physical_mouse", via="move")
                    fire_preempt = True
                    suppress_cb = self._independent_mode

        if observer is not None and is_observer_click:
            self._invoke_cb("input_observer", observer, {"kind": "mouse_click", "msg": msg, "x": int(x), "y": int(y), "ts": now})

        if fire_preempt:
            if not suppress_cb:
                self._invoke_cb("on_preempt", self._on_preempt, "physical_mouse")
            return "preempted:physical_mouse"
        return None

    def release_ptt_if_held(self) -> bool:
        """Safety release for Push-to-Talk on disconnect, stop, or shutdown."""
        fire_up = False
        with self._lock:
            if self._ptt_held:
                self._ptt_held = False
                fire_up = True
                self._stats["shortcuts_ptt_up"] += 1
                self._trace_locked("shortcut", event="ptt_up", via="safety_release")
            self._ralt_down = False
            self._toggle_chord_held = False
            self._swallowed_vks.clear()
        if fire_up:
            self._invoke_cb("on_shortcut", self._on_shortcut, "ptt_up")
        return fire_up

    def evaluate_key_event(
        self,
        *,
        msg: int,
        vk_code: int,
        flags: int,
        scan_code: int = 0,
        now_mono: float | None = None,
    ) -> tuple[str | None, bool]:
        """Evaluate one low-level keyboard event for shortcuts, double-Esc, and preemption."""
        if flags & _KEY_INJECTED_MASK:
            with self._lock:
                self._stats["key_injected_ignored"] += 1
            return None, False  # Agent's own SendInput — never self-trigger!

        is_down = msg in (WM_KEYDOWN, WM_SYSKEYDOWN)
        is_up = msg in (WM_KEYUP, WM_SYSKEYUP)
        if not is_down and not is_up:
            return None, False

        # Ignore synthetic AltGr VK_LCONTROL prefix so AltGr never pauses Computer Use
        if vk_code == VK_LCONTROL and scan_code == ALTGR_SYNTH_LCTRL_SCANCODE:
            return None, False

        # 0. Track Right Alt (VK_RMENU) & global chord shortcuts before preemption logic
        shortcut_event: ShortcutEvent | None = None
        suppress = False
        handled_shortcut = False

        with self._lock:
            self._stats["key_events"] += 1
            if vk_code == VK_RMENU:
                if is_down:
                    self._ralt_down = True
                    handled_shortcut = True
                elif is_up:
                    self._ralt_down = False
                    if self._ptt_held:
                        self._ptt_held = False
                        shortcut_event = "ptt_up"
                        self._stats["shortcuts_ptt_up"] += 1
                        self._trace_locked("shortcut", event="ptt_up")
                    self._toggle_chord_held = False
                    handled_shortcut = True
            elif vk_code == VK_OEM_COMMA:
                if is_down and self._ralt_down:
                    suppress = True
                    handled_shortcut = True
                    self._swallowed_vks.add(VK_OEM_COMMA)
                    if not self._ptt_held:
                        self._ptt_held = True
                        shortcut_event = "ptt_down"
                        self._stats["shortcuts_ptt_down"] += 1
                        self._trace_locked("shortcut", event="ptt_down")
                elif is_up and (self._ptt_held or VK_OEM_COMMA in self._swallowed_vks):
                    suppress = VK_OEM_COMMA in self._swallowed_vks
                    self._swallowed_vks.discard(VK_OEM_COMMA)
                    handled_shortcut = True
                    if self._ptt_held:
                        self._ptt_held = False
                        shortcut_event = "ptt_up"
                        self._stats["shortcuts_ptt_up"] += 1
                        self._trace_locked("shortcut", event="ptt_up")
            elif vk_code == VK_OEM_PERIOD:
                if is_down and self._ralt_down:
                    suppress = True
                    handled_shortcut = True
                    self._swallowed_vks.add(VK_OEM_PERIOD)
                    if not self._toggle_chord_held:
                        self._toggle_chord_held = True
                        shortcut_event = "toggle_session"
                        self._stats["shortcuts_toggle"] += 1
                        self._trace_locked("shortcut", event="toggle_session")
                elif is_up and (self._toggle_chord_held or VK_OEM_PERIOD in self._swallowed_vks):
                    suppress = VK_OEM_PERIOD in self._swallowed_vks
                    self._swallowed_vks.discard(VK_OEM_PERIOD)
                    self._toggle_chord_held = False
                    handled_shortcut = True

        if handled_shortcut:
            if shortcut_event:
                self._invoke_cb("on_shortcut", self._on_shortcut, shortcut_event)
            return shortcut_event, suppress

        if not is_down:
            return None, False

        if now_mono is not None:
            now = now_mono
            now_us = int(round(now_mono * 1_000_000))
        else:
            now_ns = time.monotonic_ns()
            now = now_ns / 1_000_000_000.0
            now_us = now_ns // 1000

        # 1. Double-Esc within 1000 ms -> Instant Stop!
        if vk_code == VK_ESCAPE:
            fire_kill = False
            with self._lock:
                # Honor Skydive's draft caveat when idle inside Pill text box
                if not self._agent_active and self._pill_text_focused:
                    self._last_esc_mono = 0.0
                    return None, False
                if self._last_esc_mono > 0.0 and (now - self._last_esc_mono) <= self._double_esc_window_s:
                    self._last_esc_mono = 0.0
                    self._stats["double_esc_triggers"] += 1
                    self._trace_locked("double_esc_stop")
                    fire_kill = True
                else:
                    self._last_esc_mono = now
            if fire_kill:
                self._invoke_cb("on_double_esc", self._on_double_esc)
                return "double_esc_stop", False
            return None, False

        # 2. Physical non-Esc keystroke -> notify Teach Mode observer + yield during agent runs
        fire_preempt = False
        suppress_cb = False
        observer = None
        with self._lock:
            observer = self._input_observer
            self._last_esc_mono = 0.0
            if self._agent_active and not self._pill_text_focused:
                self._last_physical_input_mono = now
                self._last_physical_input_mono_us = now_us
                if not self._preempted or self._trigger != "physical_keyboard":
                    self._preempted = True
                    self._trigger = "physical_keyboard"
                    self._requires_explicit_resume = not self._auto_resume_keyboard
                    self._resume_event.clear()
                    self._stats["preemptions_keyboard"] += 1
                    self._trace_locked("preempted", trigger="physical_keyboard")
                    fire_preempt = True
                    suppress_cb = self._independent_mode

        if observer is not None:
            self._invoke_cb(
                "input_observer",
                observer,
                {
                    "kind": "key",
                    "is_down": is_down,
                    "vk_code": int(vk_code),
                    "scan_code": int(scan_code),
                    "ts": now,
                },
            )

        if fire_preempt:
            if not suppress_cb:
                self._invoke_cb("on_preempt", self._on_preempt, "physical_keyboard")
            return "preempted:physical_keyboard", False
        return None, False

    def process_key_event(
        self,
        *,
        msg: int,
        vk_code: int,
        flags: int,
        scan_code: int = 0,
        now_mono: float | None = None,
    ) -> str | None:
        """Process one low-level keyboard event (backward-compatible wrapper)."""
        event, _suppress = self.evaluate_key_event(
            msg=msg,
            vk_code=vk_code,
            flags=flags,
            scan_code=scan_code,
            now_mono=now_mono,
        )
        return event

    # ------------------------------------------------------------------
    # Win32 Low-Level Hook Thread Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> bool:
        """Start the Win32 `WH_MOUSE_LL` + `WH_KEYBOARD_LL` hook thread (skipped in pytest unless forced)."""
        if os.name != "nt" or user32 is None or kernel32 is None:
            return False
        if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("PILL_FORCE_HOOKS") != "1":
            return False
        with self._lifecycle_lock:
            if self._thread and self._thread.is_alive():
                return self._hooks_installed
            self._ready.clear()
            self._thread = threading.Thread(target=self._run_hook_loop, name="win32-input-arbiter", daemon=True)
            self._thread.start()
        self._ready.wait(timeout=1.0)
        return self._hooks_installed

    def stop(self) -> None:
        """Unregister hooks, release any held PTT state, and exit the hook thread cleanly."""
        self.release_ptt_if_held()
        with self._lifecycle_lock:
            tid = self._thread_id
            thread = self._thread
        if tid and user32 is not None:
            user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
        if thread and thread.is_alive():
            thread.join(timeout=1.5)
        with self._lifecycle_lock:
            self._thread = None
            self._thread_id = None
            self._hooks_installed = False

    def _run_hook_loop(self) -> None:
        self._thread_id = int(kernel32.GetCurrentThreadId())

        def _mouse_cb(code: int, wparam: int, lparam: int) -> int:
            if code == HC_ACTION and lparam:
                try:
                    info = ctypes.cast(lparam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                    self.process_mouse_event(
                        msg=int(wparam),
                        x=int(info.pt.x),
                        y=int(info.pt.y),
                        flags=int(info.flags),
                    )
                except Exception:
                    logger.exception("input_arbiter._mouse_cb error")
            return int(user32.CallNextHookEx(None, code, wparam, lparam))

        def _kbd_cb(code: int, wparam: int, lparam: int) -> int:
            suppress = False
            if code == HC_ACTION and lparam:
                try:
                    info = ctypes.cast(lparam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                    _event, suppress = self.evaluate_key_event(
                        msg=int(wparam),
                        vk_code=int(info.vkCode),
                        flags=int(info.flags),
                        scan_code=int(info.scanCode),
                    )
                except Exception:
                    logger.exception("input_arbiter._kbd_cb error")
                    suppress = False
            if suppress:
                return 1  # Swallow only the exact Right Alt + ,/. chord keystroke
            return int(user32.CallNextHookEx(None, code, wparam, lparam))

        self._mouse_proc_ref = HOOKPROC(_mouse_cb)
        self._kbd_proc_ref = HOOKPROC(_kbd_cb)

        h_mouse = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc_ref, None, 0)
        h_kbd = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kbd_proc_ref, None, 0)
        installed = bool(h_mouse and h_kbd)
        self._hooks_installed = installed
        self._ready.set()

        if not installed:
            # Never leak a partially installed hook thread if one hook failed to register!
            if h_mouse:
                user32.UnhookWindowsHookEx(h_mouse)
            if h_kbd:
                user32.UnhookWindowsHookEx(h_kbd)
            logger.warning("input_arbiter.hook_install_failed mouse=%s kbd=%s", bool(h_mouse), bool(h_kbd))
            return

        from ctypes import wintypes

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                pass
        finally:
            if h_mouse:
                user32.UnhookWindowsHookEx(h_mouse)
            if h_kbd:
                user32.UnhookWindowsHookEx(h_kbd)
            self._hooks_installed = False

    # ------------------------------------------------------------------
    # Testing-Mode Debug Telemetry
    # ------------------------------------------------------------------

    def debug_snapshot(self) -> dict[str, Any]:
        """Return a thread-safe privacy-redacted state & counter snapshot."""
        st = self.get_state()
        with self._lock:
            return {
                "debug_mode": self._debug_mode,
                "agent_active": st.agent_active,
                "independent_mode": self._independent_mode,
                "pill_text_focused": self._pill_text_focused,
                "hooks_installed": st.hooks_installed,
                "preempted": st.preempted,
                "trigger": st.trigger,
                "requires_explicit_resume": st.requires_explicit_resume,
                "cooldown_remaining_ms": st.cooldown_remaining_ms,
                "ralt_down": self._ralt_down,
                "ptt_held": self._ptt_held,
                "stats": dict(self._stats),
                "recent_trace": list(self._trace),
            }

    def format_debug_report(self) -> str:
        """Render a compact summary of preemption state and hook counters."""
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"[InputArbiter] active={snap['agent_active']} indep={snap['independent_mode']} "
            f"preempted={snap['preempted']} trigger={snap['trigger']} rem={snap['cooldown_remaining_ms']}ms "
            f"ptt={snap['ptt_held']} mouse={s['mouse_events']} (inj={s['mouse_injected_ignored']}, jit={s['mouse_jitter_ignored']}) "
            f"keys={s['key_events']} (inj={s['key_injected_ignored']}) "
            f"preempts=(m:{s['preemptions_mouse']}, k:{s['preemptions_keyboard']}) "
            f"double_esc={s['double_esc_triggers']} cb_err={s['callback_errors']}"
        )
