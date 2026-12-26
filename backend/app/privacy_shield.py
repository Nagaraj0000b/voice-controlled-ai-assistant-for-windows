"""Screen Privacy Shield (v1.1.0): masks password inputs & blocked windows before capture leaves the PC.

Design & Security:
- Operates directly inside `ScreenCaptureService` before JPEG/PNG encoding and before
  perceptual diff-hashing so zero unredacted pixels ever reach Gemini Live,
  `quick_read_screen`, or `ComputerUseAgent`.
- Two complementary redaction layers:
  1. Window blocklist: enumerates visible top-level Win32 windows matching configured
     `blocked_processes` (e.g. password managers, UAC consent) or `blocked_title_keywords`
     (e.g. InPrivate, Incognito, Authenticator, banking keywords), honoring Z-order
     occlusion so hidden background windows do not needlessly black out foreground apps.
  2. UIA password field masking: queries the active foreground window for controls with
     `UIA_IsPasswordPropertyId = 30019` (`CurrentIsPassword == True`) with a 250 ms TTL
     cache keyed by `(foreground_hwnd, window_rect)` so streaming overhead stays <2 ms.
- Also provides `is_url_blocked(url)` so the MV3 Browser Companion Extension bridge
  refuses DOM reads on blocked banking / private pages.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import logging
import os
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Literal
from urllib.parse import urlparse

from PIL import Image, ImageDraw
from pydantic import BaseModel, ConfigDict, Field

from .desktop_session import attach_thread_to_input_desktop
from .schemas import MonitorInfo

if TYPE_CHECKING:
    from .uia_inspector import UIAutomationEngine

logger = logging.getLogger(__name__)

DEFAULT_BLOCKED_PROCESSES: tuple[str, ...] = (
    "1password.exe",
    "bitwarden.exe",
    "keepass.exe",
    "keepassxc.exe",
    "dashlane.exe",
    "lastpass.exe",
    "credentialuibroker.exe",
    "consent.exe",
)

DEFAULT_BLOCKED_TITLE_KEYWORDS: tuple[str, ...] = (
    "inprivate",
    "incognito",
    "private browsing",
    "password manager",
    "authenticator",
)

DEFAULT_BLOCKED_DOMAINS: tuple[str, ...] = (
    "1password.com",
    "vault.bitwarden.com",
    "lastpass.com",
    "dashlane.com",
    "keepassxc.org",
)

_INCOGNITO_KEYWORDS: frozenset[str] = frozenset({"inprivate", "incognito", "private browsing"})
_BROWSER_PROCESSES: frozenset[str] = frozenset(
    {"chrome.exe", "msedge.exe", "brave.exe", "firefox.exe", "opera.exe", "vivaldi.exe"}
)
_INTERNAL_BROWSER_SCHEMES: tuple[str, ...] = (
    "chrome://",
    "chrome-untrusted://",
    "edge://",
    "brave://",
    "vivaldi://",
    "opera://",
    "devtools://",
    "chrome-extension://",
    "edge-extension://",
    "moz-extension://",
    "about:",
)

# Always masked from agent capture (even when PrivacyShield is disabled or in pause_frame mode)
# so the Dashboard can stay visible in OS screenshots for debugging without leaking to the agent.
_SELF_APP_EXACT_TITLES: tuple[str, ...] = ("gemini live dashboard",)

RedactionMode = Literal["mask_rects", "pause_frame"]

# Matte dark slate matching Pill aesthetic — completely opaque, zero pixel leakage.
_MASK_FILL = (9, 9, 11)
_MASK_BORDER = (239, 68, 68)
_MASK_TEXT = (244, 244, 245)
_MAX_PRIVATE_WIN_CACHE = 128
_MAX_TITLE_CHARS = 1024


class PrivacyShieldConfig(BaseModel):
    """Zero-Trust validated configuration for Screen Privacy Shield."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    mask_password_fields: bool = True
    mask_incognito_windows: bool = True
    blocked_processes: list[str] = Field(
        default_factory=lambda: list(DEFAULT_BLOCKED_PROCESSES), max_length=64
    )
    blocked_title_keywords: list[str] = Field(
        default_factory=lambda: list(DEFAULT_BLOCKED_TITLE_KEYWORDS), max_length=64
    )
    blocked_domains: list[str] = Field(
        default_factory=lambda: list(DEFAULT_BLOCKED_DOMAINS), max_length=64
    )
    redaction_mode: RedactionMode = "mask_rects"


