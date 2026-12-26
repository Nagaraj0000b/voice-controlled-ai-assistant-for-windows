"""Global Windows hotkey listener using native Win32 `RegisterHotKey`.

Registers system-wide shortcuts without requiring Administrator privileges:
- `Ctrl + Shift + Space`: Toggle microphone mute / push-to-talk from any app.
- `Ctrl + Alt + Backspace`: Emergency Kill Switch (halts automation immediately).
"""

from __future__ import annotations

import ctypes
import logging
import os
import threading
from typing import Any, Callable

logger = logging.getLogger(__name__)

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

_HOTKEY_NAMES: dict[int, str] = {
    HOTKEY_TOGGLE_MIC: "toggle_mic",
    HOTKEY_EMERGENCY_STOP: "emergency_stop",
}

user32: Any = None
kernel32: Any = None

if os.name == "nt":
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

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
    """Background Win32 message-pump thread delivering global hotkey events with callback isolation."""

    def __init__(self, on_hotkey: Callable[[str], None]) -> None:
        self._on_hotkey = on_hotkey
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()
        self.registered_hotkeys: dict[str, bool] = {
            "Ctrl+Shift+Space": False,
            "Ctrl+Alt+Backspace": False,
        }
        self._stats: dict[str, int] = {
            "toggle_mic_fired": 0,
            "emergency_stop_fired": 0,
            "unknown_id": 0,
            "callback_errors": 0,
        }

    def _dispatch_hotkey_id(self, hotkey_id: int) -> str | None:
        """Dispatch one `WM_HOTKEY` id safely without ever killing the pump thread on callback errors."""
        name = _HOTKEY_NAMES.get(int(hotkey_id))
        if name is None:
            with self._lock:
                self._stats["unknown_id"] += 1
            return None
        stat_key = "toggle_mic_fired" if name == "toggle_mic" else "emergency_stop_fired"
        with self._lock:
            self._stats[stat_key] += 1
        try:
            self._on_hotkey(name)
        except Exception:
            logger.exception("hotkeys.callback_failed hotkey=%s", name)
            with self._lock:
                self._stats["callback_errors"] += 1
        return name

    def start(self) -> None:
        """Start the Win32 hotkey message-loop thread and wait briefly for registration."""
        if os.name != "nt" or user32 is None or kernel32 is None:
            return
        if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("PILL_FORCE_HOOKS") != "1":
            return
        with self._lock:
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
        with self._lock:
            tid = self._thread_id
            thread = self._thread
        if tid and user32 is not None:
            user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
        if thread and thread.is_alive():
            thread.join(timeout=1.5)
        with self._lock:
            self._thread = None
            self._thread_id = None
            self.registered_hotkeys = {
                "Ctrl+Shift+Space": False,
                "Ctrl+Alt+Backspace": False,
            }

    def _run_loop(self) -> None:
        """Register Win32 global hotkeys and pump `WM_HOTKEY` messages until shutdown."""
        from ctypes import wintypes

        tid = int(kernel32.GetCurrentThreadId())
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
        with self._lock:
            self._thread_id = tid
            self.registered_hotkeys = {
                "Ctrl+Shift+Space": ok_mic,
                "Ctrl+Alt+Backspace": ok_kill,
            }
        self._ready.set()

        if not ok_mic and not ok_kill:
            logger.warning("hotkeys.none_registered exiting pump thread")
            return

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    self._dispatch_hotkey_id(int(msg.wParam))
        finally:
            if ok_mic:
                user32.UnregisterHotKey(None, HOTKEY_TOGGLE_MIC)
            if ok_kill:
                user32.UnregisterHotKey(None, HOTKEY_EMERGENCY_STOP)
            with self._lock:
                self.registered_hotkeys = {
                    "Ctrl+Shift+Space": False,
                    "Ctrl+Alt+Backspace": False,
                }

    def debug_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": bool(self._thread is not None and self._thread.is_alive()),
                "registered_hotkeys": dict(self.registered_hotkeys),
                "stats": dict(self._stats),
            }

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"[GlobalHotkeys] running={snap['running']} reg={snap['registered_hotkeys']} "
            f"mic={s['toggle_mic_fired']} estop={s['emergency_stop_fired']} "
            f"unk={s['unknown_id']} cb_err={s['callback_errors']}"
        )
