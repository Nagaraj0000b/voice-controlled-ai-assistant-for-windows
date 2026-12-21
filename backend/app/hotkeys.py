"""Global Windows hotkey listener using native Win32 `RegisterHotKey`.

Registers system-wide shortcuts without requiring Administrator privileges:
- `Ctrl + Shift + Space`: Toggle microphone mute / push-to-talk from any app.
- `Ctrl + Alt + Backspace`: Emergency Kill Switch (halts automation immediately).
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import threading
from typing import Callable

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

VK_SPACE = 0x20
VK_BACK = 0x08

HOTKEY_TOGGLE_MIC = 1
HOTKEY_EMERGENCY_STOP = 2

user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
]
user32.GetMessageW.restype = wintypes.BOOL
user32.PostThreadMessageW.argtypes = [
    wintypes.DWORD,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
user32.PostThreadMessageW.restype = wintypes.BOOL
kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD


class GlobalHotkeyManager:
    """Background Win32 message-pump thread delivering global hotkey events.

    Attributes:
        registered_hotkeys: Mapping of hotkey label to boolean registration status.
    """

    def __init__(self, on_hotkey: Callable[[str], None]) -> None:
        """Create the global hotkey manager.

        Args:
            on_hotkey: Thread-safe callback invoked with `"toggle_mic"` or `"emergency_stop"`.
        """
        self._on_hotkey = on_hotkey
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()
        self.registered_hotkeys: dict[str, bool] = {
            "Ctrl+Shift+Space": False,
            "Ctrl+Alt+Backspace": False,
        }

    def start(self) -> None:
        """Start the Win32 hotkey message-loop thread and wait briefly for registration."""
        if self._thread and self._thread.is_alive():
            return
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="win32-global-hotkeys", daemon=True
        )
        self._thread.start()
        self._ready.wait(timeout=1.0)

    def stop(self) -> None:
        """Post `WM_QUIT` to the hotkey pump thread and unregister all hotkeys cleanly."""
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        self._thread_id = None

    def _run_loop(self) -> None:
        """Register Win32 global hotkeys and pump `WM_HOTKEY` messages until shutdown."""
        self._thread_id = int(kernel32.GetCurrentThreadId())
        desktop_mode = os.environ.get("PILL_DESKTOP_MODE", "") == "1"
        ok_mic = False if desktop_mode else bool(
            user32.RegisterHotKey(
                None,
                HOTKEY_TOGGLE_MIC,
                MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT,
                VK_SPACE,
            )
        )
        ok_kill = bool(
            user32.RegisterHotKey(
                None,
                HOTKEY_EMERGENCY_STOP,
                MOD_CONTROL | MOD_ALT | MOD_NOREPEAT,
                VK_BACK,
            )
        )
        self.registered_hotkeys = {
            "Ctrl+Shift+Space": ok_mic,
            "Ctrl+Alt+Backspace": ok_kill,
        }
        self._ready.set()

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    if msg.wParam == HOTKEY_TOGGLE_MIC:
                        self._on_hotkey("toggle_mic")
                    elif msg.wParam == HOTKEY_EMERGENCY_STOP:
                        self._on_hotkey("emergency_stop")
        finally:
            if ok_mic:
                user32.UnregisterHotKey(None, HOTKEY_TOGGLE_MIC)
            if ok_kill:
                user32.UnregisterHotKey(None, HOTKEY_EMERGENCY_STOP)
