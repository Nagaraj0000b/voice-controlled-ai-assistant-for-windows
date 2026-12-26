"""Atomic lease-generation input fence, owned-input tracker, and safe Win32 SendInput guard (Phase 1).

Fixes all Phase 1 input safety defects:
- Serializes lease generation checks and OS `SendInput` submission under ONE short critical section.
- Tracks ONLY mouse buttons and keys pressed by THIS run (`_owned_buttons`, `_owned_keys`) —
  never sends blanket releases that clobber keys the user held before the run!
- Releases owned buttons & keys in reverse order through an emergency path that bypasses
  normal cancellation and explicitly records any release failure.
- Splits long Unicode typing into bounded UTF-16 chunks without splitting surrogate pairs
  (using O(1) `ord(ch) > 0xFFFF` unit sizing and CRLF normalization).
- Verifies EVERY `SendInput` return count against expected event count; partial injection
  returns explicit `partial_input` uncertainty (honoring UIPI integrity restrictions).
- Stops cleanly on locked/secure/inaccessible desktops without trying to bypass integrity boundaries.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import logging
import os
import threading
import time
from typing import Any

from .desktop_session import attach_thread_to_input_desktop

logger = logging.getLogger(__name__)

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

DESKTOP_READOBJECTS = 0x0001
DESKTOP_WRITEOBJECTS = 0x0080
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION = 20
ERROR_ACCESS_DENIED = 5
GA_ROOT = 2
_MAX_OWNED_STACK = 64

_VK_NAMES: dict[int, str] = {
    0x10: "shift",
    0x11: "ctrl",
    0x12: "alt",
    0x5B: "lwin",
    0x5C: "rwin",
    0xA0: "lshift",
    0xA1: "rshift",
    0xA2: "lctrl",
    0xA3: "rctrl",
    0xA4: "lalt",
    0xA5: "ralt",
}

_CURRENT_PROCESS_ELEVATED: bool | None = None

user32: Any = None
kernel32: Any = None
advapi32: Any = None
_MOUSEINPUT: Any = None
_KEYBDINPUT: Any = None
_HARDWAREINPUT: Any = None
_INPUT_UNION: Any = None
_INPUT: Any = None

if os.name == "nt":
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    except Exception:
        advapi32 = None

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

    class _INPUT(ctypes.Structure):
        _anonymous_ = ("_union",)
        _fields_ = [("type", wintypes.DWORD), ("_union", _INPUT_UNION)]

    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.OpenInputDesktop.restype = ctypes.c_void_p
    user32.CloseDesktop.argtypes = [ctypes.c_void_p]
    user32.CloseDesktop.restype = wintypes.BOOL
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short

    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.GetCurrentProcessId.argtypes = []
    kernel32.GetCurrentProcessId.restype = wintypes.DWORD
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = wintypes.BOOL

    if advapi32 is not None:
        advapi32.OpenProcessToken.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.GetTokenInformation.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi32.GetTokenInformation.restype = wintypes.BOOL


class InputFenceRevokedError(RuntimeError):
    """Raised immediately when an input attempt sees a revoked lease generation."""


class DesktopInaccessibleError(RuntimeError):
    """Raised when the interactive desktop is locked, secure (UAC/Winlogon), or inaccessible."""


class ElevatedWindowBlockedError(RuntimeError):
    """Raised when Windows UIPI blocks unelevated input toward an elevated (Administrator) window."""


def _query_handle_elevated(process_handle: Any) -> bool:
    """Return True if the given Windows process handle holds an elevated token."""
    if os.name != "nt" or advapi32 is None or kernel32 is None or not process_handle:
        return False
    from ctypes import wintypes

    token = ctypes.c_void_p(0)
    if not advapi32.OpenProcessToken(process_handle, TOKEN_QUERY, ctypes.byref(token)):
        return False
    try:
        elev = wintypes.DWORD(0)
        ret_len = wintypes.DWORD(0)
        ok = advapi32.GetTokenInformation(
            token,
            TOKEN_ELEVATION,
            ctypes.byref(elev),
            ctypes.sizeof(elev),
            ctypes.byref(ret_len),
        )
        return bool(ok and elev.value != 0)
    finally:
        kernel32.CloseHandle(token)


def is_current_process_elevated() -> bool:
    """Return whether the current Python bridge process is running elevated (cached once)."""
    global _CURRENT_PROCESS_ELEVATED
    if _CURRENT_PROCESS_ELEVATED is not None:
        return _CURRENT_PROCESS_ELEVATED
    if os.name != "nt" or kernel32 is None:
        _CURRENT_PROCESS_ELEVATED = False
        return False
    try:
        _CURRENT_PROCESS_ELEVATED = _query_handle_elevated(kernel32.GetCurrentProcess())
    except Exception:
        _CURRENT_PROCESS_ELEVATED = False
    return _CURRENT_PROCESS_ELEVATED


def is_hwnd_elevated(hwnd: int) -> bool:
    """Check whether the owning process of `hwnd` is elevated (Administrator)."""
    if os.name != "nt" or user32 is None or kernel32 is None or not hwnd or int(hwnd) <= 0:
        return False
    from ctypes import wintypes

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
    pid_val = int(pid.value)
    if pid_val <= 0 or pid_val == int(kernel32.GetCurrentProcessId()):
        return False
    ctypes.set_last_error(0)
    proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_val)
    if not proc:
        err = ctypes.get_last_error()
        return err == ERROR_ACCESS_DENIED and not is_current_process_elevated()
    try:
        return _query_handle_elevated(proc)
    finally:
        kernel32.CloseHandle(proc)


def is_point_blocked_by_elevated_window(px: int, py: int) -> bool:
    """Return True if unelevated input at `(px, py)` would be silently dropped by UIPI."""
    if os.name != "nt" or user32 is None or is_current_process_elevated():
        return False
    from ctypes import wintypes

    hwnd = user32.WindowFromPoint(wintypes.POINT(int(px), int(py)))
    if not hwnd:
        return False
    root = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
    return is_hwnd_elevated(int(root))


@dataclass
class SendResult:
    """Result of a fenced `SendInput` batch."""

    expected: int
    sent: int
    complete: bool
    win32_error: int = 0


def split_utf16_safe_chunks(text: str, max_chars: int = 64) -> list[str]:
    """Split text into bounded UTF-16-LE code-unit chunks without ever bisecting a surrogate pair.

    Uses O(1) `ord(ch) > 0xFFFF` (2 UTF-16 code units for supplementary plane characters,
    1 unit for BMP) instead of per-character encoding allocations.
    """
    if not text:
        return []
    limit = max(2, int(max_chars))
    chunks: list[str] = []
    start = 0
    units = 0
    for idx, ch in enumerate(text):
        ch_units = 2 if ord(ch) > 0xFFFF else 1
        if units and units + ch_units > limit:
            chunks.append(text[start:idx])
            start = idx
            units = ch_units
        else:
            units += ch_units
    if start < len(text):
        chunks.append(text[start:])
    return chunks


def is_interactive_desktop_accessible() -> bool:
    """Check whether `WinSta0\\Default` is accessible for input (returns False on lock/UAC)."""
    if os.name != "nt" or user32 is None:
        return False
    hdesk = user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS | DESKTOP_WRITEOBJECTS)
    if not hdesk:
        return False
    user32.CloseDesktop(hdesk)
    return True


class InputGuard:
    """Serializes generation fencing, SendInput count verification, and owned-input release."""

    def __init__(self) -> None:
        self._gate_lock = threading.Lock()
        self._generation = 0
        self._emergency_stopped = False
        # Ordered stack of owned held inputs: ("key", vk, extended) or ("mouse", button, False)
        self._owned_stack: list[tuple[str, Any, Any]] = []
        self._release_failures: list[str] = []
        self._stats: dict[str, int] = {
            "generations_acquired": 0,
            "revocations": 0,
            "stale_revocations": 0,
            "emergency_stops": 0,
            "rearms": 0,
            "sends_complete": 0,
            "sends_partial": 0,
            "sends_revoked": 0,
            "desktop_blocked": 0,
            "owned_released": 0,
            "release_failures_total": 0,
        }

    @property
    def generation(self) -> int:
        with self._gate_lock:
            return self._generation

    @property
    def is_emergency_stopped(self) -> bool:
        with self._gate_lock:
            return self._emergency_stopped

    @property
    def release_failures(self) -> list[str]:
        with self._gate_lock:
            return list(self._release_failures)

    def acquire_generation(self) -> int:
        """Advance and return a fresh lease generation (fails if emergency stop is latched)."""
        with self._gate_lock:
            if self._emergency_stopped:
                raise InputFenceRevokedError("Emergency stop is active. Explicit re-arm is required.")
            self._generation += 1
            self._stats["generations_acquired"] += 1
            return self._generation

    def assert_valid(self, expected_gen: int) -> None:
        """Raise immediately if generation was revoked or emergency stop tripped."""
        with self._gate_lock:
            if self._emergency_stopped or self._generation != expected_gen:
                raise InputFenceRevokedError("Desktop input lease revoked.")

    def revoke(self, *, emergency: bool = False, expected_gen: int | None = None) -> dict[str, Any]:
        """Atomically revoke the active generation (if matching `expected_gen`) and release ONLY owned inputs."""
        with self._gate_lock:
            if not emergency and expected_gen is not None and self._generation != expected_gen:
                self._stats["stale_revocations"] += 1
                return {
                    "revoked": False,
                    "stale_generation": True,
                    "emergency": False,
                    "generation": self._generation,
                    "released_count": 0,
                    "release_failures": [],
                }
            self._generation += 1
            new_gen = self._generation
            if emergency:
                self._emergency_stopped = True
                self._stats["emergency_stops"] += 1
            self._stats["revocations"] += 1
            owned_copy = list(reversed(self._owned_stack))
            self._owned_stack.clear()

        failures = self._release_owned_items(owned_copy)
        released_count = max(0, len(owned_copy) - len(failures))
        with self._gate_lock:
            self._release_failures = failures
            self._stats["owned_released"] += released_count
            self._stats["release_failures_total"] += len(failures)
        return {
            "revoked": True,
            "emergency": emergency,
            "generation": new_gen,
            "released_count": released_count,
            "release_failures": failures,
        }

    def rearm(self) -> dict[str, Any]:
        """Explicitly clear emergency stop latch so new runs can acquire leases."""
        with self._gate_lock:
            self._emergency_stopped = False
            self._release_failures.clear()
            self._stats["rearms"] += 1
            return {"rearmed": True, "generation": self._generation}

    def record_owned_down(self, kind: str, code: Any, extended: bool = False) -> None:
        with self._gate_lock:
            if len(self._owned_stack) >= _MAX_OWNED_STACK:
                logger.warning("input_guard.owned_stack_cap reached=%d dropping_oldest", _MAX_OWNED_STACK)
                self._owned_stack.pop(0)
            self._owned_stack.append((kind, code, bool(extended)))

    def record_owned_up(self, kind: str, code: Any) -> None:
        with self._gate_lock:
            for idx in range(len(self._owned_stack) - 1, -1, -1):
                if self._owned_stack[idx][0] == kind and self._owned_stack[idx][1] == code:
                    self._owned_stack.pop(idx)
                    break

    def get_held_modifiers(self) -> list[str]:
        """Return a snapshot of currently held owned buttons/keys (e.g. `['key:ctrl', 'mouse:left']`)."""
        with self._gate_lock:
            items = list(self._owned_stack)
        out: list[str] = []
        for kind, code, _ext in items:
            if kind == "mouse":
                out.append(f"mouse:{code}")
            else:
                label = _VK_NAMES.get(int(code), str(code)) if isinstance(code, int) else str(code)
                out.append(f"key:{label}")
        return out

    def release_all_owned(self) -> list[str]:
        """Release all currently owned buttons/keys in reverse order without revoking emergency state."""
        with self._gate_lock:
            owned_copy = list(reversed(self._owned_stack))
            self._owned_stack.clear()
        failures = self._release_owned_items(owned_copy)
        with self._gate_lock:
            self._release_failures = failures
            self._stats["owned_released"] += max(0, len(owned_copy) - len(failures))
            self._stats["release_failures_total"] += len(failures)
        return failures

    def _release_owned_items(self, items: list[tuple[str, Any, Any]]) -> list[str]:
        """Bypass normal cancellation to release owned held buttons/keys in reverse press order."""
        if not items or os.name != "nt" or user32 is None or _INPUT is None:
            return []
        attach_thread_to_input_desktop()
        failures: list[str] = []
        btn_up = {
            "left": MOUSEEVENTF_LEFTUP,
            "right": MOUSEEVENTF_RIGHTUP,
            "middle": MOUSEEVENTF_MIDDLEUP,
        }
        for kind, code, extended in items:
            try:
                if kind == "mouse":
                    flag = btn_up.get(str(code), MOUSEEVENTF_LEFTUP)
                    inp = _INPUT(type=INPUT_MOUSE, mi=_MOUSEINPUT(dwFlags=flag))
                else:
                    flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if extended else 0)
                    inp = _INPUT(type=INPUT_KEYBOARD, ki=_KEYBDINPUT(wVk=int(code), dwFlags=flags))
                ctypes.set_last_error(0)
                sent = int(user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)))
                if sent != 1:
                    failures.append(f"{kind}:{code}:err={ctypes.get_last_error()}")
            except Exception as exc:
                failures.append(f"{kind}:{code}:exc={exc}")
        return failures

    def has_conflicting_physical_mouse_button(self) -> bool:
        """Return True if the human user is physically holding a mouse button not owned by this run."""
        if os.name != "nt" or user32 is None:
            return False
        with self._gate_lock:
            owned_mouse = {code for kind, code, _ in self._owned_stack if kind == "mouse"}
        vk_map = {"left": 0x01, "right": 0x02, "middle": 0x04}
        for name, vk in vk_map.items():
            if name in owned_mouse:
                continue
            if int(user32.GetAsyncKeyState(vk)) & 0x8000:
                return True
        return False

    def send_fenced(self, expected_gen: int, events: list[Any]) -> SendResult:
        """Atomically verify generation & desktop access, then submit `SendInput` and check count."""
        if not events:
            return SendResult(expected=0, sent=0, complete=True)
        with self._gate_lock:
            if self._emergency_stopped or self._generation != expected_gen:
                self._stats["sends_revoked"] += 1
                raise InputFenceRevokedError("Desktop input lease revoked before SendInput.")
            if not is_interactive_desktop_accessible():
                self._stats["desktop_blocked"] += 1
                raise DesktopInaccessibleError("Interactive desktop is locked, secure, or inaccessible.")
            attach_thread_to_input_desktop()
            arr = (_INPUT * len(events))(*events)
            ctypes.set_last_error(0)
            sent = int(user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT)))
            complete = sent == len(events)
            err = 0 if complete else ctypes.get_last_error()
            self._stats["sends_complete" if complete else "sends_partial"] += 1
            return SendResult(expected=len(events), sent=sent, complete=complete, win32_error=err)

    def send_fenced_text_chunked(
        self, expected_gen: int, text: str, *, press_enter: bool = False, chunk_size: int = 48
    ) -> SendResult:
        """Send Unicode text in surrogate-safe chunks checking the generation fence between every chunk."""
        # Normalize CRLF/CR to LF so `\r\n` never double-submits Enter in editors/terminals.
        normalized = text.replace("\r\n", "\n").replace("\r", "\n") if text else ""
        chunks = split_utf16_safe_chunks(normalized, max_chars=chunk_size)
        total_expected = 0
        total_sent = 0
        last_err = 0

        for c_idx, chunk in enumerate(chunks):
            ev_list: list[Any] = []
            for ch in chunk:
                if ch == "\n":
                    ev_list.append(_INPUT(type=INPUT_KEYBOARD, ki=_KEYBDINPUT(wVk=0x0D, dwFlags=0)))
                    ev_list.append(_INPUT(type=INPUT_KEYBOARD, ki=_KEYBDINPUT(wVk=0x0D, dwFlags=KEYEVENTF_KEYUP)))
                    continue
                utf16 = ch.encode("utf-16-le")
                for idx in range(0, len(utf16), 2):
                    cu = int.from_bytes(utf16[idx : idx + 2], "little")
                    ev_list.append(_INPUT(type=INPUT_KEYBOARD, ki=_KEYBDINPUT(wVk=0, wScan=cu, dwFlags=KEYEVENTF_UNICODE)))
                    ev_list.append(
                        _INPUT(type=INPUT_KEYBOARD, ki=_KEYBDINPUT(wVk=0, wScan=cu, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
                    )
            res = self.send_fenced(expected_gen, ev_list)
            total_expected += res.expected
            total_sent += res.sent
            if not res.complete:
                last_err = res.win32_error
                return SendResult(expected=total_expected, sent=total_sent, complete=False, win32_error=last_err)
            if c_idx + 1 < len(chunks):
                time.sleep(0.004)

        if press_enter:
            enter_evs = [
                _INPUT(type=INPUT_KEYBOARD, ki=_KEYBDINPUT(wVk=0x0D, dwFlags=0)),
                _INPUT(type=INPUT_KEYBOARD, ki=_KEYBDINPUT(wVk=0x0D, dwFlags=KEYEVENTF_KEYUP)),
            ]
            res = self.send_fenced(expected_gen, enter_evs)
            total_expected += res.expected
            total_sent += res.sent
            if not res.complete:
                last_err = res.win32_error
                return SendResult(expected=total_expected, sent=total_sent, complete=False, win32_error=last_err)

        return SendResult(expected=total_expected, sent=total_sent, complete=(total_sent == total_expected), win32_error=last_err)

    def debug_snapshot(self) -> dict[str, Any]:
        """Return thread-safe generation fence, owned-stack, and send telemetry."""
        with self._gate_lock:
            return {
                "generation": self._generation,
                "emergency_stopped": self._emergency_stopped,
                "owned_count": len(self._owned_stack),
                "release_failures": list(self._release_failures),
                "stats": dict(self._stats),
            }

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"[InputGuard] gen={snap['generation']} estop={snap['emergency_stopped']} owned={snap['owned_count']} "
            f"acq={s['generations_acquired']} rev={s['revocations']} stale_rev={s['stale_revocations']} "
            f"sends=(ok:{s['sends_complete']}, partial:{s['sends_partial']}, rev:{s['sends_revoked']}) "
            f"rel=(ok:{s['owned_released']}, fail:{s['release_failures_total']})"
        )
