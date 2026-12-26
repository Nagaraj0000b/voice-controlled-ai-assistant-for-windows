"""Win32 interactive desktop attachment helper.

Ensures worker threads operating on `EnumWindows`, `SendInput`, `BitBlt` (`mss`),
or `UIAutomationCore` can reliably see and interact with the user's live active
desktop (`WinSta0\\Default`) — even if launched from a non-default desktop,
service session, or after a lock-screen/UAC secure-desktop transition.
"""

from __future__ import annotations

import ctypes
import os
import threading
from typing import Any

DESKTOP_ALL_ACCESS = 0x01FF
DESKTOP_ENUMERATE = 0x0040
DESKTOP_READOBJECTS = 0x0001
UOI_NAME = 2

user32: Any = None
kernel32: Any = None
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2: Any = ctypes.c_void_p(-4)

if os.name == "nt":
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.OpenInputDesktop.restype = ctypes.c_void_p
    user32.SetThreadDesktop.argtypes = [ctypes.c_void_p]
    user32.SetThreadDesktop.restype = wintypes.BOOL
    user32.CloseDesktop.argtypes = [ctypes.c_void_p]
    user32.CloseDesktop.restype = wintypes.BOOL
    user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
    user32.GetThreadDesktop.restype = ctypes.c_void_p
    user32.GetUserObjectInformationW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetUserObjectInformationW.restype = wintypes.BOOL
    user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

_DPI_LOCK = threading.Lock()
_DPI_ATTEMPTED = False
_DPI_ENABLED = False
_STATS_LOCK = threading.Lock()
_STATS: dict[str, int] = {
    "attach_calls": 0,
    "attach_already_on_desktop": 0,
    "attach_switched": 0,
    "attach_failed": 0,
}


def ensure_dpi_awareness() -> bool:
    """Enable Per-Monitor V2 DPI awareness once per process (cached to avoid redundant syscalls)."""
    global _DPI_ATTEMPTED, _DPI_ENABLED
    if _DPI_ATTEMPTED:
        return _DPI_ENABLED
    with _DPI_LOCK:
        if _DPI_ATTEMPTED:
            return _DPI_ENABLED
        _DPI_ATTEMPTED = True
        if os.name != "nt" or user32 is None:
            _DPI_ENABLED = False
            return False
        try:
            _DPI_ENABLED = bool(user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
        except Exception:
            _DPI_ENABLED = False
        return _DPI_ENABLED


def _desktop_name(hdesk: int | None) -> str:
    """Return the kernel desktop name (e.g., `Default`) for a desktop handle."""
    if os.name != "nt" or user32 is None or not hdesk:
        return ""
    from ctypes import wintypes

    buf = ctypes.create_unicode_buffer(128)
    needed = wintypes.DWORD(0)
    if user32.GetUserObjectInformationW(hdesk, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
        return buf.value
    return ""


def attach_thread_to_input_desktop() -> bool:
    """Attach the calling thread to the active interactive input desktop if different."""
    with _STATS_LOCK:
        _STATS["attach_calls"] += 1
    if os.name != "nt" or user32 is None or kernel32 is None:
        return False

    hdesk = user32.OpenInputDesktop(0, False, DESKTOP_ALL_ACCESS)
    if not hdesk:
        hdesk = user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS | DESKTOP_ENUMERATE)
    if not hdesk:
        with _STATS_LOCK:
            _STATS["attach_failed"] += 1
        return False

    try:
        cur_tid = int(kernel32.GetCurrentThreadId())
        cur_desk = user32.GetThreadDesktop(cur_tid)
        target_name = _desktop_name(hdesk)
        if target_name and _desktop_name(cur_desk) == target_name:
            user32.CloseDesktop(hdesk)
            with _STATS_LOCK:
                _STATS["attach_already_on_desktop"] += 1
            return True
        if user32.SetThreadDesktop(hdesk):
            # Intentionally keep hdesk open while thread uses it (closing fails while assigned).
            with _STATS_LOCK:
                _STATS["attach_switched"] += 1
            return True
        user32.CloseDesktop(hdesk)
        with _STATS_LOCK:
            _STATS["attach_failed"] += 1
        return False
    except Exception:
        user32.CloseDesktop(hdesk)
        with _STATS_LOCK:
            _STATS["attach_failed"] += 1
        return False


def get_desktop_session_debug_snapshot() -> dict[str, Any]:
    with _STATS_LOCK:
        stats = dict(_STATS)
    return {"dpi_attempted": _DPI_ATTEMPTED, "dpi_enabled": _DPI_ENABLED, "stats": stats}
