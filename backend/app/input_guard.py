"""Atomic lease-generation input fence, owned-input tracker, and safe Win32 SendInput guard (Phase 1).

Fixes all Phase 1 input safety defects:
- Serializes lease generation checks and OS `SendInput` submission under ONE short critical section.
- Tracks ONLY mouse buttons and keys pressed by THIS run (`_owned_buttons`, `_owned_keys`) —
  never sends blanket releases that clobber keys the user held before the run!
- Releases owned buttons & keys in reverse order through an emergency path that bypasses
  normal cancellation and explicitly records any release failure.
- Splits long Unicode typing into bounded UTF-16 chunks without splitting surrogate pairs.
- Verifies EVERY `SendInput` return count against expected event count; partial injection
  returns explicit `partial_input` uncertainty (honoring UIPI integrity restrictions).
- Stops cleanly on locked/secure/inaccessible desktops without trying to bypass integrity boundaries.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import threading
import time
from typing import Any

from .desktop_session import attach_thread_to_input_desktop

user32 = ctypes.WinDLL("user32", use_last_error=True)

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


class InputFenceRevokedError(RuntimeError):
    """Raised immediately when an input attempt sees a revoked lease generation."""


class DesktopInaccessibleError(RuntimeError):
    """Raised when the interactive desktop is locked, secure (UAC/Winlogon), or inaccessible."""


@dataclass
class SendResult:
    """Result of a fenced `SendInput` batch."""

    expected: int
    sent: int
    complete: bool
    win32_error: int = 0


def split_utf16_safe_chunks(text: str, max_chars: int = 64) -> list[str]:
    """Split text into bounded chunks without ever splitting a surrogate pair.

    Python `str` is indexed by Unicode scalar values (code points), so slicing `str`
    never bisects a surrogate pair; we additionally guarantee each chunk's UTF-16-LE
    unit count stays safely bounded for `SendInput`.
    """
    if not text:
        return []
    chunks: list[str] = []
    cur: list[str] = []
    units = 0
    for ch in text:
        ch_units = len(ch.encode("utf-16-le")) // 2
        if cur and units + ch_units > max_chars:
            chunks.append("".join(cur))
            cur = [ch]
            units = ch_units
        else:
            cur.append(ch)
            units += ch_units
    if cur:
        chunks.append("".join(cur))
    return chunks


def is_interactive_desktop_accessible() -> bool:
    """Check whether `WinSta0\\Default` is accessible for input (returns False on lock/UAC)."""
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
        # Ordered stack of owned held inputs: ("key", vk, extended) or ("mouse", button)
        self._owned_stack: list[tuple[str, Any, Any]] = []
        self._release_failures: list[str] = []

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
                return {
                    "revoked": False,
                    "stale_generation": True,
                    "emergency": False,
                    "generation": self._generation,
                    "released_count": 0,
                    "release_failures": [],
                }
            self._generation += 1
            if emergency:
                self._emergency_stopped = True
            owned_copy = list(reversed(self._owned_stack))
            self._owned_stack.clear()

        failures = self._release_owned_items(owned_copy)
        with self._gate_lock:
            self._release_failures = failures
        return {
            "revoked": True,
            "emergency": emergency,
            "generation": self.generation,
            "released_count": len(owned_copy) - len(failures),
            "release_failures": failures,
        }

    def rearm(self) -> dict[str, Any]:
        """Explicitly clear emergency stop latch so new runs can acquire leases."""
        with self._gate_lock:
            self._emergency_stopped = False
            self._release_failures.clear()
            return {"rearmed": True, "generation": self._generation}

    def record_owned_down(self, kind: str, code: Any, extended: bool = False) -> None:
        with self._gate_lock:
            self._owned_stack.append((kind, code, extended))

    def record_owned_up(self, kind: str, code: Any) -> None:
        with self._gate_lock:
            for idx in range(len(self._owned_stack) - 1, -1, -1):
                if self._owned_stack[idx][0] == kind and self._owned_stack[idx][1] == code:
                    self._owned_stack.pop(idx)
                    break

    def release_all_owned(self) -> list[str]:
        """Release all currently owned buttons/keys in reverse order without revoking emergency state."""
        with self._gate_lock:
            owned_copy = list(reversed(self._owned_stack))
            self._owned_stack.clear()
        failures = self._release_owned_items(owned_copy)
        with self._gate_lock:
            self._release_failures = failures
        return failures

    def _release_owned_items(self, items: list[tuple[str, Any, Any]]) -> list[str]:
        """Bypass normal cancellation to release owned held buttons/keys in reverse press order."""
        if not items:
            return []
        attach_thread_to_input_desktop()
        failures: list[str] = []
        btn_up = {
            "left": MOUSEEVENTF_LEFTUP,
            "right": MOUSEEVENTF_RIGHTUP,
            "middle": MOUSEEVENTF_MIDDLEUP,
        }
        for kind, code, extended in items:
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
        return failures

    def has_conflicting_physical_mouse_button(self) -> bool:
        """Return True if the human user is physically holding a mouse button not owned by this run."""
        with self._gate_lock:
            owned_mouse = {code for kind, code, _ in self._owned_stack if kind == "mouse"}
        vk_map = {"left": 0x01, "right": 0x02, "middle": 0x04}
        for name, vk in vk_map.items():
            if name in owned_mouse:
                continue
            if int(user32.GetAsyncKeyState(vk)) & 0x8000:
                return True
        return False

    def send_fenced(self, expected_gen: int, events: list[_INPUT]) -> SendResult:
        """Atomically verify generation & desktop access, then submit `SendInput` and check count."""
        if not events:
            return SendResult(expected=0, sent=0, complete=True)
        with self._gate_lock:
            if self._emergency_stopped or self._generation != expected_gen:
                raise InputFenceRevokedError("Desktop input lease revoked before SendInput.")
            if not is_interactive_desktop_accessible():
                raise DesktopInaccessibleError("Interactive desktop is locked, secure, or inaccessible.")
            attach_thread_to_input_desktop()
            arr = (_INPUT * len(events))(*events)
            ctypes.set_last_error(0)
            sent = int(user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT)))
            err = ctypes.get_last_error() if sent != len(events) else 0
            return SendResult(expected=len(events), sent=sent, complete=(sent == len(events)), win32_error=err)

    def send_fenced_text_chunked(
        self, expected_gen: int, text: str, *, press_enter: bool = False, chunk_size: int = 48
    ) -> SendResult:
        """Send Unicode text in surrogate-safe chunks checking the generation fence between every chunk."""
        total_expected = 0
        total_sent = 0
        last_err = 0
        for chunk in split_utf16_safe_chunks(text, max_chars=chunk_size):
            ev_list: list[_INPUT] = []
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
