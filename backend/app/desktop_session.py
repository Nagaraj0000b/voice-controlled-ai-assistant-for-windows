"""Win32 interactive desktop attachment helper.

Ensures worker threads operating on `EnumWindows`, `SendInput`, `BitBlt` (`mss`),
or `UIAutomationCore` can reliably see and interact with the user's live active
desktop (`WinSta0\\Default`) — even if launched from a non-default desktop,
service session, or after a lock-screen/UAC secure-desktop transition.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)

DESKTOP_ALL_ACCESS = 0x01FF
DESKTOP_ENUMERATE = 0x0040
DESKTOP_READOBJECTS = 0x0001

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

UOI_NAME = 2


DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL


def ensure_dpi_awareness() -> bool:
    """Enable Per-Monitor V2 DPI awareness early before any `mss` or Win32 geometry call."""
    try:
        return bool(user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    except Exception:
        return False


def _desktop_name(hdesk: int | None) -> str:
    """Return the kernel desktop name (e.g., `Default`) for a desktop handle."""
    if not hdesk:
        return ""
    buf = ctypes.create_unicode_buffer(128)
    needed = wintypes.DWORD(0)
    if user32.GetUserObjectInformationW(hdesk, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
        return buf.value
    return ""


def attach_thread_to_input_desktop() -> bool:
    """Attach the calling thread to the active interactive input desktop if different.

    Note:
        Windows rejects `SetThreadDesktop` on a thread that already owns windows
        or hooks (which is fine on worker threads inside `asyncio.to_thread`).

    Returns:
        True if the calling thread is now on the active input desktop.
    """
    hdesk = user32.OpenInputDesktop(0, False, DESKTOP_ALL_ACCESS)
    if not hdesk:
        hdesk = user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS | DESKTOP_ENUMERATE)
    if not hdesk:
        return False

    try:
        cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        cur_desk = user32.GetThreadDesktop(cur_tid)
        if _desktop_name(cur_desk) == _desktop_name(hdesk) and _desktop_name(hdesk) != "":
            user32.CloseDesktop(hdesk)
            return True
        if user32.SetThreadDesktop(hdesk):
            # Intentionally keep hdesk open while thread uses it (closing would fail while assigned)
            return True
        user32.CloseDesktop(hdesk)
        return False
    except Exception:
        user32.CloseDesktop(hdesk)
        return False
