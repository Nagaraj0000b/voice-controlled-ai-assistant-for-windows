"""Daily-driver Win32 + UIA + Multi-Browser + Click-Through Overlay controller.

v0.3 upgrades:
- Registry-resolved multi-browser `open_url` & `web_search` (`edge`, `chrome`,
  `brave`, `firefox`, `default`) via `subprocess.Popen(shell=False)`.
- Taskbar, Desktop & Active-Window UI Automation (`scope="all"|"taskbar"|"desktop"|"active_window"`).
- Instant hover cursor inspection (`get_cursor_info` via `ElementFromPoint`) and
  `mouse_click(at_cursor=True)` (clicking where the user is hovering right now!).
- Native click-through screen drawing (`draw_on_screen`) over ALL windows + taskbar,
  plus automatic 350 ms visual click ripple feedback.
- `manage_window` (`center`, `minimize_others`, 4-corner snaps), `file_action`,
  `get_system_info` (`psutil`), and protected `run_command`.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any
from urllib.parse import quote_plus
import winreg

import psutil

from .desktop_session import attach_thread_to_input_desktop
from .input_guard import (
    ElevatedWindowBlockedError,
    InputGuard,
    is_current_process_elevated,
    is_hwnd_elevated,
    is_point_blocked_by_elevated_window,
)
from .schemas import (
    ClickUiElementArgs,
    ClipboardActionArgs,
    CloseWindowArgs,
    DrawOnScreenArgs,
    FileActionArgs,
    FocusWindowArgs,
    InspectUiArgs,
    KeyboardHotkeyArgs,
    KeyboardTypeArgs,
    LaunchAppArgs,
    ListWindowsArgs,
    ManageWindowArgs,
    MediaControlArgs,
    MonitorInfo,
    MouseClickArgs,
    MouseMoveDragArgs,
    MouseScrollArgs,
    OpenUrlArgs,
    OpenWindowsSettingArgs,
    OrganizeWindowsArgs,
    RunCommandArgs,
    SystemPowerArgs,
    UiaSetValueArgs,
    WebSearchArgs,
    WindowInfo,
    is_safe_app_uri,
)
from .screen_capture import ScreenCaptureService
from .screen_overlay import COLOR_PALETTE, OverlayShape, ScreenOverlayService, resolve_color
from .uia_inspector import UIAutomationEngine


# ---------------------------------------------------------------------------
# Win32 Constants & 64-bit-Safe Structures
# ---------------------------------------------------------------------------

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
DWMWA_CLOAKED = 14

SW_SHOWNORMAL = 1
SW_SHOWMAXIMIZED = 3
SW_SHOW = 5
SW_MINIMIZE = 6
SW_RESTORE = 9
WM_CLOSE = 0x0010

HWND_TOPMOST = ctypes.c_void_p(-1)
HWND_NOTOPMOST = ctypes.c_void_p(-2)
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_SHOWWINDOW = 0x0040

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
WHEEL_DELTA = 120

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

VK_MAP: dict[str, int] = {
    "backspace": 0x08, "bksp": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "ctrl": 0x11, "control": 0x11, "alt": 0x12, "menu": 0x12,
    "pause": 0x13, "capslock": 0x14, "esc": 0x1B, "escape": 0x1B, "space": 0x20,
    "pageup": 0x21, "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22, "end": 0x23,
    "home": 0x24, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "printscreen": 0x2C, "prtsc": 0x2C, "insert": 0x2D, "ins": 0x2D,
    "delete": 0x2E, "del": 0x2E, "win": 0x5B, "windows": 0x5B, "lwin": 0x5B,
    "rwin": 0x5C, "meta": 0x5B, "super": 0x5B, "volume_mute": 0xAD,
    "volume_down": 0xAE, "volume_up": 0xAF, "media_next": 0xB0, "media_prev": 0xB1,
    "media_stop": 0xB2, "media_play_pause": 0xB3, "plus": 0xBB, "equal": 0xBB,
    "=": 0xBB, "comma": 0xBC, ",": 0xBC, "minus": 0xBD, "-": 0xBD, "period": 0xBE,
    ".": 0xBE, "slash": 0xBF, "/": 0xBF, "grave": 0xC0, "`": 0xC0, "[": 0xDB,
    "\\": 0xDC, "]": 0xDD, "'": 0xDE,
}
for _i in range(1, 25):
    VK_MAP[f"f{_i}"] = 0x6F + _i
for _ch in "abcdefghijklmnopqrstuvwxyz":
    VK_MAP[_ch] = ord(_ch.upper())
for _d in "0123456789":
    VK_MAP[_d] = ord(_d)

EXTENDED_VKS: frozenset[int] = frozenset({
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E,
    0x5B, 0x5C, 0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB2, 0xB3,
})
MODIFIER_VKS: tuple[int, ...] = (0x10, 0x11, 0x12, 0x5B, 0x5C)

APP_ALIASES: dict[str, str] = {
    "notepad": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "windows calculator": "calc.exe",
    "explorer": "explorer.exe",
    "file explorer": "explorer.exe",
    "windows explorer": "explorer.exe",
    "files": "explorer.exe",
    "paint": "mspaint.exe",
    "mspaint": "mspaint.exe",
    "ms paint": "mspaint.exe",
    "microsoft paint": "mspaint.exe",
    "chrome": "chrome.exe",
    "google chrome": "chrome.exe",
    "edge": "msedge.exe",
    "ms edge": "msedge.exe",
    "microsoft edge": "msedge.exe",
    "brave": "brave.exe",
    "brave browser": "brave.exe",
    "firefox": "firefox.exe",
    "mozilla firefox": "firefox.exe",
    "vscode": "code",
    "vs code": "code",
    "visual studio code": "code",
    "terminal": "wt.exe",
    "windows terminal": "wt.exe",
    "wt": "wt.exe",
    "cmd": "cmd.exe",
    "command prompt": "cmd.exe",
    "powershell": "powershell.exe",
    "windows powershell": "powershell.exe",
    "task manager": "taskmgr.exe",
    "taskmgr": "taskmgr.exe",
    "control panel": "control.exe",
    "device manager": "devmgmt.msc",
    "settings": "ms-settings:",
    "windows settings": "ms-settings:",
    "system settings": "ms-settings:",
    "windows security": "windowsdefender:",
    "windows defender": "windowsdefender:",
    "defender": "windowsdefender:",
    "spotify": "spotify:",
    "snipping tool": "ms-screenclip:",
    "snip": "ms-screenclip:",
    "snip and sketch": "ms-screenclip:",
    "snip & sketch": "ms-screenclip:",
    "store": "ms-windows-store:",
    "microsoft store": "ms-windows-store:",
    "ms store": "ms-windows-store:",
    "windows store": "ms-windows-store:",
    "clock": "ms-clock:",
    "alarms": "ms-clock:",
    "alarms & clock": "ms-clock:",
    "photos": "ms-photos:",
    "microsoft photos": "ms-photos:",
    "word": "winword.exe",
    "microsoft word": "winword.exe",
    "excel": "excel.exe",
    "microsoft excel": "excel.exe",
    "powerpoint": "powerpnt.exe",
    "microsoft powerpoint": "powerpnt.exe",
    "outlook": "outlook.exe",
    "microsoft outlook": "outlook.exe",
    "onenote": "onenote.exe",
    "microsoft onenote": "onenote.exe",
}

_SHELL_EXECUTE_ERROR_MESSAGES: dict[int, str] = {
    0: "out of memory or resources",
    2: "file or application not found",
    3: "path not found",
    5: "access denied",
    8: "not enough memory",
    11: "invalid executable format",
    26: "sharing violation",
    27: "incomplete or invalid file association",
    28: "DDE transaction timed out",
    29: "DDE transaction failed",
    30: "DDE busy",
    31: "no application is associated with this file or URI scheme",
    32: "required DLL not found",
}

_WINDOWS_DRIVE_PATH_RE = re.compile(r"^[a-zA-Z]:[\\/]")
_UNINSTALL_KEYWORDS: tuple[str, ...] = ("uninstall", "readme", "release notes", "help", "manual", "website")
_APP_DISCOVERY_LOCK = threading.Lock()
_START_MENU_CACHE: tuple[float, list[tuple[str, str]]] = (0.0, [])
_APPS_FOLDER_CACHE: tuple[float, list[tuple[str, str]]] = (0.0, [])
_START_MENU_CACHE_TTL_S = 120.0
_APPS_FOLDER_CACHE_TTL_S = 300.0

BROWSER_SPECS: dict[str, dict[str, Any]] = {
    "edge": {"exe": "msedge.exe", "incognito": "--inprivate", "new_window": "--new-window", "proc": "msedge.exe"},
    "chrome": {"exe": "chrome.exe", "incognito": "--incognito", "new_window": "--new-window", "proc": "chrome.exe"},
    "brave": {"exe": "brave.exe", "incognito": "--incognito", "new_window": "--new-window", "proc": "brave.exe"},
    "firefox": {"exe": "firefox.exe", "incognito": "-private-window", "new_window": "-new-window", "proc": "firefox.exe"},
}

SEARCH_ENGINE_URLS: dict[str, str] = {
    "google": "https://www.google.com/search?q={q}",
    "youtube": "https://www.youtube.com/results?search_query={q}",
    "github": "https://github.com/search?q={q}",
    "maps": "https://www.google.com/maps/search/{q}",
    "perplexity": "https://www.perplexity.ai/search?q={q}",
}

CF_DIB = 8

WINDOWS_SETTINGS_URIS: dict[str, str] = {
    "home": "ms-settings:",
    "display": "ms-settings:display",
    "sound": "ms-settings:sound",
    "bluetooth": "ms-settings:bluetooth",
    "wifi": "ms-settings:network-wifi",
    "network": "ms-settings:network-status",
    "ethernet": "ms-settings:network-ethernet",
    "apps": "ms-settings:appsfeatures",
    "defaultapps": "ms-settings:defaultapps",
    "startup": "ms-settings:startupapps",
    "privacy": "ms-settings:privacy",
    "camera": "ms-settings:privacy-webcam",
    "microphone": "ms-settings:privacy-microphone",
    "update": "ms-settings:windowsupdate",
    "personalization": "ms-settings:personalization",
    "colors": "ms-settings:colors",
    "themes": "ms-settings:themes",
    "taskbar": "ms-settings:taskbar",
    "battery": "ms-settings:batterysaver",
    "power": "ms-settings:powersleep",
    "storage": "ms-settings:storagesense",
    "multitasking": "ms-settings:multitasking",
    "notifications": "ms-settings:notifications",
    "about": "ms-settings:about",
    "accessibility": "ms-settings:easeofaccess-display",
    "datetime": "ms-settings:dateandtime",
    "mouse": "ms-settings:mousetouchpad",
    "keyboard": "ms-settings:easeofaccess-keyboard",
    "clipboard": "ms-settings:clipboard",
}

_CONSOLE_PROCESS_NAMES: frozenset[str] = frozenset(
    {"cmd.exe", "powershell.exe", "pwsh.exe", "wt.exe", "windowsterminal.exe", "conhost.exe"}
)


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("_union",)
    _fields_ = [("type", wintypes.DWORD), ("_union", _INPUT_UNION)]


class RECT(ctypes.Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG), ("right", wintypes.LONG), ("bottom", wintypes.LONG)]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]


# ---------------------------------------------------------------------------
# Explicit 64-bit Win32 Function Signatures
# ---------------------------------------------------------------------------

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
powrprof = ctypes.WinDLL("powrprof", use_last_error=True)

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.EnumDesktopWindows.argtypes = [ctypes.c_void_p, WNDENUMPROC, wintypes.LPARAM]
user32.EnumDesktopWindows.restype = wintypes.BOOL
user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
user32.OpenInputDesktop.restype = ctypes.c_void_p
user32.CloseDesktop.argtypes = [ctypes.c_void_p]
user32.CloseDesktop.restype = wintypes.BOOL
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.IsZoomed.argtypes = [wintypes.HWND]
user32.IsZoomed.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = wintypes.LONG
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.BringWindowToTop.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [
    wintypes.HWND, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.SetCursorPos.restype = wintypes.BOOL
user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.MonitorFromPoint.argtypes = [POINT, wintypes.DWORD]
user32.MonitorFromPoint.restype = wintypes.HMONITOR
user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = wintypes.BOOL
user32.LockWorkStation.argtypes = []
user32.LockWorkStation.restype = wintypes.BOOL
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = ctypes.c_void_p
user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
user32.SetClipboardData.restype = ctypes.c_void_p

kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = ctypes.c_void_p
kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [
    ctypes.c_void_p, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
kernel32.GlobalFree.restype = ctypes.c_void_p

dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

shell32.ShellExecuteW.argtypes = [
    wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int
]
shell32.ShellExecuteW.restype = ctypes.c_void_p

powrprof.SetSuspendState.argtypes = [wintypes.BOOLEAN, wintypes.BOOLEAN, wintypes.BOOLEAN]
powrprof.SetSuspendState.restype = wintypes.BOOLEAN


def enable_per_monitor_dpi_awareness() -> bool:
    try:
        return bool(user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    except Exception:
        return False


def normalized_to_pixel(norm_x: int, norm_y: int, monitor: MonitorInfo) -> tuple[int, int]:
    clamped_x = max(0, min(1000, norm_x))
    clamped_y = max(0, min(1000, norm_y))
    px = monitor.left + int(round((clamped_x / 1000.0) * max(1, monitor.width - 1)))
    py = monitor.top + int(round((clamped_y / 1000.0) * max(1, monitor.height - 1)))
    return px, py


def pixel_to_virtual_absolute(
    px: int, py: int, vleft: int, vtop: int, vwidth: int, vheight: int
) -> tuple[int, int]:
    denom_x = max(1, vwidth - 1)
    denom_y = max(1, vheight - 1)
    abs_x = int(round(((px - vleft) * 65535.0) / denom_x))
    abs_y = int(round(((py - vtop) * 65535.0) / denom_y))
    return max(0, min(65535, abs_x)), max(0, min(65535, abs_y))


def _normalize_app_key(raw: str) -> str:
    """Normalize an application query or display name for fuzzy/alias lookup.

    Parameters
    ----------
    raw:
        Raw app name, filename, or shortcut stem (e.g. ``"Microsoft_Store"``).

    Returns
    -------
    str
        Lowercased, whitespace-collapsed key with hyphens/underscores folded to spaces.
    """
    cleaned = raw.strip().lower()
    if cleaned.endswith((".exe", ".lnk")):
        cleaned = cleaned[:-4]
    return " ".join(re.sub(r"[_-]+", " ", cleaned).split())


def _is_protocol_uri(target: str) -> bool:
    """Return True if `target` looks like a URI scheme rather than a Windows drive path."""
    return ":" in target and not bool(_WINDOWS_DRIVE_PATH_RE.match(target))


def _describe_shell_execute_error(code: int) -> str:
    """Return a concise Win32 `ShellExecuteW` error description including numeric code."""
    reason = _SHELL_EXECUTE_ERROR_MESSAGES.get(code)
    return f"code {code}: {reason}" if reason else f"code {code}"


def _score_app_match(query_key: str, candidate_name: str) -> int:
    """Score how closely a Start Menu / AppsFolder display name matches `query_key`.

    Strategy
    --------
    Prefers exact normalized matches, then prefix matches, then whole-word token
    containment, and finally substring matches, while penalizing uninstaller/help
    shortcuts unless explicitly requested by the query.

    Parameters
    ----------
    query_key:
        Normalized user/model app name.
    candidate_name:
        Raw display name of a Start Menu shortcut or installed UWP/MSIX app.

    Returns
    -------
    int
        Match score (0 means no match; higher is better).
    """
    cand_key = _normalize_app_key(candidate_name)
    if not query_key or not cand_key:
        return 0
    if any(kw in cand_key for kw in _UNINSTALL_KEYWORDS) and not any(kw in query_key for kw in _UNINSTALL_KEYWORDS):
        return 0
    if cand_key == query_key:
        return 100
    if cand_key.startswith(f"{query_key} ") or cand_key.startswith(query_key):
        return max(75, 90 - min(15, len(cand_key) - len(query_key)))
    q_tokens = query_key.split()
    c_tokens = cand_key.split()
    if q_tokens and all(tok in c_tokens for tok in q_tokens):
        return max(65, 80 - abs(len(c_tokens) - len(q_tokens)) * 3)
    if len(query_key) >= 3 and query_key in cand_key:
        return max(40, 60 - min(20, len(cand_key) - len(query_key)))
    return 0


def resolve_app_executable(exe_name: str) -> str | None:
    """Resolve an executable name or path via direct check, Registry `App Paths`, and `PATH`.

    Parameters
    ----------
    exe_name:
        Executable name (with or without ``.exe``) or explicit local file path.

    Returns
    -------
    str | None
        Absolute path to the executable if found, otherwise ``None``.
    """
    cleaned = exe_name.strip().strip('"')
    if not cleaned or _is_protocol_uri(cleaned):
        return None

    expanded = os.path.expandvars(cleaned)
    if Path(expanded).is_file():
        return str(Path(expanded))

    candidates = [cleaned]
    if "\\" not in cleaned and "/" not in cleaned and not cleaned.lower().endswith(".exe"):
        candidates.append(f"{cleaned}.exe")

    for cand in candidates:
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{cand}") as key:
                    val, _ = winreg.QueryValueEx(key, None)
                    if val:
                        resolved_val = os.path.expandvars(str(val).strip().strip('"'))
                        if Path(resolved_val).is_file():
                            return resolved_val
            except OSError:
                continue
        found_on_path = shutil.which(cand)
        if found_on_path:
            return found_on_path
    return None


def _get_start_menu_shortcuts() -> list[tuple[str, str]]:
    """Return a TTL-cached list of `(display_name, lnk_path)` entries from Windows Start Menu."""
    global _START_MENU_CACHE
    now = time.monotonic()
    with _APP_DISCOVERY_LOCK:
        cached_at, cached_items = _START_MENU_CACHE
        if cached_items and (now - cached_at) < _START_MENU_CACHE_TTL_S:
            return cached_items

    roots = [
        Path(os.environ.get("ProgramData", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
    ]
    items: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for entry in root.rglob("*.lnk"):
                full = str(entry)
                low = full.lower()
                if low in seen_paths:
                    continue
                seen_paths.add(low)
                items.append((entry.stem, full))
        except OSError:
            continue

    with _APP_DISCOVERY_LOCK:
        _START_MENU_CACHE = (now, items)
    return items


def resolve_start_menu_shortcut(query: str) -> tuple[str, str] | None:
    """Resolve an application display name to an installed Start Menu `.lnk` shortcut.

    Parameters
    ----------
    query:
        Display name of the application (e.g. ``"Visual Studio Code"``, ``"OBS Studio"``).

    Returns
    -------
    tuple[str, str] | None
        ``(shortcut_name, full_lnk_path)`` for the highest-scoring match, or ``None``.
    """
    q_key = _normalize_app_key(query)
    if not q_key:
        return None
    best: tuple[int, str, str] | None = None
    for name, path in _get_start_menu_shortcuts():
        score = _score_app_match(q_key, name)
        if score > 0 and (best is None or score > best[0]):
            best = (score, name, path)
    return (best[1], best[2]) if best else None


def _enumerate_apps_folder_com() -> list[tuple[str, str]]:
    """Enumerate installed Windows Start/UWP/MSIX apps from `shell:AppsFolder` via COM.

    Runs in an STA-safe fashion so it never conflicts with threads already initialized
    as MTA by `pycaw` or UI Automation.

    Returns
    -------
    list[tuple[str, str]]
        List of ``(display_name, aumid_or_shell_path)`` pairs.
    """
    result: list[tuple[str, str]] = []

    def _run_sta() -> None:
        import comtypes
        import comtypes.client

        co_inited = False
        try:
            comtypes.CoInitialize()
            co_inited = True
        except OSError:
            # Thread already initialized in another apartment mode; attempt COM call anyway.
            co_inited = False
        try:
            shell_app = comtypes.client.CreateObject("Shell.Application")
            folder = shell_app.NameSpace("shell:AppsFolder")
            if folder is None:
                return
            for item in folder.Items():
                name = str(getattr(item, "Name", "") or "").strip()
                path = str(getattr(item, "Path", "") or "").strip()
                if name and path:
                    result.append((name, path))
        except Exception:
            return
        finally:
            if co_inited:
                try:
                    comtypes.CoUninitialize()
                except Exception:
                    pass

    # Execute on a dedicated short-lived STA thread to guarantee apartment isolation.
    worker = threading.Thread(target=_run_sta, name="appsfolder-enum", daemon=True)
    worker.start()
    worker.join(timeout=4.0)
    return result


def resolve_installed_app_aumid(query: str) -> tuple[str, str] | None:
    """Resolve an application display name to its `shell:AppsFolder` AUMID/path (TTL-cached).

    Covers Microsoft Store / UWP / MSIX apps (such as Microsoft Store, Photos, WhatsApp,
    Xbox, Phone Link, Sticky Notes, Camera, and Media Player) that do not appear in
    ``PATH`` or Registry ``App Paths``.

    Parameters
    ----------
    query:
        Display name of the application (e.g. ``"Microsoft Store"``).

    Returns
    -------
    tuple[str, str] | None
        ``(display_name, aumid)`` for the best match, or ``None`` if not installed.
    """
    global _APPS_FOLDER_CACHE
    q_key = _normalize_app_key(query)
    if not q_key:
        return None

    now = time.monotonic()
    with _APP_DISCOVERY_LOCK:
        cached_at, cached_items = _APPS_FOLDER_CACHE
        if cached_items and (now - cached_at) < _APPS_FOLDER_CACHE_TTL_S:
            items = cached_items
        else:
            items = []

    if not items:
        items = _enumerate_apps_folder_com()
        if items:
            with _APP_DISCOVERY_LOCK:
                _APPS_FOLDER_CACHE = (now, items)

    best: tuple[int, str, str] | None = None
    for name, aumid in items:
        score = _score_app_match(q_key, name)
        if score > 0 and (best is None or score > best[0]):
            best = (score, name, aumid)
    return (best[1], best[2]) if best else None


def resolve_user_folder(path_or_alias: str) -> Path:
    """Resolve friendly user folder aliases (`downloads`, `desktop`, etc.) or explicit paths."""
    home = Path.home()
    aliases = {
        "home": home,
        "desktop": home / "Desktop",
        "downloads": home / "Downloads",
        "documents": home / "Documents",
        "pictures": home / "Pictures",
        "videos": home / "Videos",
        "music": home / "Music",
    }
    key = path_or_alias.strip().lower()
    if key in aliases:
        return aliases[key]
    return Path(os.path.expandvars(path_or_alias.strip())).expanduser()


class Win32Controller:
    """Daily-driver Windows automation, UI Automation, browser, and overlay controller."""

    def __init__(
        self,
        screen_service: ScreenCaptureService | None = None,
        uia_engine: UIAutomationEngine | None = None,
        overlay_service: ScreenOverlayService | None = None,
        input_guard: InputGuard | None = None,
        input_arbiter: Any = None,
    ) -> None:
        enable_per_monitor_dpi_awareness()
        self.screen = screen_service or ScreenCaptureService()
        self.uia = uia_engine or UIAutomationEngine()
        self.overlay = overlay_service or ScreenOverlayService()
        self.input_guard = input_guard or InputGuard()
        self.input_arbiter = input_arbiter
        self._lease_local = threading.local()
        self._action_speed: str = "balanced"  # deliberate | balanced | fast
        self._show_ghost_cursor: bool = True
        self._abort_event = threading.Event()
        self._input_lock = threading.Lock()
        self._audio_local = threading.local()

    def set_action_speed(self, speed: str) -> None:
        """Configure physical input pacing (`deliberate`, `balanced`, `fast`) decoupled from Model speed."""
        s = (speed or "balanced").strip().lower()
        if s in ("deliberate", "balanced", "fast"):
            self._action_speed = s

    def set_show_ghost_cursor(self, enabled: bool) -> None:
        """Toggle the Skydive-style non-interactive Ghost Agent Cursor on the transparent overlay."""
        self._show_ghost_cursor = bool(enabled)
        if not self._show_ghost_cursor:
            self.overlay.clear_agent_cursor()

    def independent_pointer_action(
        self, monitor: MonitorInfo, px: int, py: int, *, operation: str,
        text: str = "", replace: bool = False, direction: str = "", amount: int = 1,
    ) -> dict[str, Any] | None:
        """Move the virtual agent pointer or operate a UIA control without host input."""
        self._assert_input_fence()
        if operation == "move":
            result = {"method": "virtual_cursor", "pixel_x": px, "pixel_y": py,
                      "independent": True, "verified": True}
        else:
            result = self.uia.act_at_point(
                px, py, operation=operation, text=text, replace=replace,
                direction=direction, amount=amount, before_effect=self._assert_input_fence,
            )
        if result is not None and self._show_ghost_cursor:
            self.overlay.set_agent_cursor(monitor, px, py, operation)
        return result

    def _pacing_timings(self, dist_px: float = 600.0) -> tuple[float, float, int]:
        """Return Fitts-law `(move_duration_s, click_delay_s, move_steps)` calibrated at 600 px."""
        if self._action_speed == "fast":
            return 0.0, 0.006, 1
        d = max(0.0, float(dist_px))
        if self._action_speed == "deliberate":
            if d < 8.0:
                return 0.0, 0.11, 1
            dur = max(0.055, min(0.260, 0.165 * math.log2(1.0 + d / 600.0)))
            steps = max(5, min(18, int(round(dur / 0.014))))
            return dur, 0.11, steps
        if d < 8.0:
            return 0.0, 0.025, 1
        dur = max(0.012, min(0.090, 0.048 * math.log2(1.0 + d / 600.0)))
        steps = max(2, min(8, int(round(dur / 0.011))))
        return dur, 0.025, steps

    def _move_cursor_paced(self, px: int, py: int, monitor: MonitorInfo | None = None, label: str = "") -> None:
        """Move cursor to `(px, py)` with Fitts-law ease-out pacing, preemption, and Ghost Cursor."""
        pt = POINT(0, 0)
        got_cur = bool(user32.GetCursorPos(ctypes.byref(pt)))
        sx, sy = (int(pt.x), int(pt.y)) if got_cur else (px, py)
        dist_px = math.hypot(px - sx, py - sy) if got_cur else 600.0
        move_dur, _click_delay, steps = self._pacing_timings(dist_px)
        if steps <= 1 or move_dur <= 0.0:
            if self.input_arbiter is not None and self.input_arbiter.is_preempted:
                raise RuntimeError("Paused before physical pointer input.")
            self._move_cursor_exact(px, py)
            if self._show_ghost_cursor and monitor is not None:
                self.overlay.set_agent_cursor(monitor, px, py, label)
            return

        step_sleep = move_dur / float(steps)
        for idx in range(1, steps + 1):
            self._assert_input_fence()
            if self.input_arbiter is not None and self.input_arbiter.is_preempted:
                raise RuntimeError("Paused before physical pointer input.")
            t = idx / float(steps)
            ease = 1.0 - (1.0 - t) ** 2
            cx = int(round(sx + (px - sx) * ease))
            cy = int(round(sy + (py - sy) * ease))
            self._move_cursor_exact(cx, cy)
            if self._show_ghost_cursor and monitor is not None and (idx == steps or idx % 3 == 0):
                self.overlay.set_agent_cursor(monitor, cx, cy, label)
            time.sleep(step_sleep)

    def detect_default_browser(self) -> str:
        """Detect the user's real default Windows HTTP(S) browser from the registry (never blindly assuming Edge)."""
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
            ) as key:
                prog_id, _ = winreg.QueryValueEx(key, "ProgId")
            low = str(prog_id or "").lower()
            if "chrome" in low:
                return "chrome"
            if "brave" in low:
                return "brave"
            if "firefox" in low:
                return "firefox"
            if "edge" in low:
                return "edge"
        except Exception:
            pass
        for candidate in ("chrome", "edge", "brave", "firefox"):
            if resolve_app_executable(BROWSER_SPECS[candidate]["exe"]):
                return candidate
        return "edge"

    def set_active_generation(self, generation: int | None) -> None:
        """Bind or clear the active lease generation enforced before every host OS input."""
        self._lease_local.generation = generation

    def _assert_input_fence(self) -> None:
        """Verify abort latch and active InputGuard generation before emitting any host input."""
        if self._abort_event.is_set():
            raise RuntimeError("Execution halted by Emergency Stop.")
        generation = getattr(self._lease_local, "generation", None)
        if generation is not None:
            self.input_guard.assert_valid(generation)

    def _assert_not_elevated_target(
        self,
        *,
        px: int | None = None,
        py: int | None = None,
        hwnd: int | None = None,
    ) -> None:
        """Fail fast when Windows UIPI blocks unelevated input to an Administrator window."""
        if is_current_process_elevated():
            return
        if px is not None and py is not None and is_point_blocked_by_elevated_window(px, py):
            raise ElevatedWindowBlockedError("An elevated (Administrator) window blocked input.")
        if hwnd and is_hwnd_elevated(hwnd):
            raise ElevatedWindowBlockedError("An elevated (Administrator) window blocked input.")

    # ------------------------------------------------------------------
    # Emergency Stop & Cleanup
    # ------------------------------------------------------------------

    def emergency_stop(self) -> dict[str, Any]:
        self._abort_event.set()
        failures = self.input_guard.release_all_owned()
        self.overlay.clear()
        return {"emergency_stopped": True, "modifiers_released": len(failures) == 0, "release_failures": failures}

    def clear_emergency_stop(self) -> None:
        self._abort_event.clear()

    def release_all_modifiers(self) -> None:
        """Release ONLY keys/buttons owned by this run via InputGuard (never clobber user-held keys)."""
        self.input_guard.release_all_owned()

    # ------------------------------------------------------------------
    # Cached WASAPI Audio Endpoint
    # ------------------------------------------------------------------

    def _get_endpoint_volume(self) -> Any:
        ev = getattr(self._audio_local, "endpoint_volume", None)
        if ev is not None:
            return ev
        import comtypes
        from pycaw.pycaw import AudioUtilities

        comtypes.CoInitialize()
        speakers = AudioUtilities.GetSpeakers()
        ev = getattr(speakers, "EndpointVolume", None)
        if ev is None:
            from pycaw.pycaw import IAudioEndpointVolume

            interface = speakers.Activate(IAudioEndpointVolume._iid_, comtypes.CLSCTX_ALL, None)
            ev = ctypes.cast(interface, ctypes.POINTER(IAudioEndpointVolume))
        self._audio_local.endpoint_volume = ev
        return ev

    def _get_audio_state(self) -> tuple[int | None, bool | None]:
        try:
            ev = self._get_endpoint_volume()
            return int(round(float(ev.GetMasterVolumeLevelScalar()) * 100)), bool(ev.GetMute())
        except Exception:
            self._audio_local.endpoint_volume = None
            return None, None

    def _set_audio_volume(self, percent: int) -> tuple[int, bool]:
        ev = self._get_endpoint_volume()
        scalar = max(0.0, min(1.0, percent / 100.0))
        ev.SetMasterVolumeLevelScalar(scalar, None)
        if percent > 0 and bool(ev.GetMute()):
            ev.SetMute(0, None)
        return int(round(float(ev.GetMasterVolumeLevelScalar()) * 100)), bool(ev.GetMute())

    def _toggle_mute_direct(self) -> tuple[int, bool]:
        ev = self._get_endpoint_volume()
        new_mute = 0 if bool(ev.GetMute()) else 1
        ev.SetMute(new_mute, None)
        return int(round(float(ev.GetMasterVolumeLevelScalar()) * 100)), bool(new_mute)

    # ------------------------------------------------------------------
    # Internal Win32 Helpers
    # ------------------------------------------------------------------

    def _get_process_name(self, pid: int) -> str:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return "unknown"
        try:
            buf_size = wintypes.DWORD(512)
            buf = ctypes.create_unicode_buffer(512)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_size)):
                return os.path.basename(buf.value)
            return "unknown"
        finally:
            kernel32.CloseHandle(handle)

    def _is_cloaked(self, hwnd: int) -> bool:
        cloaked = wintypes.DWORD(0)
        hr = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        return hr == 0 and cloaked.value != 0

    def _get_work_area(self, monitor: MonitorInfo) -> tuple[int, int, int, int]:
        pt = POINT(monitor.left + monitor.width // 2, monitor.top + monitor.height // 2)
        hmon = user32.MonitorFromPoint(pt, 2)
        if hmon:
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                w = mi.rcWork.right - mi.rcWork.left
                h = mi.rcWork.bottom - mi.rcWork.top
                if w > 0 and h > 0:
                    return mi.rcWork.left, mi.rcWork.top, w, h
        return monitor.left, monitor.top, monitor.width, monitor.height

    def _get_active_hwnd(self) -> int:
        attach_thread_to_input_desktop()
        return int(user32.GetForegroundWindow() or 0)

    def _get_window_title(self, hwnd: int) -> str:
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value.strip()

    def _force_foreground(self, hwnd: int) -> bool:
        attach_thread_to_input_desktop()
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        fg_hwnd = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.ShowWindow(hwnd, SW_SHOW)
            if user32.SetForegroundWindow(hwnd):
                return True
            alt_down = INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0x12, dwFlags=0))
            alt_up = INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0x12, dwFlags=KEYEVENTF_KEYUP))
            user32.SendInput(2, (INPUT * 2)(alt_down, alt_up), ctypes.sizeof(INPUT))
            return bool(user32.SetForegroundWindow(hwnd))
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)

    def _resolve_window(self, hwnd: int | None, title_or_process: str | None) -> WindowInfo:
        windows = self.list_windows(ListWindowsArgs(max_results=50))
        if hwnd is not None:
            for win in windows:
                if win.hwnd == hwnd:
                    return win
            raise ValueError(f"Window handle {hwnd} not found among visible windows.")
        if title_or_process:
            needle = title_or_process.strip().lower()
            for win in windows:
                if win.title.lower() == needle or win.process_name.lower() == needle:
                    return win
            for win in windows:
                if needle in win.title.lower() or needle in win.process_name.lower():
                    return win
            # Tier 3: Token-overlap fuzzy match (handles reordered browser tab titles like
            # "YouTube - Video Title" vs "Video Title - YouTube - Google Chrome").
            stop = {"the", "and", "for", "with", "window", "tab", "app", "page", "open"}
            q_tokens = [t for t in re.findall(r"[a-z0-9]{2,}", needle) if t not in stop]
            if q_tokens:
                best_win: WindowInfo | None = None
                best_score = 0.0
                for win in windows:
                    hay = f"{win.title} {win.process_name}".lower()
                    hay_tokens = set(re.findall(r"[a-z0-9]{2,}", hay))
                    hits = sum(1 for t in q_tokens if t in hay_tokens or t in hay)
                    if hits == 0:
                        continue
                    ratio = hits / float(len(q_tokens))
                    if hits >= 2 or ratio >= 0.5:
                        score = ratio + (0.05 * hits) + (0.05 if win.is_active else 0.0)
                        if score > best_score:
                            best_score = score
                            best_win = win
                if best_win is not None:
                    return best_win
            raise ValueError(f"No visible window matching '{title_or_process}'.")
        for win in windows:
            if win.is_active:
                return win
        if windows:
            return windows[0]
        raise ValueError("No active foreground window found.")

    def _move_cursor_exact(self, px: int, py: int) -> None:
        """Move cursor to `(px, py)` and verify landing within 2 px via `GetCursorPos`."""
        self._assert_input_fence()
        attach_thread_to_input_desktop()
        moved = bool(user32.SetCursorPos(px, py))
        needs_fallback = not moved
        if moved:
            pt = POINT(0, 0)
            if user32.GetCursorPos(ctypes.byref(pt)):
                if abs(int(pt.x) - int(px)) > 2 or abs(int(pt.y) - int(py)) > 2:
                    needs_fallback = True
        if needs_fallback:
            vleft = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
            vtop = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
            vwidth = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
            vheight = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
            abs_x, abs_y = pixel_to_virtual_absolute(px, py, vleft, vtop, vwidth, vheight)
            inp = INPUT(
                type=INPUT_MOUSE,
                mi=MOUSEINPUT(
                    dx=abs_x, dy=abs_y, dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
                ),
            )
            user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    def _monitor_for_point(self, px: int, py: int) -> MonitorInfo:
        monitors = self.screen.list_monitors()
        if not monitors:
            return MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
        for mon in monitors:
            if mon.left <= px < mon.left + mon.width and mon.top <= py < mon.top + mon.height:
                return mon
        return monitors[0]

    def _monitor_for_hwnd(self, hwnd: int) -> MonitorInfo:
        rect = RECT()
        if hwnd and user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return self._monitor_for_point((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
        return self.screen.get_monitor(1)

    def _collect_uia_targets(
        self, scope: str, title_or_process: str | None
    ) -> tuple[list[tuple[str, int]], MonitorInfo]:
        """Resolve `(source_label, hwnd)` pairs for `active_window`, `taskbar`, `desktop`, or `all`."""
        targets: list[tuple[str, int]] = []
        monitor = self.screen.get_monitor(1)

        if scope in ("active_window", "all"):
            try:
                win = self._resolve_window(None, title_or_process)
                targets.append((win.title, win.hwnd))
                monitor = self._monitor_for_hwnd(win.hwnd)
            except ValueError:
                pass

        if scope in ("taskbar", "all"):
            for tb_hwnd in self.uia.get_taskbar_hwnds():
                targets.append(("taskbar", tb_hwnd))

        if scope == "desktop":
            dhwnd = self.uia.get_desktop_hwnd()
            if dhwnd:
                targets.append(("desktop", dhwnd))

        return targets, monitor

    # ------------------------------------------------------------------
    # Window Management Tools
    # ------------------------------------------------------------------

    def list_windows(self, args: ListWindowsArgs) -> list[WindowInfo]:
        attach_thread_to_input_desktop()
        fg_hwnd = self._get_active_hwnd()
        query = args.filter_query.strip().lower() if args.filter_query else None
        results: list[WindowInfo] = []

        @WNDENUMPROC
        def _callback(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd) or self._is_cloaked(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            if (ex_style & WS_EX_TOOLWINDOW) and not (ex_style & WS_EX_APPWINDOW):
                return True
            title_buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, title_buf, length + 1)
            title = title_buf.value.strip()
            if not title or title == "Program Manager":
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            proc_name = self._get_process_name(int(pid.value))
            if query and query not in title.lower() and query not in proc_name.lower():
                return True
            rect = RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            width = max(0, rect.right - rect.left)
            height = max(0, rect.bottom - rect.top)
            if width == 0 and height == 0 and not user32.IsIconic(hwnd):
                return True
            results.append(
                WindowInfo(
                    hwnd=int(hwnd), title=title, process_name=proc_name, pid=int(pid.value),
                    is_active=(int(hwnd) == fg_hwnd), is_minimized=bool(user32.IsIconic(hwnd)),
                    is_maximized=bool(user32.IsZoomed(hwnd)), left=int(rect.left), top=int(rect.top),
                    width=width, height=height,
                )
            )
            return len(results) < args.max_results

        user32.EnumWindows(_callback, 0)
        if not results:
            hdesk = user32.OpenInputDesktop(0, False, 0x0041)
            if hdesk:
                try:
                    user32.EnumDesktopWindows(hdesk, _callback, 0)
                finally:
                    user32.CloseDesktop(hdesk)
        return results

    def focus_window(self, args: FocusWindowArgs) -> dict[str, Any]:
        target = self._resolve_window(args.hwnd, args.title_or_process)
        ok = self._force_foreground(target.hwnd)
        return {"focused": ok, "window": target.model_dump()}

    def manage_window(self, args: ManageWindowArgs) -> dict[str, Any]:
        target = self._resolve_window(args.hwnd, args.title_or_process)
        hwnd = target.hwnd
        action = args.action

        if action == "minimize":
            user32.ShowWindow(hwnd, SW_MINIMIZE)
        elif action == "maximize":
            user32.ShowWindow(hwnd, SW_SHOWMAXIMIZED)
        elif action == "restore":
            user32.ShowWindow(hwnd, SW_RESTORE)
        elif action == "minimize_others":
            minimized = 0
            for w in self.list_windows(ListWindowsArgs(max_results=50)):
                if w.hwnd != hwnd and not w.is_minimized and w.title != "Gemini Live":
                    user32.ShowWindow(w.hwnd, SW_MINIMIZE)
                    minimized += 1
            self._force_foreground(hwnd)
            return {"action": action, "kept_window": target.title, "minimized_count": minimized}
        elif action == "always_on_top":
            insert_after = HWND_TOPMOST if (args.topmost is not False) else HWND_NOTOPMOST
            user32.SetWindowPos(hwnd, insert_after, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
        else:
            monitor = self.screen.get_monitor(args.monitor_index)
            wl, wt, ww, wh = self._get_work_area(monitor)
            if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
                user32.ShowWindow(hwnd, SW_RESTORE)

            if action == "snap_left":
                nx, ny, nw, nh = wl, wt, ww // 2, wh
            elif action == "snap_right":
                nx, ny, nw, nh = wl + ww // 2, wt, ww - ww // 2, wh
            elif action == "snap_top_left":
                nx, ny, nw, nh = wl, wt, ww // 2, wh // 2
            elif action == "snap_top_right":
                nx, ny, nw, nh = wl + ww // 2, wt, ww - ww // 2, wh // 2
            elif action == "snap_bottom_left":
                nx, ny, nw, nh = wl, wt + wh // 2, ww // 2, wh - wh // 2
            elif action == "snap_bottom_right":
                nx, ny, nw, nh = wl + ww // 2, wt + wh // 2, ww - ww // 2, wh - wh // 2
            elif action == "center":
                nw, nh = int(ww * 0.72), int(wh * 0.78)
                nx, ny = wl + (ww - nw) // 2, wt + (wh - nh) // 2
            elif action == "move_resize":
                rx = args.x if args.x is not None else 100
                ry = args.y if args.y is not None else 100
                rw = args.width if args.width is not None else 600
                rh = args.height if args.height is not None else 600
                nx = wl + int(round((rx / 1000.0) * ww))
                ny = wt + int(round((ry / 1000.0) * wh))
                nw = max(200, int(round((rw / 1000.0) * ww)))
                nh = max(150, int(round((rh / 1000.0) * wh)))
            else:
                raise ValueError(f"Unsupported window action: {action}")

            user32.SetWindowPos(hwnd, None, nx, ny, nw, nh, SWP_NOZORDER | SWP_SHOWWINDOW)

        return {"action": action, "hwnd": hwnd, "title": target.title}

    def close_window(self, args: CloseWindowArgs) -> dict[str, Any]:
        target = self._resolve_window(args.hwnd, args.title_or_process)
        posted = bool(user32.PostMessageW(target.hwnd, WM_CLOSE, 0, 0))
        return {"closed_requested": posted, "hwnd": target.hwnd, "title": target.title}

    # ------------------------------------------------------------------
    # Multi-Browser URL, Web Search & App Launch
    # ------------------------------------------------------------------

    def _focus_open_browser(self, browser: str = "default") -> WindowInfo | None:
        """Find and focus an already-open visible browser window (preferring the active or requested browser)."""
        all_wins = self.list_windows(ListWindowsArgs(max_results=40))
        browser_procs = {spec["proc"].lower() for spec in BROWSER_SPECS.values()}
        preferred_proc = BROWSER_SPECS[browser]["proc"].lower() if browser in BROWSER_SPECS else None

        # 1. Prefer an already-active browser window (especially when browser == "default")
        for w in all_wins:
            pn = w.process_name.lower()
            if w.is_active and pn in browser_procs and (preferred_proc is None or pn == preferred_proc):
                return w if self._present_browser_window(w.hwnd) else None
        # 2. Match requested browser process
        if preferred_proc:
            for w in all_wins:
                if w.process_name.lower() == preferred_proc:
                    return w if self._present_browser_window(w.hwnd) else None
        # 3. Any open browser window
        if preferred_proc is None:
            for w in all_wins:
                if w.process_name.lower() in browser_procs:
                    return w if self._present_browser_window(w.hwnd) else None
        return None

    def _present_browser_window(self, hwnd: int) -> bool:
        """Show the requested browser maximized and confirm foreground ownership."""
        self._assert_input_fence()
        if not user32.IsZoomed(hwnd):
            user32.ShowWindow(hwnd, SW_SHOWMAXIMIZED)
        return self._force_foreground(hwnd) and self._get_active_hwnd() == hwnd

    def _wait_for_browser_window(self, browser: str, timeout_s: float = 5.0) -> WindowInfo | None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            self._assert_input_fence()
            win = self._focus_open_browser(browser)
            if win is not None:
                return win
            time.sleep(0.08)
        return None

    def open_url(self, args: OpenUrlArgs) -> dict[str, Any]:
        """Open an HTTP(S) URL in a browser OR dispatch an allowlisted Windows app protocol URI.

        Strategy
        --------
        - Allowlisted Windows app protocol URIs (e.g. ``ms-windows-store:``,
          ``ms-settings:display``, ``spotify:``) are dispatched directly to the Windows
          shell via ``ShellExecuteW`` so they open natively without triggering browser
          external-protocol confirmation dialogs or `same_tab` address-bar typing.
        - Standard HTTP(S) URLs honor ``same_tab``, ``browser``, ``incognito``, and
          ``new_window`` options.

        Parameters
        ----------
        args:
            Validated ``OpenUrlArgs`` payload.

        Returns
        -------
        dict[str, Any]
            Result metadata including ``opened``, ``url``, ``browser``, and ``same_tab``.

        Raises
        ------
        RuntimeError
            If the OS shell cannot launch the URL/URI or the requested browser is missing.
        """
        url = args.url

        # Dispatch allowlisted Windows app protocol URIs natively via ShellExecuteW
        if is_safe_app_uri(url):
            res = shell32.ShellExecuteW(None, "open", url, None, None, SW_SHOWNORMAL)
            code = int(res or 0)
            if code <= 32:
                raise RuntimeError(
                    f"Windows could not open app URI '{url}' ({_describe_shell_execute_error(code)})."
                )
            return {"opened": True, "url": url, "browser": "os_protocol", "same_tab": False}

        chosen = args.browser if args.browser != "default" else self.detect_default_browser()

        # In-place same-tab navigation: focus open browser -> Ctrl+L -> navigate URL -> Enter (zero new tab!)
        if args.same_tab and not args.incognito and not args.new_window:
            open_win = self._focus_open_browser(args.browser)
            if open_win is not None:
                time.sleep(0.06)
                self.keyboard_hotkey(KeyboardHotkeyArgs(keys=["ctrl", "l"]))
                time.sleep(0.05)
                self.keyboard_type(KeyboardTypeArgs(text=url, clear_first=False, press_enter=True, use_clipboard_paste=True))
                return {
                    "opened": True,
                    "url": url,
                    "browser": chosen,
                    "same_tab": True,
                    "focused_window": open_win.title,
                }

        if args.browser == "default" and not args.incognito and not args.new_window:
            res = shell32.ShellExecuteW(None, "open", url, None, None, SW_SHOWNORMAL)
            code = int(res or 0)
            if code <= 32:
                raise RuntimeError(
                    f"Could not open URL '{url}' in default browser ({_describe_shell_execute_error(code)})."
                )
            win = self._wait_for_browser_window(chosen)
            return {"opened": True, "url": url, "browser": "default", "same_tab": False,
                    "window_ready": win is not None, "focused_window": win.title if win else None,
                    "navigation_state": "requested"}

        spec = BROWSER_SPECS[chosen]
        exe_path = resolve_app_executable(spec["exe"])
        if not exe_path:
            raise RuntimeError(f"Browser '{chosen}' ({spec['exe']}) is not installed on this PC.")

        cmd: list[str] = [exe_path]
        if chosen in ("edge", "chrome", "brave"):
            # Expose rendered web-page DOM buttons directly to Windows UI Automation
            cmd.append("--force-renderer-accessibility")
        if args.incognito:
            cmd.append(spec["incognito"])
        if args.new_window:
            cmd.append(spec["new_window"])
        cmd.append(url)

        subprocess.Popen(cmd, shell=False, close_fds=True)

        # Bring that specific browser window to foreground smoothly
        win = self._wait_for_browser_window(chosen)

        return {
            "opened": True,
            "url": url,
            "browser": chosen,
            "same_tab": False,
            "executable": exe_path,
            "focused_window": win.title if win else None,
            "window_ready": win is not None,
            "navigation_state": "requested",
        }

    def web_search(self, args: WebSearchArgs) -> dict[str, Any]:
        """Perform an instant web search in the specified engine and browser (new tab or same_tab)."""
        template = SEARCH_ENGINE_URLS[args.engine]
        url = template.format(q=quote_plus(args.query.strip()))
        res = self.open_url(OpenUrlArgs(url=url, browser=args.browser, same_tab=args.same_tab))
        return {**res, "engine": args.engine, "query": args.query}

    def _wait_for_launched_window(
        self,
        before_hwnds: set[int],
        before_fg_hwnd: int,
        started: float,
        *,
        target: str,
        resolved: str,
        file_name: str | None = None,
    ) -> WindowInfo | None:
        """Wait briefly for a newly created or newly foregrounded app window and focus it.

        Handles both multi-instance Win32 apps (new HWND) and single-instance UWP/Store
        apps (which activate an existing HWND instead of spawning a new one).
        """
        deadline = time.perf_counter() + 8.0
        while time.perf_counter() < deadline:
            self._assert_input_fence()
            current = self.list_windows(ListWindowsArgs(max_results=50))
            matches = [w for w in current if self._launch_window_matches(w, target, resolved)
                       and (not file_name or file_name.lower() in w.title.lower())]
            matches.sort(key=lambda w: (not w.is_active, w.hwnd in before_hwnds))
            for win in matches:
                active = win.is_active or win.hwnd == self._get_active_hwnd()
                if (active or self._force_foreground(win.hwnd)) and self._get_active_hwnd() == win.hwnd:
                    return win
            time.sleep(0.08)
        return None

    @staticmethod
    def _launch_window_matches(win: WindowInfo, target: str, resolved: str) -> bool:
        """Identify a launched app by its own process or recognizable exact title segment."""
        raw = target.strip().lower()
        alias = APP_ALIASES.get(raw) or APP_ALIASES.get(_normalize_app_key(raw)) or resolved
        stem = Path(alias).stem.lower()
        process = Path(win.process_name).stem.lower()
        known = {
            "calc": ({"calc", "calculatorapp", "calculator"}, {"calculator"}),
            "notepad": ({"notepad"}, {"notepad"}),
            "mspaint": ({"mspaint", "paint"}, {"paint"}),
            "ms-settings:": ({"systemsettings"}, {"settings"}),
            "ms-windows-store:": ({"winstore.app"}, {"microsoft store"}),
            "chrome": ({"chrome"}, {"google chrome"}),
            "msedge": ({"msedge"}, {"microsoft edge"}),
            "firefox": ({"firefox"}, {"mozilla firefox"}),
            "brave": ({"brave"}, {"brave"}),
        }
        processes, titles = known.get(stem, ({stem, Path(raw).stem.lower()}, {raw, Path(raw).stem.lower()}))
        if process in processes and process not in {"applicationframehost", "explorer"}:
            return True
        if stem == "explorer" and process == "explorer" and win.title.lower() not in {"program manager", "desktop"}:
            return True
        segments = {part.strip().lower() for part in re.split(r"\s+[-–—|]\s+", win.title)}
        if stem in known and process != "applicationframehost":
            return False
        clean_titles = titles - {"", "app", "application"}
        if segments & clean_titles:
            return True
        if process == "applicationframehost" and clean_titles:
            return any(
                re.match(rf"^{re.escape(t)}(?:\s|[+:\-–—|]|$)", seg)
                for seg in segments
                for t in clean_titles
            )
        return False

    def launch_app(self, args: LaunchAppArgs) -> dict[str, Any]:
        """Launch any Windows Win32, Start Menu, UWP/Store app, or allowlisted protocol URI.

        Resolution Order
        ----------------
        1. HTTP(S) URLs delegate directly to ``open_url``.
        2. Direct allowlisted Windows app protocol URIs (e.g. ``ms-windows-store:``)
           launch directly via ``ShellExecuteW``.
        3. Normalized alias lookup in ``APP_ALIASES`` (fast <1 ms path for common apps;
           falls through to dynamic discovery if an alias target is unavailable).
        4. Registry ``App Paths`` + ``PATH`` + direct file check via ``resolve_app_executable``.
        5. Start Menu ``.lnk`` shortcut discovery (TTL-cached).
        6. Windows ``shell:AppsFolder`` UWP/MSIX/Store AUMID discovery (TTL-cached COM).
        7. Final ``ShellExecuteW`` fallback with human-readable Win32 error reporting.

        Parameters
        ----------
        args:
            Validated ``LaunchAppArgs`` payload.

        Returns
        -------
        dict[str, Any]
            Launch metadata including ``launched``, ``target``, ``resolved``, ``method``,
            ``waited_ms``, and optional ``window`` info.

        Raises
        ------
        RuntimeError
            If Windows cannot resolve or launch the requested target.
        """
        raw = args.target.strip()
        if raw.lower().startswith(("http://", "https://")):
            return self.open_url(OpenUrlArgs(url=raw, browser="default"))

        before_windows = self.list_windows(ListWindowsArgs(max_results=50))
        before_hwnds = {w.hwnd for w in before_windows}
        before_fg_hwnd = self._get_active_hwnd()
        started = time.perf_counter()
        params = " ".join(args.args) if args.args else None

        launched_target: str | None = None
        launch_method = "shell_execute"

        if args.wait_for_window and not args.args and not is_safe_app_uri(raw):
            existing = next((w for w in before_windows if self._launch_window_matches(w, raw, raw)), None)
            if existing is not None:
                browser = existing.process_name.lower() in {spec["proc"].lower() for spec in BROWSER_SPECS.values()}
                focused = self._present_browser_window(existing.hwnd) if browser else self._force_foreground(existing.hwnd)
                if focused and self._get_active_hwnd() == existing.hwnd:
                    return {"launched": True, "target": raw, "resolved": raw, "method": "existing_window",
                            "window_ready": True, "status": "ready", "waited_ms": round((time.perf_counter() - started) * 1000, 1),
                            "window": {"hwnd": existing.hwnd, "title": existing.title, "process": existing.process_name}}

        # Stage 1: Direct allowlisted Windows app protocol URI (e.g. ms-windows-store:, ms-settings:wifi)
        if is_safe_app_uri(raw):
            res = shell32.ShellExecuteW(None, "open", raw, None, None, SW_SHOWNORMAL)
            code = int(res or 0)
            if code <= 32:
                raise RuntimeError(
                    f"Windows could not launch '{raw}' ({_describe_shell_execute_error(code)})."
                )
            launched_target = raw
            launch_method = "app_uri"

        # Stage 2: Fast alias lookup (exact lowercase first, then normalized key)
        alias_target = APP_ALIASES.get(raw.lower()) or APP_ALIASES.get(_normalize_app_key(raw))
        if launched_target is None and alias_target:
            if _is_protocol_uri(alias_target):
                res = shell32.ShellExecuteW(None, "open", alias_target, None, None, SW_SHOWNORMAL)
                if int(res or 0) > 32:
                    launched_target = alias_target
                    launch_method = "alias_uri"
            else:
                alias_exe = resolve_app_executable(alias_target)
                if alias_exe:
                    cmd = [alias_exe, *args.args] if args.args else [alias_exe]
                    subprocess.Popen(cmd, shell=False, close_fds=True)
                    launched_target = alias_exe
                    launch_method = "alias_executable"

        # Stage 3: Direct executable / Registry App Paths / PATH lookup
        if launched_target is None:
            exe_path = resolve_app_executable(raw)
            if exe_path:
                if exe_path.lower().endswith(".lnk"):
                    res = shell32.ShellExecuteW(None, "open", exe_path, params, None, SW_SHOWNORMAL)
                    code = int(res or 0)
                    if code <= 32:
                        raise RuntimeError(
                            f"Windows could not launch '{exe_path}' ({_describe_shell_execute_error(code)})."
                        )
                    launch_method = "shortcut_path"
                else:
                    cmd = [exe_path, *args.args] if args.args else [exe_path]
                    subprocess.Popen(cmd, shell=False, close_fds=True)
                    launch_method = "executable"
                launched_target = exe_path

        # Stage 4: Start Menu .lnk shortcut discovery
        if launched_target is None:
            shortcut = resolve_start_menu_shortcut(raw)
            if shortcut is not None:
                _display_name, lnk_path = shortcut
                res = shell32.ShellExecuteW(None, "open", lnk_path, params, None, SW_SHOWNORMAL)
                if int(res or 0) > 32:
                    launched_target = lnk_path
                    launch_method = "start_menu_shortcut"

        # Stage 5: Windows shell:AppsFolder UWP / MSIX / Store AUMID discovery
        if launched_target is None:
            app_match = resolve_installed_app_aumid(raw)
            if app_match is not None:
                _display_name, aumid = app_match
                shell_uri = f"shell:AppsFolder\\{aumid}"
                res = shell32.ShellExecuteW(None, "open", shell_uri, None, None, SW_SHOWNORMAL)
                if int(res or 0) > 32:
                    launched_target = shell_uri
                    launch_method = "apps_folder_aumid"

        # Stage 6: Final ShellExecuteW fallback (handles registered .msc, system verbs, etc.)
        if launched_target is None:
            fallback_target = alias_target or raw
            res = shell32.ShellExecuteW(None, "open", fallback_target, params, None, SW_SHOWNORMAL)
            code = int(res or 0)
            if code <= 32:
                raise RuntimeError(
                    f"Windows could not launch '{fallback_target}' ({_describe_shell_execute_error(code)})."
                )
            launched_target = fallback_target
            launch_method = "shell_execute"

        new_win: WindowInfo | None = None
        if args.wait_for_window:
            file_name = Path(args.args[0]).stem if args.args and Path(args.args[0]).suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp", ".txt") else None
            new_win = self._wait_for_launched_window(before_hwnds, before_fg_hwnd, started, target=raw, resolved=launched_target, file_name=file_name)
            if new_win and new_win.process_name.lower() in {spec["proc"].lower() for spec in BROWSER_SPECS.values()}:
                self._present_browser_window(new_win.hwnd)

        payload: dict[str, Any] = {
            "launched": True,
            "target": raw,
            "resolved": launched_target,
            "method": launch_method,
            "waited_ms": round((time.perf_counter() - started) * 1000.0, 1),
            "window_ready": new_win is not None if args.wait_for_window else None,
            "status": "ready" if new_win is not None else ("window_unverified" if args.wait_for_window else "requested"),
        }
        if new_win is not None:
            payload["window"] = {"hwnd": new_win.hwnd, "title": new_win.title, "process": new_win.process_name}
        return payload

    # ------------------------------------------------------------------
    # Full-Desktop UI Automation (Active Window + Taskbar + Desktop + Hover)
    # ------------------------------------------------------------------

    def get_cursor_info(self) -> dict[str, Any]:
        """Return live cursor normalized position and exact UI control under the mouse (<3 ms)."""
        attach_thread_to_input_desktop()
        pt = POINT(0, 0)
        user32.GetCursorPos(ctypes.byref(pt))
        mon = self._monitor_for_point(pt.x, pt.y)
        norm_x = max(0, min(1000, int(round(((pt.x - mon.left) / max(1, mon.width)) * 1000))))
        norm_y = max(0, min(1000, int(round(((pt.y - mon.top) / max(1, mon.height)) * 1000))))
        el = self.uia.element_from_point(pt.x, pt.y, mon)
        return {
            "monitor_index": mon.index,
            "x": norm_x,
            "y": norm_y,
            "pixel_x": int(pt.x),
            "pixel_y": int(pt.y),
            "element_under_cursor": el,
        }

    def inspect_ui(self, args: InspectUiArgs) -> dict[str, Any]:
        attach_thread_to_input_desktop()
        targets, monitor = self._collect_uia_targets(args.scope, args.title_or_process)
        if not targets:
            raise ValueError(f"No UI root available for scope '{args.scope}'.")
        elements = self.uia.inspect_hwnds(
            hwnds=targets,
            monitor=monitor,
            filter_query=args.filter_query,
            max_elements=args.max_elements,
        )
        return {
            "scope": args.scope,
            "sources": [label for label, _ in targets],
            "monitor_index": monitor.index,
            "elements": elements,
            "count": len(elements),
        }

    def click_ui_element(self, args: ClickUiElementArgs) -> dict[str, Any]:
        if self._abort_event.is_set():
            raise RuntimeError("Execution halted by Emergency Stop.")
        attach_thread_to_input_desktop()
        targets, monitor = self._collect_uia_targets(args.scope, args.title_or_process)
        if not targets:
            raise ValueError(f"No UI root available for scope '{args.scope}'.")

        found = self.uia.find_and_activate_in_hwnds(
            hwnds=targets,
            name_query=args.name,
            control_type=args.control_type,
            monitor=monitor,
            prefer_direct_invoke=args.prefer_invoke,
        )
        if not found and args.scope == "desktop":
            # Auto-retry taskbar when Gemini passes scope='desktop' for an open/pinned app icon
            tb_targets = [("taskbar", h) for h in self.uia.get_taskbar_hwnds()]
            if tb_targets:
                found = self.uia.find_and_activate_in_hwnds(
                    hwnds=tb_targets,
                    name_query=args.name,
                    control_type=args.control_type,
                    monitor=monitor,
                    prefer_direct_invoke=args.prefer_invoke,
                )
        if not found:
            active_hwnd = self._get_active_hwnd()
            active_title = self._get_window_title(active_hwnd).lower() if active_hwnd else ""
            active_proc = ""
            if active_hwnd:
                pid_v = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(active_hwnd, ctypes.byref(pid_v))
                active_proc = self._get_process_name(int(pid_v.value)).lower()
            is_browser = active_proc in {s["proc"].lower() for s in BROWSER_SPECS.values()}
            if is_browser and "search" in args.name.strip().lower() and any(
                s in active_title for s in ("youtube", "github", "google", "reddit", "wikipedia")
            ):
                self.keyboard_hotkey(KeyboardHotkeyArgs(keys=["slash"]))
                return {"name": args.name, "invoked": True, "method": "browser_slash_search_fallback"}
            hint = (
                f"Webpage content inside {active_proc} is not exposed to Windows UIA — use computer_use(goal='Click {args.name}') or web_search(..., same_tab=True) instead."
                if is_browser
                else "Try inspect_ui(scope='all') or computer_use."
            )
            raise ValueError(f"No UI element matching '{args.name}' found in scope '{args.scope}'. {hint}")

        px, py = found["pixel_x"], found["pixel_y"]
        if not found["invoked"]:
            # Auto-hide taskbar wake-up: if target sits off the bottom edge, reveal taskbar first
            if found.get("source") == "taskbar" and py >= monitor.top + monitor.height - 4:
                self._move_cursor_exact(px, monitor.top + monitor.height - 1)
                time.sleep(0.22)
                py = monitor.top + monitor.height - 24
            self.overlay.pulse_click_ripple(monitor, px, py)
            with self._input_lock:
                self._move_cursor_exact(px, py)
                time.sleep(0.01)
                events = (INPUT * 2)(
                    INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN)),
                    INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP)),
                )
                user32.SendInput(2, events, ctypes.sizeof(INPUT))
            found["method"] = "uia_bounds_click"
        else:
            clamped_y = min(py, monitor.top + monitor.height - 24)
            self.overlay.pulse_click_ripple(monitor, px, clamped_y)

        return found

    def uia_set_value(self, args: UiaSetValueArgs) -> dict[str, Any]:
        """Set text directly on a native Windows control via UIA ValuePattern (<15ms), with optional Enter."""
        self._assert_input_fence()
        attach_thread_to_input_desktop()
        targets, monitor = self._collect_uia_targets(args.scope, args.title_or_process)
        if not targets:
            raise ValueError(f"No UI root available for scope '{args.scope}'.")

        found = self.uia.set_value_in_hwnds(
            hwnds=targets,
            name_query=args.name,
            value=args.value,
            automation_id=args.automation_id,
            monitor=monitor,
        )
        if not found:
            # Smart browser fallback: when an already-open Chromium/Firefox tab doesn't expose inner DOM
            # via UIA, use standard non-new-tab shortcuts (Ctrl+L for address bar, `/` for site search on YouTube/GitHub/Google).
            active_hwnd = self._get_active_hwnd()
            active_title = self._get_window_title(active_hwnd).lower() if active_hwnd else ""
            active_proc = ""
            if active_hwnd:
                pid_v = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(active_hwnd, ctypes.byref(pid_v))
                active_proc = self._get_process_name(int(pid_v.value)).lower()
            is_browser = active_proc in {s["proc"].lower() for s in BROWSER_SPECS.values()}
            q_low = args.name.strip().lower()
            if is_browser and any(k in q_low for k in ("address", "url", "omnibox")):
                self.keyboard_hotkey(KeyboardHotkeyArgs(keys=["ctrl", "l"]))
                time.sleep(0.05)
                self.keyboard_type(KeyboardTypeArgs(text=args.value, clear_first=False, press_enter=args.press_enter))
                return {"name": args.name, "value_set": True, "method": "browser_ctrl_l_fallback"}
            if is_browser and "search" in q_low and any(s in active_title for s in ("youtube", "github", "google", "reddit", "wikipedia")):
                self.keyboard_hotkey(KeyboardHotkeyArgs(keys=["slash"]))
                time.sleep(0.08)
                self.keyboard_type(KeyboardTypeArgs(text=args.value, clear_first=True, press_enter=args.press_enter))
                return {"name": args.name, "value_set": True, "method": "browser_slash_search_fallback"}
            raise ValueError(
                f"No UI input matching '{args.name}' found in scope '{args.scope}'. "
                "For web searches on the current tab, use web_search(..., same_tab=True) or computer_use."
            )

        if not found.get("value_set"):
            # Fallback cleanly: click the exact UIA center + type
            px, py = found["pixel_x"], found["pixel_y"]
            with self._input_lock:
                self._move_cursor_paced(px, py, monitor, label=args.name[:24])
                events = (INPUT * 2)(
                    INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN)),
                    INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP)),
                )
                user32.SendInput(2, events, ctypes.sizeof(INPUT))
            time.sleep(0.03)
            self.keyboard_type(KeyboardTypeArgs(text=args.value, clear_first=True, press_enter=args.press_enter))
            found["method"] = "uia_click_and_type"
            found["value_set"] = True
        else:
            found["method"] = "uia_value_pattern"
            if args.press_enter:
                time.sleep(0.02)
                self.keyboard_hotkey(KeyboardHotkeyArgs(keys=["enter"]))
        return found

    # ------------------------------------------------------------------
    # Click-Through On-Screen Drawing (Works Over Windows + Taskbar!)
    # ------------------------------------------------------------------

    def _build_overlay_shape(
        self,
        args: DrawOnScreenArgs,
        monitor: MonitorInfo,
    ) -> tuple[OverlayShape, list[int]]:
        """Convert validated `DrawOnScreenArgs` into a monitor-relative `OverlayShape` and pixel bounds."""
        color = resolve_color(args.color, COLOR_PALETTE["emerald"])
        bg_color = resolve_color(args.bg_color) if args.bg_color else None
        text_color = resolve_color(args.text_color) if args.text_color else None
        expires_at = None if args.duration_seconds <= 0 else (time.monotonic() + args.duration_seconds)

        def to_rel(nx: int, ny: int) -> tuple[int, int]:
            px, py = normalized_to_pixel(nx, ny, monitor)
            return px - monitor.left, py - monitor.top

        # Smart generous defaults so `text_box` and boxes are never accidentally microscopic
        if args.action == "text_box":
            if args.x is None and args.y is None and args.x2 is None and args.y2 is None:
                nx1, ny1, nx2, ny2 = 200, 300, 800, 700
            elif args.x2 is None or args.y2 is None:
                cx = args.x if args.x is not None else 500
                cy = args.y if args.y is not None else 500
                nx1 = max(20, cx - 260)
                ny1 = max(40, cy - 150)
                nx2 = min(980, cx + 260)
                ny2 = min(960, cy + 150)
            else:
                nx1 = args.x if args.x is not None else 200
                ny1 = args.y if args.y is not None else 300
                nx2 = args.x2
                ny2 = args.y2
        else:
            nx1 = args.x if args.x is not None else 500
            ny1 = args.y if args.y is not None else 500
            nx2 = args.x2 if args.x2 is not None else min(980, nx1 + 180)
            ny2 = args.y2 if args.y2 is not None else min(980, ny1 + 110)

        rx1, ry1 = to_rel(nx1, ny1)
        rx2, ry2 = to_rel(nx2, ny2)

        # Resolution-independent radius scaling (0..1000 normalized radius -> pixels)
        pixel_radius = max(12, int(round((args.radius / 1000.0) * min(monitor.width, monitor.height))))

        pts: list[tuple[int, int]] = []
        if args.points:
            for pair in args.points:
                if len(pair) >= 2:
                    pts.append(to_rel(int(pair[0]), int(pair[1])))

        fill_opacity = args.fill_opacity
        if args.action == "text_box" and fill_opacity < 0.5:
            fill_opacity = 0.94

        shape = OverlayShape(
            kind=args.action,
            color=color,
            expires_at=expires_at,
            x=rx1,
            y=ry1,
            x2=rx2,
            y2=ry2,
            radius=pixel_radius,
            points=pts,
            label=args.label,
            thickness=args.thickness,
            font_size=args.font_size,
            auto_fit=args.auto_fit,
            filled=args.filled or args.action == "text_box",
            fill_opacity=fill_opacity,
            bg_color=bg_color,
            text_color=text_color,
            bold=args.bold,
            shape_id=args.shape_id or "",
        )
        bounds = [min(rx1, rx2), min(ry1, ry2), max(rx1, rx2), max(ry1, ry2)]
        return shape, bounds

    def draw_on_screen(self, args: DrawOnScreenArgs) -> dict[str, Any]:
        """Draw crisp, scalable annotations, batches, or erase individual shapes over any window or taskbar."""
        if args.action == "clear":
            removed = self.overlay.clear()
            return {"cleared": True, "removed_count": removed}

        if args.action == "erase":
            target_id = (args.shape_id or "").strip()
            if not target_id:
                raise ValueError("shape_id is required when action='erase'.")
            info = self.overlay.remove_shape(target_id, wait_for_paint=True)
            return {"erased": bool(info.get("removed")), **info}

        monitor = self.screen.get_monitor(args.monitor_index)

        if args.action == "batch":
            raw_items = args.items or []
            if not raw_items:
                raise ValueError("items must contain 1..12 drawable shapes when action='batch'.")
            if len(raw_items) > 12:
                raise ValueError("items cannot exceed 12 shapes per batch.")
            shapes: list[OverlayShape] = []
            for raw_item in raw_items:
                sub = DrawOnScreenArgs.model_validate(raw_item)
                if sub.action in ("batch", "clear", "erase"):
                    raise ValueError(f"Nested action '{sub.action}' is not allowed inside draw_on_screen batch.")
                sh, _bounds = self._build_overlay_shape(sub, monitor)
                shapes.append(sh)
            paint_info = self.overlay.add_shapes(monitor, shapes, wait_for_paint=True)
            if not paint_info.get("painted"):
                raise RuntimeError(paint_info.get("error") or "Win32 layered overlay failed to paint batch.")
            return {
                "drawn": True,
                "painted": True,
                "action": "batch",
                "count": len(shapes),
                "shape_ids": paint_info.get("shape_ids", []),
                "paint_ms": paint_info.get("paint_ms", 0.0),
                "active_annotations": paint_info.get("active_annotations", len(shapes)),
            }

        shape, pixel_bounds = self._build_overlay_shape(args, monitor)
        paint_info = self.overlay.add_shape(monitor, shape, wait_for_paint=True)
        if not paint_info.get("painted"):
            raise RuntimeError(paint_info.get("error") or "Win32 layered overlay failed to paint.")

        return {
            "drawn": True,
            "painted": True,
            "shape_id": paint_info.get("shape_id") or shape.shape_id,
            "action": args.action,
            "color": args.color,
            "paint_ms": paint_info.get("paint_ms", 0.0),
            "font_size_used": paint_info.get("font_size_used"),
            "pixel_bounds": pixel_bounds,
            "active_annotations": paint_info.get("active_annotations", 1),
            "duration_seconds": args.duration_seconds,
        }

    def mouse_button_hold(
        self, x: int, y: int, *, button: str = "left", down: bool = True, monitor_index: int = 1
    ) -> dict[str, Any]:
        """Press or release a mouse button at normalized `(x, y)` for Computer Use drag/hold operations."""
        if self._abort_event.is_set():
            raise RuntimeError("Execution halted by Emergency Stop.")
        attach_thread_to_input_desktop()
        monitor = self.screen.get_monitor(monitor_index)
        px, py = normalized_to_pixel(x, y, monitor)
        flag_map = {
            "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
            "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
            "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
        }
        flag = flag_map.get(button, flag_map["left"])[0 if down else 1]
        with self._input_lock:
            self._move_cursor_exact(px, py)
            time.sleep(0.01)
            inp = INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=flag))
            user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        return {"button": button, "down": down, "pixel_x": px, "pixel_y": py}

    def key_hold(self, token: str, *, down: bool = True) -> dict[str, Any]:
        """Press or release a single keyboard virtual key cleanly."""
        if self._abort_event.is_set():
            raise RuntimeError("Execution halted by Emergency Stop.")
        vk = VK_MAP.get(token.strip().lower())
        if vk is None:
            raise ValueError(f"Unsupported key token '{token}'.")
        flags = (0 if down else KEYEVENTF_KEYUP) | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0)
        with self._input_lock:
            inp = INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, dwFlags=flags))
            user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        return {"key": token, "down": down}

    # ------------------------------------------------------------------
    # Mouse & Keyboard Input
    # ------------------------------------------------------------------

    def mouse_click(self, args: MouseClickArgs, *, show_ripple: bool = True, pixel_target: tuple[int, int] | None = None) -> dict[str, Any]:
        """Click at normalized `(x, y)` OR directly at the live hovered cursor."""
        self._assert_input_fence()
        attach_thread_to_input_desktop()

        use_current = pixel_target is None and (args.at_cursor or args.x is None or args.y is None)
        if pixel_target is not None:
            px, py = pixel_target
            monitor = self.screen.get_monitor(args.monitor_index)
            if not (monitor.left <= px < monitor.left + monitor.width and monitor.top <= py < monitor.top + monitor.height):
                raise ValueError("Exact click target is outside the selected monitor.")
        elif use_current:
            pt = POINT(0, 0)
            user32.GetCursorPos(ctypes.byref(pt))
            px, py = int(pt.x), int(pt.y)
            monitor = self._monitor_for_point(px, py)
        else:
            monitor = self.screen.get_monitor(args.monitor_index)
            px, py = normalized_to_pixel(args.x, args.y, monitor)

        down_up = {
            "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
            "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
            "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
        }[args.button]

        if show_ripple:
            self.overlay.pulse_click_ripple(monitor, px, py)

        self._assert_not_elevated_target(px=px, py=py)
        _move_dur, click_delay, _steps = self._pacing_timings()
        previous = POINT(0, 0)
        restore_pointer = pixel_target is not None and bool(user32.GetCursorPos(ctypes.byref(previous)))
        with self._input_lock:
            try:
                if not use_current:
                    self._move_cursor_paced(px, py, monitor, label=f"{args.button} click")
                    time.sleep(click_delay)
                for idx in range(args.clicks):
                    self._assert_input_fence()
                    if self.input_arbiter is not None and self.input_arbiter.is_preempted:
                        raise RuntimeError("Paused before physical pointer input." if idx == 0 else "Interrupted after a physical click.")
                    events = (INPUT * 2)(
                        INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=down_up[0])),
                        INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=down_up[1])),
                    )
                    if int(user32.SendInput(2, events, ctypes.sizeof(INPUT))) != 2:
                        raise RuntimeError("Windows did not accept the complete click.")
                    if idx + 1 < args.clicks:
                        time.sleep(max(0.04, click_delay))
            finally:
                now = POINT(0, 0)
                if (restore_pointer and user32.GetCursorPos(ctypes.byref(now)) and (now.x, now.y) == (px, py)
                        and not (self.input_arbiter is not None and self.input_arbiter.is_preempted)):
                    try:
                        self._move_cursor_exact(previous.x, previous.y)
                    except Exception:
                        pass

        return {
            "clicked": True,
            "at_cursor": use_current,
            "button": args.button,
            "clicks": args.clicks,
            "pixel_x": px,
            "pixel_y": py,
            "monitor_index": monitor.index,
        }

    def mouse_move_drag(self, args: MouseMoveDragArgs) -> dict[str, Any]:
        self._assert_input_fence()
        if args.drag and self.input_guard.has_conflicting_physical_mouse_button():
            raise RuntimeError("Cannot start drag while a physical mouse button is already held by the user.")
        attach_thread_to_input_desktop()
        monitor = self.screen.get_monitor(args.monitor_index)
        p1x, p1y = normalized_to_pixel(args.x1, args.y1, monitor)
        if args.drag:
            self._assert_not_elevated_target(px=p1x, py=p1y)

        with self._input_lock:
            self._assert_input_fence()
            self._move_cursor_exact(p1x, p1y)
            if args.x2 is None or args.y2 is None:
                return {"moved": True, "pixel_x": p1x, "pixel_y": p1y}
            p2x, p2y = normalized_to_pixel(args.x2, args.y2, monitor)
            held_owned = False
            if args.drag:
                time.sleep(0.02)
                self._assert_input_fence()
                down = INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN))
                sent = int(user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(INPUT)))
                if sent != 1:
                    raise RuntimeError("Partial/blocked SendInput on drag mouse-down.")
                self.input_guard.record_owned_down("mouse", "left")
                held_owned = True
                time.sleep(0.03)
            try:
                dist = ((p2x - p1x) ** 2 + (p2y - p1y) ** 2) ** 0.5
                steps = max(12, min(40, int(dist // 12))) if args.drag else 10
                for step in range(1, steps + 1):
                    self._assert_input_fence()
                    t = step / float(steps)
                    self._move_cursor_exact(
                        int(round(p1x + (p2x - p1x) * t)),
                        int(round(p1y + (p2y - p1y) * t)),
                    )
                    time.sleep(0.006)
                if args.drag:
                    time.sleep(0.025)
            finally:
                if held_owned:
                    up = INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP))
                    user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(INPUT))
                    self.input_guard.record_owned_up("mouse", "left")

        return {"dragged": args.drag, "from": [p1x, p1y], "to": [p2x, p2y]}

    def mouse_scroll(self, args: MouseScrollArgs) -> dict[str, Any]:
        self._assert_input_fence()
        with self._input_lock:
            if args.x is not None and args.y is not None:
                monitor = self.screen.get_monitor(args.monitor_index)
                px, py = normalized_to_pixel(args.x, args.y, monitor)
                self._move_cursor_exact(px, py)
                time.sleep(0.01)
            if args.delta_y != 0:
                self._assert_input_fence()
                val = ctypes.c_uint32(args.delta_y * WHEEL_DELTA).value
                inp = INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(mouseData=val, dwFlags=MOUSEEVENTF_WHEEL))
                user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
            if args.delta_x != 0:
                self._assert_input_fence()
                val = ctypes.c_uint32(args.delta_x * WHEEL_DELTA).value
                inp = INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(mouseData=val, dwFlags=MOUSEEVENTF_HWHEEL))
                user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        return {"scrolled": True, "delta_y": args.delta_y, "delta_x": args.delta_x}

    def keyboard_type(self, args: KeyboardTypeArgs) -> dict[str, Any]:
        self._assert_input_fence()
        target = None
        if args.target_window:
            # App-specific targets are matched by identity; a web page whose title
            # contains "Notepad" is not an acceptable text editor.
            if args.target_window.lower() in APP_ALIASES:
                target = next((w for w in self.list_windows(ListWindowsArgs(max_results=50))
                               if self._launch_window_matches(w, args.target_window, args.target_window)), None)
                if target is None:
                    raise RuntimeError("The requested editor window is not open.")
            else:
                target = self._resolve_window(None, args.target_window)
        # A requested target must remain the same through clearing and typing.
        def check_target() -> None:
            if target is not None and self._get_active_hwnd() != target.hwnd:
                raise RuntimeError("Text editor changed while preparing input.")

        if target is not None:
            if self._get_active_hwnd() != target.hwnd and not self._force_foreground(target.hwnd):
                raise RuntimeError("Could not focus the requested text editor.")
            if self._get_active_hwnd() != target.hwnd:
                raise RuntimeError("The requested editor is not foreground; no text was sent.")
            if user32.IsWindow(target.hwnd):
                for _ in range(8):
                    check_target()
                    if self.uia.focus_window_editor(target.hwnd, target.pid):
                        break
                    time.sleep(0.05)

        def finish(result: dict[str, Any]) -> dict[str, Any]:
            if target is None or args.press_enter:
                return result
            expected = args.text.replace("\r\n", "\n").replace("\r", "\n")
            for _ in range(8):
                if self._get_active_hwnd() != target.hwnd:
                    break
                actual = self.uia.read_focused_text(target.pid)
                if actual is None:
                    actual = self.uia.read_window_editor_text(target.hwnd, target.pid)
                if actual is not None and expected in actual.replace("\r\n", "\n").replace("\r", "\n"):
                    return {**result, "verified": True, "status": "verified"}
                time.sleep(0.08)
            return {**result, "verified": False, "status": "unverified", "ok": False,
                    "error": "Text input was issued but could not be read back in the intended editor. Inspect before retrying."}
        if args.clear_first:
            check_target()
            self.keyboard_hotkey(KeyboardHotkeyArgs(keys=["ctrl", "a"]))
            check_target()
            self.keyboard_hotkey(KeyboardHotkeyArgs(keys=["backspace"]))

        active_hwnd = self._get_active_hwnd()
        active_proc = ""
        if active_hwnd:
            pid_v = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(active_hwnd, ctypes.byref(pid_v))
            active_proc = self._get_process_name(int(pid_v.value)).lower()
            self._assert_not_elevated_target(hwnd=active_hwnd)

        # Fast path: atomic clipboard-paste typing for >= 24 chars (~25ms instead of 400-800ms)
        if target is None and args.use_clipboard_paste and self._action_speed != "deliberate" and len(args.text) >= 24 and active_proc not in _CONSOLE_PROCESS_NAMES:
            prev_clip: str | None = None
            try:
                prev_res = self.clipboard_action(ClipboardActionArgs(action="read"))
                prev_clip = str(prev_res.get("text", ""))
            except Exception:
                prev_clip = None
            try:
                self.clipboard_action(ClipboardActionArgs(action="write", text=args.text))
                self.keyboard_hotkey(KeyboardHotkeyArgs(keys=["ctrl", "v"]))
                if args.press_enter:
                    time.sleep(0.025)
                    self.keyboard_hotkey(KeyboardHotkeyArgs(keys=["enter"]))
                else:
                    time.sleep(0.03)
                if prev_clip is not None:
                    try:
                        self.clipboard_action(ClipboardActionArgs(action="write", text=prev_clip))
                    except Exception:
                        pass
                return {
                    "typed_chars": len(args.text),
                    "method": "clipboard_paste",
                    "pressed_enter": args.press_enter,
                    "target_window": self._get_window_title(active_hwnd),
                }
            except Exception:
                # Fall through cleanly to direct UTF-16 SendInput
                pass

        generation = getattr(self._lease_local, "generation", None)
        if generation is not None:
            if self.input_arbiter is not None and self.input_arbiter.is_preempted:
                raise RuntimeError("Physical keyboard is busy.")
            with self._input_lock:
                check_target()
                sent = self.input_guard.send_fenced_text_chunked(generation, args.text, press_enter=args.press_enter)
            if not sent.complete:
                raise RuntimeError("Windows did not accept the complete text input.")
            return finish({"typed_chars": len(args.text), "method": "fenced_send_input", "pressed_enter": args.press_enter,
                    "target_window": self._get_window_title(active_hwnd)})

        events: list[INPUT] = []
        for ch in args.text:
            if ch == "\n":
                events.append(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0x0D, dwFlags=0)))
                events.append(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0x0D, dwFlags=KEYEVENTF_KEYUP)))
                continue
            utf16 = ch.encode("utf-16-le")
            for idx in range(0, len(utf16), 2):
                cu = int.from_bytes(utf16[idx : idx + 2], "little")
                events.append(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=cu, dwFlags=KEYEVENTF_UNICODE)))
                events.append(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=cu, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)))
        if args.press_enter:
            events.append(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0x0D, dwFlags=0)))
            events.append(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0x0D, dwFlags=KEYEVENTF_KEYUP)))

        with self._input_lock:
            check_target()
            if events:
                if len(events) <= 32:
                    arr = (INPUT * len(events))(*events)
                    user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))
                else:
                    for offset in range(0, len(events), 32):
                        check_target()
                        chunk = events[offset : offset + 32]
                        arr = (INPUT * len(chunk))(*chunk)
                        user32.SendInput(len(chunk), arr, ctypes.sizeof(INPUT))
                        if offset + 32 < len(events):
                            time.sleep(0.005)

        return finish({
            "typed_chars": len(args.text),
            "method": "send_input",
            "pressed_enter": args.press_enter,
            "target_window": self._get_window_title(active_hwnd),
        })

    def keyboard_hotkey(self, args: KeyboardHotkeyArgs) -> dict[str, Any]:
        self._assert_input_fence()
        active_hwnd = self._get_active_hwnd()
        if active_hwnd:
            self._assert_not_elevated_target(hwnd=active_hwnd)
        vks: list[int] = []
        for token in args.keys:
            vk = VK_MAP.get(token)
            if vk is None:
                raise ValueError(f"Unsupported key token '{token}'.")
            vks.append(vk)

        with self._input_lock:
            pressed: list[int] = []
            try:
                for vk in vks:
                    self._assert_input_fence()
                    flags = KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0
                    inp = INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, dwFlags=flags))
                    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
                    pressed.append(vk)
                    time.sleep(0.006)
            finally:
                for vk in reversed(pressed):
                    flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0)
                    inp = INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, dwFlags=flags))
                    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        return {"hotkey_pressed": args.keys}

    def calculator_compute(self, expression: str) -> dict[str, Any]:
        """Enter one arithmetic expression in Windows Calculator and verify its display."""
        from decimal import Decimal
        from .schemas import CalculatorComputeArgs
        expression = CalculatorComputeArgs(expression=expression).expression
        first, op, second = re.fullmatch(r"([\d.]+)\s*([+*/-])\s*([\d.]+)", expression).groups()
        a, b = Decimal(first), Decimal(second)
        if op == "/" and b == 0:
            raise ValueError("Division by zero is undefined.")
        expected = {"+": lambda: a+b, "-": lambda: a-b, "*": lambda: a*b, "/": lambda: a/b}[op]()
        launch = self.launch_app(LaunchAppArgs(target="calculator", wait_for_window=True))
        if not launch.get("window_ready"):
            return {"ok": False, "status": "window_unverified", "error": "Calculator is not ready."}
        hwnd = launch["window"]["hwnd"]
        keys = [0x1B, *[ord(c) if c.isdigit() else 0x6E for c in first],
                {"+": 0x6B, "-": 0x6D, "*": 0x6A, "/": 0x6F}[op],
                *[ord(c) if c.isdigit() else 0x6E for c in second], 0x0D]
        for vk in keys:
            self._assert_input_fence()
            if self._get_active_hwnd() != hwnd:
                return {"ok": False, "status": "interrupted", "error": "Calculator lost foreground before input completed."}
            events = (INPUT * 2)(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk)),
                INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, dwFlags=KEYEVENTF_KEYUP)))
            if int(user32.SendInput(2, events, ctypes.sizeof(INPUT))) != 2:
                raise RuntimeError("Calculator key input was not accepted.")
            time.sleep(0.025)
        def _matches_expected(text: str) -> Decimal | None:
            for m in re.finditer(r"[-−]?\d[\d,]*(?:\.\d+)?", text):
                try:
                    actual = Decimal(m.group().replace(",", "").replace("−", "-"))
                except Exception:
                    continue
                if abs(actual - expected) <= max(abs(expected), Decimal(1)) * Decimal("1e-12"):
                    return actual
            return None

        for attempt in range(8):
            label = self.uia.read_named_control(hwnd, "CalculatorResults")
            if label:
                matched = _matches_expected(label)
                if matched is not None:
                    return {"ok": True, "status": "verified", "expression": expression, "result": str(matched)}
            else:
                for candidate in self.uia.read_window_text_values(hwnd):
                    matched = _matches_expected(candidate)
                    if matched is not None:
                        return {"ok": True, "status": "verified", "expression": expression, "result": str(matched)}
                if attempt == 3 and self._get_active_hwnd() == hwnd and user32.IsWindow(hwnd):
                    prev_clip: str | None = None
                    try:
                        prev_clip = str(self.clipboard_action(ClipboardActionArgs(action="read")).get("text", ""))
                    except Exception:
                        prev_clip = None
                    try:
                        self.keyboard_hotkey(KeyboardHotkeyArgs(keys=["ctrl", "c"]))
                        time.sleep(0.06)
                        clip_text = str(self.clipboard_action(ClipboardActionArgs(action="read")).get("text", ""))
                        matched = _matches_expected(clip_text)
                        if matched is not None:
                            return {"ok": True, "status": "verified", "expression": expression, "result": str(matched)}
                    except Exception:
                        pass
                    finally:
                        if prev_clip is not None:
                            try:
                                self.clipboard_action(ClipboardActionArgs(action="write", text=prev_clip))
                            except Exception:
                                pass
            time.sleep(0.08)
        win_title = str((launch.get("window") or {}).get("title") or "Calculator")
        return {"ok": False, "status": "unverified", "expression": expression, "expected_result": str(expected),
                "error": f"Calculator input was issued to '{win_title}', but its display did not match the expected result."}

    # ------------------------------------------------------------------
    # Media, Clipboard, Files, System Info & Power
    # ------------------------------------------------------------------

    def media_control(self, args: MediaControlArgs) -> dict[str, Any]:
        if args.action == "set_volume":
            if args.volume_percent is None:
                raise ValueError("volume_percent (0..100) is required for set_volume.")
            new_vol, muted = self._set_audio_volume(args.volume_percent)
            return {"action": "set_volume", "volume_percent": new_vol, "is_muted": muted}
        if args.action == "volume_mute":
            try:
                new_vol, muted = self._toggle_mute_direct()
                return {"action": "volume_mute", "volume_percent": new_vol, "is_muted": muted}
            except Exception:
                pass
        if args.action in ("volume_up", "volume_down"):
            cur_vol, _ = self._get_audio_state()
            if cur_vol is not None:
                delta = 8 if args.action == "volume_up" else -8
                new_vol, muted = self._set_audio_volume(max(0, min(100, cur_vol + delta)))
                return {"action": args.action, "volume_percent": new_vol, "is_muted": muted}
        media_key_map = {
            "play_pause": "media_play_pause", "next_track": "media_next", "prev_track": "media_prev",
            "volume_up": "volume_up", "volume_down": "volume_down", "volume_mute": "volume_mute",
        }
        self.keyboard_hotkey(KeyboardHotkeyArgs(keys=[media_key_map[args.action]]))
        vol, muted = self._get_audio_state()
        return {"action": args.action, "volume_percent": vol, "is_muted": muted}

    def clipboard_action(self, args: ClipboardActionArgs) -> dict[str, Any]:
        if not user32.OpenClipboard(None):
            raise RuntimeError("Windows clipboard is locked by another application.")
        try:
            if args.action == "read":
                handle = user32.GetClipboardData(CF_UNICODETEXT)
                if not handle:
                    return {"action": "read", "text": ""}
                ptr = kernel32.GlobalLock(handle)
                if not ptr:
                    return {"action": "read", "text": ""}
                try:
                    return {"action": "read", "text": ctypes.wstring_at(ptr)[:20000]}
                finally:
                    kernel32.GlobalUnlock(handle)
            if args.text is None:
                raise ValueError("text is required when clipboard action is 'write'.")
            encoded = (args.text + "\x00").encode("utf-16-le")
            hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
            if not hmem:
                raise RuntimeError("GlobalAlloc failed.")
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                kernel32.GlobalFree(hmem)
                raise RuntimeError("GlobalLock failed.")
            try:
                ctypes.memmove(ptr, encoded, len(encoded))
            finally:
                kernel32.GlobalUnlock(hmem)
            user32.EmptyClipboard()
            if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
                kernel32.GlobalFree(hmem)
                raise RuntimeError("SetClipboardData failed.")
            return {"action": "write", "length": len(args.text)}
        finally:
            user32.CloseClipboard()

    def file_action(self, args: FileActionArgs) -> dict[str, Any]:
        """Open user folders, search files in user directories, or launch a file."""
        target = resolve_user_folder(args.path_or_alias)
        if args.action == "open_folder":
            if not target.exists():
                raise ValueError(f"Folder not found: {target}")
            subprocess.Popen(["explorer.exe", str(target)], shell=False, close_fds=True)
            return {"opened_folder": str(target)}

        if args.action == "open_file":
            if not target.is_file():
                raise ValueError(f"File not found: {target}")
            os.startfile(str(target))  # type: ignore[attr-defined]
            return {"opened_file": str(target)}

        # search_files (explicit root validation — never silently fall back to home dir!)
        needle = (args.query or "").strip().lower()
        if not needle:
            raise ValueError("query is required for search_files.")
        if not target.is_dir():
            raise ValueError(f"Search root folder does not exist: {target}")
        search_root = target
        matches: list[dict[str, Any]] = []
        truncated = False
        deadline = time.perf_counter() + 1.5
        for root_dir, dirs, files in os.walk(search_root):
            # Prune noisy system/dev folders
            dirs[:] = [d for d in dirs if d not in {"node_modules", ".venv", ".git", "__pycache__", "AppData"}]
            if time.perf_counter() > deadline:
                truncated = True
                break
            for fname in files:
                if needle in fname.lower():
                    full = os.path.join(root_dir, fname)
                    matches.append({"name": fname, "path": full})
                    if len(matches) >= 15:
                        return {
                            "root": str(search_root),
                            "matches": matches,
                            "count": len(matches),
                            "truncated": True,
                        }
        return {"root": str(search_root), "matches": matches, "count": len(matches), "truncated": truncated}

    def open_windows_setting(self, args: OpenWindowsSettingArgs) -> dict[str, Any]:
        """Open an allowlisted Windows 11 Settings page via `ms-settings:*` URI in <80 ms."""
        uri = WINDOWS_SETTINGS_URIS.get(args.page)
        if not uri:
            raise ValueError(f"Unsupported Windows Settings page '{args.page}'.")
        res = shell32.ShellExecuteW(None, "open", uri, None, None, SW_SHOWNORMAL)
        if int(res or 0) <= 32:
            raise RuntimeError(f"Windows could not open '{uri}' (code {int(res or 0)}).")
        return {"opened": True, "page": args.page, "uri": uri}

    def organize_windows(self, args: OrganizeWindowsArgs) -> dict[str, Any]:
        """Deterministically organize visible windows in one fast call (zero screenshots)."""
        wins = [w for w in self.list_windows(ListWindowsArgs(max_results=20)) if not w.is_minimized]
        if not wins:
            return {"organized": False, "layout": args.layout, "count": 0}
        if args.layout == "minimize_others":
            res = self.manage_window(ManageWindowArgs(action="minimize_others", hwnd=wins[0].hwnd, monitor_index=args.monitor_index))
            return {"organized": True, "layout": args.layout, **res}
        if args.layout == "focus_main":
            self.manage_window(ManageWindowArgs(action="maximize", hwnd=wins[0].hwnd, monitor_index=args.monitor_index))
            return {"organized": True, "layout": args.layout, "hwnd": wins[0].hwnd, "title": wins[0].title}
        # side_by_side: snap top 2 windows left/right
        self.manage_window(ManageWindowArgs(action="snap_left", hwnd=wins[0].hwnd, monitor_index=args.monitor_index))
        count = 1
        if len(wins) >= 2:
            self.manage_window(ManageWindowArgs(action="snap_right", hwnd=wins[1].hwnd, monitor_index=args.monitor_index))
            count = 2
        return {"organized": True, "layout": args.layout, "count": count, "windows": [w.title for w in wins[:count]]}

    def set_clipboard_dib(self, rgb_image: Any) -> dict[str, Any]:
        """Write a Pillow RGB image as a standard 24-bpp bottom-up Windows `CF_DIB` bitmap."""
        import struct

        img = rgb_image.convert("RGB")
        w, h = img.size
        # Each BGR scanline must be padded to a 4-byte boundary
        row_bytes = w * 3
        stride = (row_bytes + 3) & ~3
        pad_len = stride - row_bytes
        raw_bgr = img.transpose(method=1).tobytes("raw", "BGR")  # FLIP_TOP_BOTTOM = 1

        if pad_len == 0:
            dib_pixels = raw_bgr
        else:
            pad = b"\x00" * pad_len
            dib_pixels = b"".join(raw_bgr[y * row_bytes : (y + 1) * row_bytes] + pad for y in range(h))

        # 40-byte BITMAPINFOHEADER (biSize=40, planes=1, bitCount=24, BI_RGB=0)
        header = struct.pack(
            "<IIIHHIIIIII",
            40,
            w,
            h,
            1,
            24,
            0,
            len(dib_pixels),
            2835,
            2835,
            0,
            0,
        )
        payload = header + dib_pixels
        if not user32.OpenClipboard(None):
            raise RuntimeError("Windows clipboard is locked by another application.")
        try:
            hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(payload))
            if not hmem:
                raise RuntimeError("GlobalAlloc failed for CF_DIB.")
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                kernel32.GlobalFree(hmem)
                raise RuntimeError("GlobalLock failed for CF_DIB.")
            try:
                ctypes.memmove(ptr, payload, len(payload))
            finally:
                kernel32.GlobalUnlock(hmem)
            user32.EmptyClipboard()
            if not user32.SetClipboardData(CF_DIB, hmem):
                kernel32.GlobalFree(hmem)
                raise RuntimeError("SetClipboardData(CF_DIB) failed.")
            return {"ok": True, "width": w, "height": h, "bytes": len(payload)}
        finally:
            user32.CloseClipboard()

    def get_system_info(self) -> dict[str, Any]:
        """Return live Windows system vitals: CPU, RAM, battery, volume, active window & cursor."""
        vol, muted = self._get_audio_state()
        batt = psutil.sensors_battery()
        mem = psutil.virtual_memory()
        active_hwnd = self._get_active_hwnd()
        cursor = self.get_cursor_info()
        return {
            "cpu_percent": psutil.cpu_percent(interval=None),
            "ram_percent": mem.percent,
            "ram_used_gb": round(mem.used / (1024 ** 3), 1),
            "ram_total_gb": round(mem.total / (1024 ** 3), 1),
            "battery_percent": int(batt.percent) if batt else None,
            "battery_plugged": bool(batt.power_plugged) if batt else None,
            "volume_percent": vol,
            "is_muted": muted,
            "active_window": self._get_window_title(active_hwnd) or None,
            "cursor": cursor,
            "installed_browsers": [
                name for name, spec in BROWSER_SPECS.items() if resolve_app_executable(spec["exe"])
            ],
        }

    def run_command(self, args: RunCommandArgs) -> dict[str, Any]:
        """Execute a user-approved PowerShell command safely with timeout and output caps."""
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", args.command],
            capture_output=True,
            text=True,
            timeout=args.timeout_seconds,
            shell=False,
        )
        return {
            "exit_code": proc.returncode,
            "stdout": (proc.stdout or "")[:4000],
            "stderr": (proc.stderr or "")[:2000],
        }

    def system_power(self, args: SystemPowerArgs) -> dict[str, Any]:
        if args.action == "lock_screen":
            return {"action": "lock_screen", "ok": bool(user32.LockWorkStation())}
        return {"action": "sleep", "ok": bool(powrprof.SetSuspendState(False, False, False))}