@dataclass(frozen=True)
class PrivacyRect:
    """Physical screen rectangle (`left, top, right, bottom`) to redact with a reason tag."""

    left: int
    top: int
    right: int
    bottom: int
    reason: str


@dataclass(frozen=True)
class RedactionReport:
    """Summary returned after redacting a captured frame."""

    redacted_count: int = 0
    reasons: tuple[str, ...] = ()
    frame_paused: bool = False


# Win32 helpers for fast Z-ordered top-level window enumeration (Windows-only)
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_DWMWA_CLOAKED = 14

_user32: Any = None
_kernel32: Any = None
_dwmapi: Any = None
_WNDENUMPROC: Any = None

if os.name == "nt":
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _dwmapi.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long


def _is_window_cloaked(hwnd: int) -> bool:
    if _dwmapi is None:
        return False
    cloaked = ctypes.c_uint32(0)
    res = _dwmapi.DwmGetWindowAttribute(hwnd, _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    return res == 0 and bool(cloaked.value)


def _get_process_basename(pid: int) -> str:
    if pid <= 0 or _kernel32 is None:
        return ""
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf_len = ctypes.c_uint32(512)
        buf = ctypes.create_unicode_buffer(512)
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            raw = buf.value.replace("\\", "/")
            return raw.rsplit("/", 1)[-1].lower()
    finally:
        _kernel32.CloseHandle(handle)
    return ""


def _intersect_rect(
    a: tuple[int, int, int, int], b: tuple[int, int, int, int]
) -> tuple[int, int, int, int] | None:
    left = max(a[0], b[0])
    top = max(a[1], b[1])
    right = min(a[2], b[2])
    bottom = min(a[3], b[3])
    if right <= left or bottom <= top:
        return None
    return left, top, right, bottom


def _rect_covers(outer: tuple[int, int, int, int], inner: tuple[int, int, int, int]) -> bool:
    return outer[0] <= inner[0] and outer[1] <= inner[1] and outer[2] >= inner[2] and outer[3] >= inner[3]


def _default_enumerate_windows() -> list[tuple[int, str, str, tuple[int, int, int, int], bool]]:
    """Return Z-ordered visible windows as `(hwnd, process_name, title, rect, is_foreground)`."""
    if _user32 is None or _WNDENUMPROC is None:
        return []
    from ctypes import wintypes

    attach_thread_to_input_desktop()
    fg = int(_user32.GetForegroundWindow() or 0)
    out: list[tuple[int, str, str, tuple[int, int, int, int], bool]] = []
    pid_cache: dict[int, str] = {}

    @_WNDENUMPROC
    def _cb(hwnd: int, _lp: int) -> bool:
        if not hwnd or not _user32.IsWindowVisible(hwnd) or _user32.IsIconic(hwnd):
            return True
        if _is_window_cloaked(hwnd):
            return True
        rc = wintypes.RECT()
        if not _user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return True
        if rc.right - rc.left < 40 or rc.bottom - rc.top < 30:
            return True
        tlen = int(_user32.GetWindowTextLengthW(hwnd) or 0)
        if tlen <= 0:
            return True
        cap = min(tlen + 2, _MAX_TITLE_CHARS + 2)
        tbuf = ctypes.create_unicode_buffer(cap)
        _user32.GetWindowTextW(hwnd, tbuf, cap)
        title = tbuf.value.strip()
        if not title:
            return True
        pid_v = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_v))
        pid = int(pid_v.value)
        proc = pid_cache.get(pid)
        if proc is None:
            proc = _get_process_basename(pid)
            pid_cache[pid] = proc
        out.append(
            (
                int(hwnd),
                proc,
                title,
                (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)),
                int(hwnd) == fg,
            )
        )
        return True

    _user32.EnumWindows(_cb, 0)
    return out


def _compile_rules(
    cfg: PrivacyShieldConfig,
) -> tuple[frozenset[str], tuple[str, ...], tuple[str, ...]]:
    """Pre-normalize configured blocklists once per config update (zero per-frame allocations)."""
    blocked_procs = frozenset(p.strip().lower() for p in cfg.blocked_processes if p and p.strip())
    title_keywords = tuple(
        k_norm
        for k in cfg.blocked_title_keywords
        if (k_norm := k.strip().lower())
        and (cfg.mask_incognito_windows or k_norm not in _INCOGNITO_KEYWORDS)
    )
    blocked_domains = tuple(
        d_norm
        for d in cfg.blocked_domains
        if (d_norm := d.strip().lower().strip("."))
    )
    return blocked_procs, title_keywords, blocked_domains


def _normalize_url_for_check(url: str) -> str:
    """Strip browser-ignored ASCII control chars and unwrap nested `view-source:` prefixes."""
    cleaned = "".join(ch for ch in url if ch not in "\t\r\n\x00").strip().lower()
    for _ in range(4):
        if cleaned.startswith("view-source:"):
            cleaned = cleaned[len("view-source:") :].lstrip()
        else:
            break
    return cleaned


def apply_privacy_mask(
    img: Image.Image,
    monitor: MonitorInfo,
    rects: list[PrivacyRect],
    *,
    redaction_mode: RedactionMode = "mask_rects",
) -> RedactionReport:
    """Redact physical screen rectangles directly inside a Pillow RGB capture buffer.

    Strategy:
        Scales physical monitor coordinates onto the (potentially downscaled) Pillow
        image buffer, clamping strictly within bounds and painting opaque `#09090B`
        masks with a crisp `"PRIVATE · REDACTED"` label. When `redaction_mode == "pause_frame"`
        and at least one blocked window matches, the entire frame is blanked.

    Args:
        img: Mutable Pillow RGB image of the captured monitor.
        monitor: Physical monitor geometry matching `img`.
        rects: List of physical screen rectangles to redact.
        redaction_mode: `"mask_rects"` (selective masking) or `"pause_frame"` (blank whole frame).

    Returns:
        `RedactionReport` describing how many regions were masked and their reasons.
    """
    if not rects:
        return RedactionReport(redacted_count=0, reasons=(), frame_paused=False)

    draw = ImageDraw.Draw(img)
    privacy_rects = [r for r in rects if not r.reason.startswith("self_app:")]
    reasons = tuple(dict.fromkeys(r.reason for r in privacy_rects))

    if redaction_mode == "pause_frame" and any(r.reason.startswith("blocked_") for r in privacy_rects):
        draw.rectangle([0, 0, img.width, img.height], fill=_MASK_FILL)
        label = "PRIVACY SHIELD · CAPTURE PAUSED"
        draw.text((max(16, img.width // 2 - 110), max(16, img.height // 2 - 8)), label, fill=_MASK_TEXT)
        return RedactionReport(redacted_count=len(privacy_rects), reasons=reasons, frame_paused=True)

    scale_x = img.width / float(max(1, monitor.width))
    scale_y = img.height / float(max(1, monitor.height))
    masked = 0

    for rect in rects:
        x1 = max(0, min(img.width, int((rect.left - monitor.left) * scale_x)))
        y1 = max(0, min(img.height, int((rect.top - monitor.top) * scale_y)))
        x2 = max(0, min(img.width, int(round((rect.right - monitor.left) * scale_x))))
        y2 = max(0, min(img.height, int(round((rect.bottom - monitor.top) * scale_y))))
        if x2 <= x1 or y2 <= y1:
            continue
        if rect.reason.startswith("self_app:"):
            draw.rectangle([x1, y1, x2, y2], fill=_MASK_FILL)
            continue
        draw.rectangle([x1, y1, x2, y2], fill=_MASK_FILL, outline=_MASK_BORDER, width=2)
        if (x2 - x1) >= 120 and (y2 - y1) >= 24:
            label = "PRIVATE · REDACTED" if rect.reason == "password_field" else "BLOCKED · REDACTED"
            draw.text((x1 + 8, y1 + max(4, (y2 - y1) // 2 - 6)), label, fill=_MASK_TEXT)
        masked += 1

    return RedactionReport(redacted_count=masked, reasons=reasons, frame_paused=False)


class PrivacyShield:
    """Thread-safe screen redactor combining Win32 window blocklists and UIA `IsPassword` caching."""

    def __init__(
        self,
        *,
        config: PrivacyShieldConfig | None = None,
        uia_engine: UIAutomationEngine | None = None,
        window_enumerator: Callable[[], list[tuple[int, str, str, tuple[int, int, int, int], bool]]] | None = None,
        password_cache_ttl_s: float = 0.25,
    ) -> None:
        self._lock = threading.Lock()
        self._config = (config or PrivacyShieldConfig()).model_copy(deep=True)
        self._blocked_procs, self._title_keywords, self._blocked_domains = _compile_rules(self._config)
        self._config_epoch = 0
        self._uia_engine = uia_engine
        self._enumerate_windows = window_enumerator or _default_enumerate_windows
        self._pw_ttl_s = max(0.05, float(password_cache_ttl_s))
        self._pw_cache_key: tuple[int, tuple[int, int, int, int], int] | None = None
        self._pw_cache_at: float = 0.0
        self._pw_cache_rects: list[tuple[int, int, int, int]] = []
        self._private_win_cache: dict[int, tuple[float, bool]] = {}
        self._private_win_ttl_s: float = 10.0
        self._last_report = RedactionReport()
        self._last_update_ts: float = 0.0
        self._frames_redacted = 0
        self._frames_paused = 0
        self._total_rects_masked = 0
        self._urls_blocked = 0
        self._urls_allowed = 0
        self._pw_cache_hits = 0
        self._pw_cache_misses = 0
        self._priv_cache_hits = 0
        self._priv_cache_misses = 0
        self._enum_errors = 0

    def set_uia_engine(self, uia_engine: UIAutomationEngine | None) -> None:
        """Attach or replace the UI Automation engine used for `IsPassword` queries."""
        with self._lock:
            self._uia_engine = uia_engine
            self._pw_cache_key = None
            self._private_win_cache.clear()
            self._config_epoch += 1

    def get_config(self) -> PrivacyShieldConfig:
        """Return a copy of the active privacy configuration."""
        with self._lock:
            return self._config.model_copy(deep=True)

    def update_config(self, config: PrivacyShieldConfig) -> PrivacyShieldConfig:
        """Replace active privacy configuration and clear cached password field rects."""
        with self._lock:
            self._config = config.model_copy(deep=True)
            self._blocked_procs, self._title_keywords, self._blocked_domains = _compile_rules(self._config)
            self._pw_cache_key = None
            self._private_win_cache.clear()
            self._config_epoch += 1
            return self._config.model_copy(deep=True)

    def status(self) -> dict[str, object]:
        """Return lightweight telemetry status for `/api/privacy` and Pill badge display."""
        with self._lock:
            cfg = self._config
            rep = self._last_report
            age_ms = round((time.monotonic() - self._last_update_ts) * 1000.0, 1) if self._last_update_ts else None
        return {
            "enabled": cfg.enabled,
            "redacted_count": rep.redacted_count,
            "reasons": list(rep.reasons),
            "frame_paused": rep.frame_paused,
            "last_checked_ms_ago": age_ms,
        }

    def debug_snapshot(self) -> dict[str, Any]:
        """Return privacy-safe redaction and cache counters (no URLs, titles, or coords)."""
        with self._lock:
            return {
                "enabled": self._config.enabled,
                "redaction_mode": self._config.redaction_mode,
                "config_epoch": self._config_epoch,
                "blocked_procs_count": len(self._blocked_procs),
                "title_keywords_count": len(self._title_keywords),
                "blocked_domains_count": len(self._blocked_domains),
                "private_win_cache_size": len(self._private_win_cache),
                "frames_redacted": self._frames_redacted,
                "frames_paused": self._frames_paused,
                "total_rects_masked": self._total_rects_masked,
                "urls_blocked": self._urls_blocked,
                "urls_allowed": self._urls_allowed,
                "pw_cache_hits": self._pw_cache_hits,
                "pw_cache_misses": self._pw_cache_misses,
                "priv_cache_hits": self._priv_cache_hits,
                "priv_cache_misses": self._priv_cache_misses,
                "enum_errors": self._enum_errors,
            }

    def format_debug_report(self) -> str:
        """Return a compact single-line testing-mode summary."""
        s = self.debug_snapshot()
        return (
            f"PrivacyShield enabled={s['enabled']} mode={s['redaction_mode']} "
            f"frames={s['frames_redacted']} paused={s['frames_paused']} rects={s['total_rects_masked']} "
            f"urls_blocked={s['urls_blocked']}/{s['urls_blocked'] + s['urls_allowed']} "
            f"pw_cache={s['pw_cache_hits']}h/{s['pw_cache_misses']}m enum_err={s['enum_errors']}"
        )

    def is_url_blocked(self, url: str) -> tuple[bool, str | None]:
        """Return `(True, reason)` if a browser URL matches blocked domains or private schemes."""
        with self._lock:
            enabled = self._config.enabled
            blocked_domains = self._blocked_domains
        if not enabled or not url:
            return False, None

        low = _normalize_url_for_check(url)
        if not low:
            return False, None

        if low.startswith(_INTERNAL_BROWSER_SCHEMES):
            with self._lock:
                self._urls_blocked += 1
            return True, "browser_internal_page"

        parse_target = low if ("://" in low or ":" in low.split("/", 1)[0]) else f"https://{low}"
        try:
            host = (urlparse(parse_target).hostname or "").lower().rstrip(".")
        except Exception:
            host = ""

        if host:
            for d in blocked_domains:
                if host == d or host.endswith(f".{d}"):
                    with self._lock:
                        self._urls_blocked += 1
                    return True, f"blocked_domain:{d}"

        with self._lock:
            self._urls_allowed += 1
        return False, None

    def is_window_blocked(self, process_name: str, window_title: str) -> tuple[bool, str | None]:
        """Return `(True, reason)` if a window matches blocked processes or blocked title keywords."""
        with self._lock:
            if not self._config.enabled:
                return False, None
            blocked_procs = self._blocked_procs
            title_keywords = self._title_keywords
        proc_low = (process_name or "").strip().lower()
        title_low = (window_title or "").strip().lower()
        if proc_low and proc_low in blocked_procs:
            return True, f"blocked_process:{proc_low}"
        if title_low:
            for kw in title_keywords:
                if kw in title_low:
                    return True, f"blocked_title:{kw}"
        return False, None

    def _get_password_rects_cached(
        self, hwnd: int, win_rect: tuple[int, int, int, int], monitor: MonitorInfo
    ) -> list[tuple[int, int, int, int]]:
        with self._lock:
            uia = self._uia_engine
            epoch = self._config_epoch
            cache_key = (hwnd, win_rect, monitor.index)
            now = time.monotonic()
            if self._pw_cache_key == cache_key and (now - self._pw_cache_at) < self._pw_ttl_s:
                self._pw_cache_hits += 1
                return list(self._pw_cache_rects)
            self._pw_cache_misses += 1
        if uia is None or not hwnd:
            return []
        try:
            rects = uia.find_password_field_rects(hwnd, monitor)
        except Exception as exc:
            logger.debug("privacy_shield: password rect lookup failed (%s)", exc)
            rects = []
        with self._lock:
            if self._config_epoch == epoch:
                self._pw_cache_key = cache_key
                self._pw_cache_at = time.monotonic()
                self._pw_cache_rects = list(rects)
        return rects

    def _is_private_browser_window_cached(self, hwnd: int, proc_low: str) -> bool:
        """Detect Incognito/InPrivate browser windows via UIA with a 10s per-HWND cache."""
        if not hwnd or proc_low not in _BROWSER_PROCESSES:
            return False
        now = time.monotonic()
        with self._lock:
            uia = self._uia_engine
            epoch = self._config_epoch
            cached = self._private_win_cache.get(hwnd)
            if cached is not None and (now - cached[0]) < self._private_win_ttl_s:
                self._priv_cache_hits += 1
                return cached[1]
            self._priv_cache_misses += 1
        if uia is None or not hasattr(uia, "is_private_browser_window"):
            return False
        try:
            is_priv = bool(uia.is_private_browser_window(hwnd))
        except Exception as exc:
            logger.debug("privacy_shield: private-window check failed (%s)", exc)
            is_priv = False
        now_after = time.monotonic()
        with self._lock:
            if self._config_epoch == epoch:
                if len(self._private_win_cache) >= _MAX_PRIVATE_WIN_CACHE:
                    expired = [
                        k for k, (ts, _val) in self._private_win_cache.items() if (now_after - ts) >= self._private_win_ttl_s
                    ]
                    for k in expired:
                        del self._private_win_cache[k]
                    while len(self._private_win_cache) >= _MAX_PRIVATE_WIN_CACHE:
                        oldest = min(self._private_win_cache, key=lambda k: self._private_win_cache[k][0])
                        del self._private_win_cache[oldest]
                self._private_win_cache[hwnd] = (now_after, is_priv)
        return is_priv

    def get_redaction_rects(self, monitor: MonitorInfo) -> list[PrivacyRect]:
        """Compute physical screen rectangles to mask on `monitor` with Z-order occlusion awareness."""
        with self._lock:
            cfg = self._config
            blocked_procs = self._blocked_procs if cfg.enabled else frozenset()
            title_keywords = self._title_keywords if cfg.enabled else ()

        mon_rect = (monitor.left, monitor.top, monitor.left + monitor.width, monitor.top + monitor.height)
        results: list[PrivacyRect] = []
        covering_rects: list[tuple[int, int, int, int]] = []
        fg_entry: tuple[int, tuple[int, int, int, int]] | None = None

        try:
            windows = self._enumerate_windows()
        except Exception as exc:
            with self._lock:
                self._enum_errors += 1
            logger.debug("privacy_shield: window enumeration failed (%s)", exc)
            windows = []

        for hwnd, proc, title, win_rect, is_fg in windows:
            inter = _intersect_rect(win_rect, mon_rect)
            if inter is None:
                continue
            if is_fg:
                fg_entry = (hwnd, inter)

            # Skip windows fully occluded by a higher Z-order non-blocked window
            occluded = any(_rect_covers(upper, inter) for upper in covering_rects)
            proc_low = (proc or "").lower()
            title_low = (title or "").lower()

            matched_reason: str | None = None
            if title_low in _SELF_APP_EXACT_TITLES:
                matched_reason = "self_app:dashboard"
            elif proc_low and proc_low in blocked_procs:
                matched_reason = f"blocked_process:{proc_low}"
            else:
                for kw in title_keywords:
                    if kw in title_low:
                        matched_reason = f"blocked_title:{kw}"
                        break
                if (
                    matched_reason is None
                    and cfg.enabled
                    and cfg.mask_incognito_windows
                    and not occluded
                    and self._is_private_browser_window_cached(hwnd, proc_low)
                ):
                    matched_reason = "blocked_title:incognito"

            if matched_reason and not occluded:
                results.append(PrivacyRect(inter[0], inter[1], inter[2], inter[3], matched_reason))
            elif not matched_reason:
                covering_rects.append(inter)

        # Mask password inputs on the visible foreground window (even if not in blocklist!)
        if cfg.enabled and cfg.mask_password_fields and fg_entry is not None:
            fg_hwnd, fg_rect = fg_entry
            # Skip redundant UIA query if the entire foreground window is already masked
            if not any(
                r.reason.startswith(("blocked_", "self_app:"))
                and _rect_covers((r.left, r.top, r.right, r.bottom), fg_rect)
                for r in results
            ):
                for pr in self._get_password_rects_cached(fg_hwnd, fg_rect, monitor):
                    clipped = _intersect_rect(pr, mon_rect)
                    if clipped is not None:
                        results.append(
                            PrivacyRect(clipped[0], clipped[1], clipped[2], clipped[3], "password_field")
                        )

        return results

    def redact_image(self, img: Image.Image, monitor: MonitorInfo) -> RedactionReport:
        """Apply active privacy redactions and always-on self-app masking to `img` in-place."""
        with self._lock:
            cfg = self._config
        rects = self.get_redaction_rects(monitor)
        report = apply_privacy_mask(
            img,
            monitor,
            rects,
            redaction_mode=cfg.redaction_mode if cfg.enabled else "mask_rects",
        )
        with self._lock:
            self._last_report = report
            self._last_update_ts = time.monotonic()
            self._frames_redacted += 1
            if report.frame_paused:
                self._frames_paused += 1
            self._total_rects_masked += report.redacted_count
        return report
