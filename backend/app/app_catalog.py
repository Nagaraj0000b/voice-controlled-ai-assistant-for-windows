"""Universal Windows App Discovery Catalog & Live Window Identity Introspector (v1.10.0).

Provides:
- Broadened, TTL-cached discovery across Start Menu shortcuts, Taskbar pinned shortcuts,
  Desktop shortcuts (including OneDrive Desktop), Windows `shell:AppsFolder` (UWP/MSIX/Store),
  Registry `Uninstall` entries, and `%LOCALAPPDATA%\\Programs`.
- STA-isolated `.lnk` metadata resolution (`TargetPath`, `Arguments`, `WorkingDirectory`,
  `Description`) so shortcut launches can verify the real spawned executable.
- Live window identity introspection (`exe_path`, `ApplicationFrameHost.exe` child CoreWindow
  PID resolution, `GetApplicationUserModelId` AUMID extraction, safe Chromium/Edge PWA flag
  extraction, and `.lnk` cross-referencing) powering Teach-by-Demonstration app bindings.
- Multi-tier query scoring (exact, exe stem, acronym, prefix, token/version, filler-relaxed,
  substring) plus ambiguity detection for competing unbound candidates.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import shlex
import threading
import time
from typing import Any, Literal, Sequence
if os.name == "nt":
    from ctypes import wintypes
    import winreg
else:
    wintypes = None  # type: ignore[assignment]
    winreg = None  # type: ignore[assignment]

import psutil
from pydantic import BaseModel, ConfigDict, Field

from .memory_store import detect_secret_reason, normalize_app_alias_key

logger = logging.getLogger(__name__)

AppCatalogSource = Literal[
    "start_menu",
    "taskbar",
    "desktop",
    "apps_folder",
    "uninstall_reg",
    "local_programs",
]

_UNINSTALL_KEYWORDS: tuple[str, ...] = (
    "uninstall",
    "readme",
    "release notes",
    "help",
    "manual",
    "website",
    "changelog",
    "license",
    "documentation",
    "updater",
    "update",
    "setup",
    "installer",
    "crashpad",
    "crashhandler",
    "redistributable",
)

_GENERIC_FILLER_TOKENS: frozenset[str] = frozenset(
    {
        "app",
        "application",
        "desktop",
        "ide",
        "editor",
        "browser",
        "program",
        "software",
        "tool",
        "client",
        "window",
    }
)

_GENERIC_HOST_EXE_STEMS: frozenset[str] = frozenset(
    {
        "applicationframehost",
        "chrome_proxy",
        "msedge_proxy",
        "brave_proxy",
        "electron",
        "python",
        "pythonw",
        "java",
        "javaw",
        "node",
        "cmd",
        "powershell",
        "pwsh",
        "explorer",
        "rundll32",
        "svchost",
    }
)

_BROWSER_PROXY_STEMS: frozenset[str] = frozenset(
    {"chrome_proxy", "msedge_proxy", "brave_proxy", "chrome", "msedge", "brave"}
)

_FORBIDDEN_ARG_CHARS: frozenset[str] = frozenset(";&|`$<>\"'\n\r\x00")
_SAFE_PWA_FLAG_PREFIXES: tuple[str, ...] = (
    "--profile-directory=",
    "--app-id=",
    "--app=https://",
    "--app=http://",
)

_CATALOG_LOCK = threading.Lock()
_SHORTCUT_CACHE: tuple[float, list[tuple[str, str, str]]] = (0.0, [])
_APPS_FOLDER_CACHE: tuple[float, list[tuple[str, str]]] = (0.0, [])
_UNINSTALL_CACHE: tuple[float, list[tuple[str, str]]] = (0.0, [])
_LOCAL_PROGRAMS_CACHE: tuple[float, list[tuple[str, str]]] = (0.0, [])
_LNK_META_CACHE: dict[str, tuple[int, int, "LnkMetadata"]] = {}
_CATALOG_STATS: dict[str, int] = {
    "lnk_cache_hits": 0,
    "lnk_cache_misses": 0,
    "lnk_sta_batches": 0,
    "shortcut_scans": 0,
    "apps_folder_scans": 0,
    "uninstall_scans": 0,
    "local_programs_scans": 0,
    "searches": 0,
}

_SHORTCUT_TTL_S = 120.0
_APPS_FOLDER_TTL_S = 300.0
_UNINSTALL_TTL_S = 300.0
_LOCAL_PROGRAMS_TTL_S = 180.0
_MAX_LNK_CACHE = 512


def debug_snapshot() -> dict[str, Any]:
    """Return privacy-safe discovery cache sizes and scan counters (no file paths)."""
    with _CATALOG_LOCK:
        return {
            "shortcut_cache_size": len(_SHORTCUT_CACHE[1]),
            "apps_folder_cache_size": len(_APPS_FOLDER_CACHE[1]),
            "uninstall_cache_size": len(_UNINSTALL_CACHE[1]),
            "local_programs_cache_size": len(_LOCAL_PROGRAMS_CACHE[1]),
            "lnk_meta_cache_size": len(_LNK_META_CACHE),
            "stats": dict(_CATALOG_STATS),
        }


def format_debug_report() -> str:
    """Return a compact single-line testing-mode summary."""
    snap = debug_snapshot()
    s = snap["stats"]
    return (
        f"AppCatalog shortcuts={snap['shortcut_cache_size']} apps_folder={snap['apps_folder_cache_size']} "
        f"uninstall={snap['uninstall_cache_size']} lnk_cache={snap['lnk_meta_cache_size']} "
        f"({s['lnk_cache_hits']}h/{s['lnk_cache_misses']}m batches={s['lnk_sta_batches']}) "
        f"searches={s['searches']}"
    )

# ---------------------------------------------------------------------------
# Win32 Non-Admin-Safe Process / Window / AUMID Signatures
# ---------------------------------------------------------------------------

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_INSUFFICIENT_BUFFER = 122

_user32: Any = None
_kernel32: Any = None
_WNDENUMPROC: Any = None
_get_aumid_fn: Any = None

if os.name == "nt":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    _user32.EnumChildWindows.argtypes = [wintypes.HWND, _WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumChildWindows.restype = wintypes.BOOL
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = ctypes.c_void_p
    _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

    _get_aumid_fn = getattr(_kernel32, "GetApplicationUserModelId", None)
    if _get_aumid_fn is not None:
        _get_aumid_fn.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.UINT),
            wintypes.LPWSTR,
        ]
        _get_aumid_fn.restype = wintypes.LONG


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LnkMetadata:
    """Resolved target metadata extracted from a Windows `.lnk` shell shortcut."""

    target_path: str = ""
    arguments: tuple[str, ...] = ()
    working_dir: str = ""
    description: str = ""


class DiscoveredApp(BaseModel):
    """Single installed Windows application discovered from shortcuts, AppsFolder, or registry."""

    model_config = ConfigDict(extra="forbid")

    display_name: str
    launch_kind: Literal["executable", "shortcut", "aumid", "app_uri"]
    launch_target: str
    launch_args: list[str] = Field(default_factory=list)
    working_dir: str = ""
    resolved_exe_path: str = ""
    process_name: str = ""
    aumid: str = ""
    source: AppCatalogSource = "start_menu"
    description: str = ""


class WindowIdentity(BaseModel):
    """Concrete OS identity captured from a live Windows window for Teach-by-Demonstration."""

    model_config = ConfigDict(extra="forbid")

    hwnd: int
    pid: int
    effective_pid: int
    title: str
    process_name: str
    exe_path: str = ""
    aumid: str = ""
    window_class: str = ""
    safe_launch_args: list[str] = Field(default_factory=list)
    matched_shortcut_path: str = ""
    matched_shortcut_name: str = ""
    is_browser_pwa: bool = False
    suggested_launch_kind: Literal["executable", "shortcut", "aumid", "app_uri"] = "executable"
    suggested_launch_target: str = ""
    suggested_launch_args: list[str] = Field(default_factory=list)
    suggested_window_title_hint: str = ""


# ---------------------------------------------------------------------------
# Live Process / Window / AUMID Helpers
# ---------------------------------------------------------------------------


def get_window_class_name(hwnd: int) -> str:
    """Return the Win32 class name for ``hwnd`` (empty string if unavailable)."""
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    n = int(_user32.GetClassNameW(hwnd, buf, 256))
    return buf.value if n > 0 else ""


def get_process_exe_path(pid: int) -> str:
    """Return full executable image path for ``pid`` via ``QueryFullProcessImageNameW``."""
    if pid <= 0:
        return ""
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value.strip()
        return ""
    finally:
        _kernel32.CloseHandle(handle)


def get_process_aumid(pid: int) -> str:
    """Return the packaged Windows AppUserModelID (AUMID) for ``pid``, or empty string if unpackaged."""
    if pid <= 0 or _get_aumid_fn is None:
        return ""
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        length = wintypes.UINT(0)
        rc = int(_get_aumid_fn(handle, ctypes.byref(length), None))
        if rc != _ERROR_INSUFFICIENT_BUFFER or length.value <= 1 or length.value > 512:
            return ""
        buf = ctypes.create_unicode_buffer(int(length.value))
        rc2 = int(_get_aumid_fn(handle, ctypes.byref(length), buf))
        if rc2 == 0:
            return buf.value.strip()
        return ""
    except Exception:
        return ""
    finally:
        _kernel32.CloseHandle(handle)


def resolve_effective_window_pid(hwnd: int, outer_pid: int, process_name: str = "") -> int:
    """Resolve the real hosted app PID for UWP/MSIX ``ApplicationFrameHost.exe`` windows.

    Strategy
    --------
    Packaged UWP apps on Windows 11 are hosted inside ``ApplicationFrameHost.exe`` whose top-level
    HWND belongs to the host frame rather than the packaged app process. Enumerating child windows
    exposes the hosted ``Windows.UI.Core.CoreWindow`` child whose PID belongs to the real app,
    enabling exact ``exe_path`` and ``GetApplicationUserModelId`` introspection.
    """
    if not hwnd or outer_pid <= 0:
        return outer_pid
    if process_name and process_name.strip().lower() != "applicationframehost.exe":
        return outer_pid

    found_pid = outer_pid

    @_WNDENUMPROC
    def _child_cb(child_hwnd: int, _lparam: int) -> bool:
        nonlocal found_pid
        cpid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(child_hwnd, ctypes.byref(cpid))
        if cpid.value and int(cpid.value) != outer_pid:
            found_pid = int(cpid.value)
            return False
        return True

    try:
        _user32.EnumChildWindows(hwnd, _child_cb, 0)
    except Exception:
        return outer_pid
    return found_pid


def extract_safe_pwa_args(cmdline: list[str] | None) -> tuple[list[str], bool]:
    """Extract only allowlisted, secret-free Chromium/Edge PWA identity flags from ``cmdline``.

    Parameters
    ----------
    cmdline:
        Raw argv list from ``psutil.Process(pid).cmdline()`` or a ``.lnk`` shortcut.

    Returns
    -------
    tuple[list[str], bool]
        ``(safe_args, is_browser_pwa)`` where ``is_browser_pwa`` is True iff an ``--app-id=``
        or ``--app=http(s)://`` flag was found.
    """
    if not cmdline:
        return [], False
    safe_args: list[str] = []
    is_pwa = False
    for raw in cmdline[1:] if len(cmdline) > 1 and not str(cmdline[0]).startswith("--") else cmdline:
        tok = str(raw or "").strip()
        if not tok or len(tok) > 400:
            continue
        if any(ch in _FORBIDDEN_ARG_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in tok):
            continue
        low = tok.lower()
        if not any(low.startswith(pref) for pref in _SAFE_PWA_FLAG_PREFIXES):
            continue
        if detect_secret_reason(tok):
            continue
        if low.startswith(("--app-id=", "--app=http://", "--app=https://")):
            is_pwa = True
        if tok not in safe_args:
            safe_args.append(tok)
        if len(safe_args) >= 4:
            break
    return safe_args, is_pwa


# ---------------------------------------------------------------------------
# `.lnk` Shortcut Resolution (STA-Isolated COM + mtime Cache)
# ---------------------------------------------------------------------------


def _parse_shortcut_arguments(raw_args: str) -> tuple[str, ...]:
    """Split a `.lnk` argument string safely while dropping malformed or unsafe tokens."""
    cleaned = (raw_args or "").strip()
    if not cleaned:
        return ()
    try:
        tokens = shlex.split(cleaned, posix=False)
    except ValueError:
        return ()
    result: list[str] = []
    for tok in tokens[:8]:
        unquoted = tok.strip()
        if len(unquoted) >= 2 and unquoted[0] == unquoted[-1] and unquoted[0] in ('"', "'"):
            unquoted = unquoted[1:-1]
        if not unquoted or len(unquoted) > 512:
            continue
        if any(ch in _FORBIDDEN_ARG_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in unquoted):
            continue
        result.append(unquoted)
    return tuple(result)


def _store_lnk_meta_locked(cache_key: str, sig_mtime: int, sig_size: int, meta: LnkMetadata) -> None:
    _LNK_META_CACHE.pop(cache_key, None)
    _LNK_META_CACHE[cache_key] = (sig_mtime, sig_size, meta)
    while len(_LNK_META_CACHE) > _MAX_LNK_CACHE:
        oldest = next(iter(_LNK_META_CACHE))
        del _LNK_META_CACHE[oldest]


def resolve_lnk_metadata_batch(lnk_paths: Sequence[str]) -> dict[str, LnkMetadata]:
    """Resolve `.lnk` metadata for multiple shortcuts inside ONE STA COM worker thread.

    Eliminates N thread spawns and N `WScript.Shell` COM initializations during full catalog
    discovery and live window matching while keeping per-file `(mtime_ns, size)` caching.
    """
    results: dict[str, LnkMetadata] = {}
    pending: list[tuple[str, str, int, int]] = []  # (orig, cache_key, mtime_ns, size)
    seen_pending: set[str] = set()

    for raw in lnk_paths:
        cleaned = (raw or "").strip().strip('"')
        if not cleaned or not cleaned.lower().endswith(".lnk") or "\x00" in cleaned:
            continue
        p = Path(cleaned)
        try:
            st = p.stat()
        except OSError:
            continue
        cache_key = str(p).lower()
        with _CATALOG_LOCK:
            cached = _LNK_META_CACHE.get(cache_key)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                _CATALOG_STATS["lnk_cache_hits"] += 1
                results[cache_key] = cached[2]
                continue
        if cache_key not in seen_pending:
            seen_pending.add(cache_key)
            pending.append((str(p), cache_key, st.st_mtime_ns, st.st_size))

    if not pending:
        return results

    resolved_batch: dict[str, LnkMetadata] = {}

    def _run_sta_batch() -> None:
        import comtypes
        import comtypes.client

        co_inited = False
        try:
            comtypes.CoInitialize()
            co_inited = True
        except OSError:
            co_inited = False
        try:
            wsh = comtypes.client.CreateObject("WScript.Shell")
            for orig_path, ckey, _mt, _sz in pending:
                try:
                    sc = wsh.CreateShortcut(orig_path)
                    target = os.path.expandvars(str(getattr(sc, "TargetPath", "") or "").strip())
                    raw_args = str(getattr(sc, "Arguments", "") or "").strip()
                    workdir = os.path.expandvars(str(getattr(sc, "WorkingDirectory", "") or "").strip())
                    desc = str(getattr(sc, "Description", "") or "").strip()
                    resolved_batch[ckey] = LnkMetadata(
                        target_path=target,
                        arguments=_parse_shortcut_arguments(raw_args),
                        working_dir=workdir,
                        description=desc[:200],
                    )
                except Exception:
                    resolved_batch[ckey] = LnkMetadata()
        except Exception:
            for _orig, ckey, _mt, _sz in pending:
                resolved_batch.setdefault(ckey, LnkMetadata())
        finally:
            if co_inited:
                try:
                    comtypes.CoUninitialize()
                except Exception:
                    pass

    timeout_s = min(8.0, max(2.5, 0.03 * len(pending) + 2.0))
    worker = threading.Thread(target=_run_sta_batch, name="lnk-meta-batch", daemon=True)
    worker.start()
    worker.join(timeout=timeout_s)

    with _CATALOG_LOCK:
        _CATALOG_STATS["lnk_sta_batches"] += 1
        _CATALOG_STATS["lnk_cache_misses"] += len(pending)
        for _orig, ckey, mt, sz in pending:
            meta = resolved_batch.get(ckey, LnkMetadata())
            _store_lnk_meta_locked(ckey, mt, sz, meta)
            results[ckey] = meta

    return results


def resolve_lnk_metadata(lnk_path: str) -> LnkMetadata:
    """Resolve target path, arguments, working dir, and description from a Windows `.lnk` file."""
    cleaned = (lnk_path or "").strip().strip('"')
    if not cleaned or not cleaned.lower().endswith(".lnk") or "\x00" in cleaned:
        return LnkMetadata()
    cache_key = str(Path(cleaned)).lower()
    batch = resolve_lnk_metadata_batch([cleaned])
    return batch.get(cache_key, LnkMetadata())


# ---------------------------------------------------------------------------
# Broadened Windows App Discovery (TTL-Cached)
# ---------------------------------------------------------------------------


def clear_catalog_caches() -> None:
    """Invalidate all in-process app discovery caches (useful for tests or after installs)."""
    global _SHORTCUT_CACHE, _APPS_FOLDER_CACHE, _UNINSTALL_CACHE, _LOCAL_PROGRAMS_CACHE
    with _CATALOG_LOCK:
        _SHORTCUT_CACHE = (0.0, [])
        _APPS_FOLDER_CACHE = (0.0, [])
        _UNINSTALL_CACHE = (0.0, [])
        _LOCAL_PROGRAMS_CACHE = (0.0, [])
        _LNK_META_CACHE.clear()


def _shortcut_roots() -> list[tuple[AppCatalogSource, Path]]:
    """Return ordered `(source, directory)` roots for Taskbar pins, Start Menu, and Desktop."""
    roots: list[tuple[AppCatalogSource, Path]] = []
    appdata = os.environ.get("APPDATA", "")
    progdata = os.environ.get("ProgramData", "")
    public_dir = os.environ.get("PUBLIC", "")
    home = Path.home()

    if appdata:
        roots.append(
            (
                "taskbar",
                Path(appdata) / "Microsoft" / "Internet Explorer" / "Quick Launch" / "User Pinned" / "TaskBar",
            )
        )
        roots.append(("start_menu", Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs"))
    if progdata:
        roots.append(("start_menu", Path(progdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs"))

    desktop_candidates: list[Path] = [home / "Desktop"]
    for env_var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        od = os.environ.get(env_var, "").strip()
        if od:
            desktop_candidates.append(Path(od) / "Desktop")
    if public_dir:
        desktop_candidates.append(Path(public_dir) / "Desktop")

    seen_dirs: set[str] = set()
    for d in desktop_candidates:
        key = str(d).lower()
        if key not in seen_dirs:
            seen_dirs.add(key)
            roots.append(("desktop", d))
    return roots


def discover_shortcuts() -> list[tuple[str, str, AppCatalogSource]]:
    """Return TTL-cached ``(display_name, lnk_path, source)`` across Taskbar, Start Menu, and Desktop."""
    global _SHORTCUT_CACHE
    now = time.monotonic()
    with _CATALOG_LOCK:
        cached_at, cached_items = _SHORTCUT_CACHE
        if cached_items and (now - cached_at) < _SHORTCUT_TTL_S:
            return list(cached_items)  # type: ignore[return-value]

    items: list[tuple[str, str, AppCatalogSource]] = []
    seen_paths: set[str] = set()
    for source, root in _shortcut_roots():
        if not root.is_dir():
            continue
        try:
            iterator = root.glob("*.lnk") if source in ("taskbar", "desktop") else root.rglob("*.lnk")
            for entry in iterator:
                full = str(entry)
                low = full.lower()
                if low in seen_paths:
                    continue
                seen_paths.add(low)
                items.append((entry.stem, full, source))
        except OSError:
            continue

    with _CATALOG_LOCK:
        _SHORTCUT_CACHE = (now, items)  # type: ignore[assignment]
    return items


def _enumerate_apps_folder_com() -> list[tuple[str, str]]:
    """Enumerate installed Windows Start/UWP/MSIX apps from ``shell:AppsFolder`` via STA COM."""
    result: list[tuple[str, str]] = []

    def _run_sta() -> None:
        import comtypes
        import comtypes.client

        co_inited = False
        try:
            comtypes.CoInitialize()
            co_inited = True
        except OSError:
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

    worker = threading.Thread(target=_run_sta, name="appsfolder-catalog-enum", daemon=True)
    worker.start()
    worker.join(timeout=4.0)
    return result


def discover_apps_folder() -> list[tuple[str, str]]:
    """Return TTL-cached ``(display_name, aumid_or_shell_path)`` entries from ``shell:AppsFolder``."""
    global _APPS_FOLDER_CACHE
    now = time.monotonic()
    with _CATALOG_LOCK:
        cached_at, cached_items = _APPS_FOLDER_CACHE
        if cached_items and (now - cached_at) < _APPS_FOLDER_TTL_S:
            return list(cached_items)

    items = _enumerate_apps_folder_com()
    if items:
        with _CATALOG_LOCK:
            _APPS_FOLDER_CACHE = (now, items)
    return items


def _extract_exe_from_display_icon(raw_icon: str) -> str:
    """Parse an executable path from a Windows Registry ``DisplayIcon`` value."""
    cleaned = (raw_icon or "").strip()
    if not cleaned or any(ch in cleaned for ch in "\x00\r\n"):
        return ""
    if cleaned.startswith('"'):
        end = cleaned.find('"', 1)
        if end > 1:
            cleaned = cleaned[1:end]
    elif "," in cleaned:
        cleaned = cleaned.split(",", 1)[0].strip()
    expanded = os.path.expandvars(cleaned.strip('"').strip())
    if expanded.lower().endswith(".exe") and Path(expanded).is_file():
        return expanded
    return ""


def _is_helper_exe(exe_path: str) -> bool:
    """Return True if an executable filename looks like an uninstaller, updater, or crash helper."""
    stem = Path(exe_path).stem.lower()
    return any(tok in stem for tok in ("unins", "setup", "install", "update", "squirrel", "crash", "elevate", "helper"))


def discover_uninstall_registry_apps() -> list[tuple[str, str]]:
    """Return TTL-cached ``(display_name, exe_path)`` entries from Windows Uninstall registry keys."""
    global _UNINSTALL_CACHE
    now = time.monotonic()
    with _CATALOG_LOCK:
        cached_at, cached_items = _UNINSTALL_CACHE
        if cached_items and (now - cached_at) < _UNINSTALL_TTL_S:
            return list(cached_items)

    items: list[tuple[str, str]] = []
    seen: set[str] = set()
    reg_paths = (
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    for hive, subkey in reg_paths:
        try:
            with winreg.OpenKey(hive, subkey) as root_key:
                idx = 0
                while idx < 1000:
                    try:
                        child_name = winreg.EnumKey(root_key, idx)
                    except OSError:
                        break
                    idx += 1
                    try:
                        with winreg.OpenKey(root_key, child_name) as app_key:
                            disp_name, _ = winreg.QueryValueEx(app_key, "DisplayName")
                            name = str(disp_name or "").strip()
                            if not name:
                                continue
                            exe_path = ""
                            try:
                                disp_icon, _ = winreg.QueryValueEx(app_key, "DisplayIcon")
                                exe_path = _extract_exe_from_display_icon(str(disp_icon or ""))
                            except OSError:
                                pass
                            if not exe_path:
                                try:
                                    inst_loc, _ = winreg.QueryValueEx(app_key, "InstallLocation")
                                    loc = Path(os.path.expandvars(str(inst_loc or "").strip().strip('"')))
                                    if loc.is_dir():
                                        name_key = normalize_app_alias_key(name)
                                        for cand in loc.glob("*.exe"):
                                            if _is_helper_exe(str(cand)):
                                                continue
                                            if normalize_app_alias_key(cand.stem) == name_key or not exe_path:
                                                exe_path = str(cand)
                                                if normalize_app_alias_key(cand.stem) == name_key:
                                                    break
                                except OSError:
                                    pass
                            if not exe_path or _is_helper_exe(exe_path):
                                continue
                            dedup = f"{name.lower()}|{exe_path.lower()}"
                            if dedup not in seen:
                                seen.add(dedup)
                                items.append((name, exe_path))
                    except OSError:
                        continue
        except OSError:
            continue

    with _CATALOG_LOCK:
        _UNINSTALL_CACHE = (now, items)
    return items


def discover_local_programs_exes() -> list[tuple[str, str]]:
    """Return TTL-cached ``(display_name, exe_path)`` for top-level apps in ``%LOCALAPPDATA%\\Programs``."""
    global _LOCAL_PROGRAMS_CACHE
    now = time.monotonic()
    with _CATALOG_LOCK:
        cached_at, cached_items = _LOCAL_PROGRAMS_CACHE
        if cached_items and (now - cached_at) < _LOCAL_PROGRAMS_TTL_S:
            return list(cached_items)

    items: list[tuple[str, str]] = []
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        prog_root = Path(local_app) / "Programs"
        if prog_root.is_dir():
            try:
                for child in prog_root.iterdir():
                    if not child.is_dir():
                        continue
                    try:
                        for exe in child.glob("*.exe"):
                            full = str(exe)
                            if _is_helper_exe(full):
                                continue
                            items.append((exe.stem, full))
                    except OSError:
                        continue
            except OSError:
                pass

    with _CATALOG_LOCK:
        _LOCAL_PROGRAMS_CACHE = (now, items)
    return items


# ---------------------------------------------------------------------------
# Multi-Tier App Query Scoring & Ambiguity Detection
# ---------------------------------------------------------------------------


def _normalize_version_tokens(tokens: list[str]) -> list[str]:
    """Normalize trailing ``.0`` version tokens (e.g. ``2.0`` -> ``2``) for resilient matching."""
    out: list[str] = []
    for tok in tokens:
        if re.fullmatch(r"\d+\.0+", tok):
            out.append(tok.split(".", 1)[0])
        else:
            out.append(tok)
    return out


def _build_acronyms(tokens: list[str]) -> set[str]:
    """Build compact acronyms & partial shorthands (e.g. ``Visual Studio Code`` -> ``vsc``, ``vs code``)."""
    acronyms: set[str] = set()
    if len(tokens) >= 2:
        acronyms.add("".join(t[0] for t in tokens if t))
    if len(tokens) >= 3:
        # e.g. ["visual", "studio", "code", "insiders"] -> "vs code insiders" & "vscode insiders"
        first_two = tokens[0][0] + tokens[1][0]
        rest = " ".join(tokens[2:])
        acronyms.add(f"{first_two} {rest}")
        acronyms.add(f"{first_two}{tokens[2]}" + (f" {' '.join(tokens[3:])}" if len(tokens) > 3 else ""))
    return acronyms


def score_app_query(
    query: str,
    candidate_name: str,
    *,
    exe_stem: str = "",
    description: str = "",
) -> int:
    """Score how closely a discovered Windows app matches ``query``.

    Strategy
    --------
    - Rejects uninstaller/help/updater entries unless explicitly asked for in ``query``.
    - Ranks exact display name (100) > exact non-generic exe stem (92) > acronym/shorthand (88)
      > prefix match (78-89) > all-token/version match (70-84) > filler-relaxed fallback (62-72,
      ignoring generic suffixes like ``"IDE"``, ``"app"``, ``"desktop"`` only when substantive
      tokens remain) > substring match (45-60).

    Parameters
    ----------
    query:
        Spoken or typed application name.
    candidate_name:
        Display name of the shortcut, AppsFolder item, or installed app.
    exe_stem:
        Optional resolved executable stem (without ``.exe``).
    description:
        Optional shortcut description/comment.

    Returns
    -------
    int
        Match score (0 means no match; higher is better).
    """
    q_key = normalize_app_alias_key(query)
    cand_key = normalize_app_alias_key(candidate_name)
    if not q_key or not cand_key:
        return 0
    if any(kw in cand_key for kw in _UNINSTALL_KEYWORDS) and not any(kw in q_key for kw in _UNINSTALL_KEYWORDS):
        return 0

    if cand_key == q_key:
        return 100

    clean_stem = normalize_app_alias_key(exe_stem)
    if clean_stem and clean_stem not in _GENERIC_HOST_EXE_STEMS and clean_stem == q_key:
        return 92

    q_tokens = q_key.split()
    c_tokens = cand_key.split()
    q_ver = _normalize_version_tokens(q_tokens)
    c_ver = _normalize_version_tokens(c_tokens)

    if q_ver == c_ver:
        return 96

    acronyms = _build_acronyms(c_tokens)
    q_compact = q_key.replace(" ", "")
    if q_key in acronyms or q_compact in acronyms:
        return 88

    if cand_key.startswith(f"{q_key} ") or cand_key.startswith(q_key):
        return max(78, 89 - min(11, len(cand_key) - len(q_key)))

    if q_ver and all(tok in c_ver for tok in q_ver):
        return max(70, 84 - abs(len(c_ver) - len(q_ver)) * 3)

    # Filler-relaxed fallback: e.g. "Antigravity IDE" -> "Antigravity", "Spotify app" -> "Spotify"
    q_core = [t for t in q_ver if t not in _GENERIC_FILLER_TOKENS]
    if q_core and len(q_core) < len(q_ver):
        core_str = " ".join(q_core)
        if cand_key == core_str or c_ver == q_core:
            return 72
        if all(tok in c_ver for tok in q_core):
            return max(62, 69 - abs(len(c_ver) - len(q_core)) * 2)

    if len(q_key) >= 3 and q_key in cand_key:
        return max(45, 60 - min(15, len(cand_key) - len(q_key)))

    # Weak boost if shortcut description mentions all query tokens
    desc_key = normalize_app_alias_key(description)
    if desc_key and q_ver and len(q_ver) >= 2 and all(tok in desc_key.split() for tok in q_ver):
        return 52

    return 0


def _source_priority(source: AppCatalogSource) -> int:
    """Tie-breaking priority among discovery sources for identical scores."""
    order = {
        "taskbar": 6,
        "start_menu": 5,
        "apps_folder": 4,
        "desktop": 3,
        "uninstall_reg": 2,
        "local_programs": 1,
    }
    return order.get(source, 0)


def _identity_dedup_key(app: DiscoveredApp) -> str:
    """Compute a normalized deduplication key representing the concrete target app."""
    if app.aumid:
        return f"aumid:{app.aumid.lower()}"
    if app.resolved_exe_path:
        args_sig = "|".join(a.lower() for a in app.launch_args)
        return f"exe:{app.resolved_exe_path.lower()}|args:{args_sig}"
    return f"{app.launch_kind}:{app.launch_target.lower()}"


def search_installed_apps(query: str, *, limit: int = 8) -> list[tuple[int, DiscoveredApp]]:
    """Search all Windows app discovery sources and return deduplicated ``(score, DiscoveredApp)`` pairs.

    Parameters
    ----------
    query:
        Application name or search text.
    limit:
        Maximum number of ranked candidates to return.

    Returns
    -------
    list[tuple[int, DiscoveredApp]]
        Sorted list of ``(score, DiscoveredApp)`` descending by score and source reliability.
    """
    q_norm = normalize_app_alias_key(query)
    if not q_norm:
        return []
    with _CATALOG_LOCK:
        _CATALOG_STATS["searches"] += 1

    raw_scored: list[tuple[int, int, DiscoveredApp]] = []

    # 1. Taskbar, Start Menu, and Desktop `.lnk` shortcuts (batch STA resolve only matching candidates)
    matching_shortcuts = [
        (name, lnk_path, source, base_score)
        for name, lnk_path, source in discover_shortcuts()
        if (base_score := score_app_query(q_norm, name)) > 0
    ]
    if len(matching_shortcuts) > 1:
        resolve_lnk_metadata_batch([p for _, p, _, _ in matching_shortcuts])
    for name, lnk_path, source, base_score in matching_shortcuts:
        meta = resolve_lnk_metadata(lnk_path)
        exe_path = meta.target_path if meta.target_path.lower().endswith(".exe") else ""
        exe_stem = Path(exe_path).stem if exe_path else ""
        proc_name = Path(exe_path).name if exe_path else ""
        score = max(base_score, score_app_query(q_norm, name, exe_stem=exe_stem, description=meta.description))
        app = DiscoveredApp(
            display_name=name,
            launch_kind="shortcut",
            launch_target=lnk_path,
            launch_args=list(meta.arguments),
            working_dir=meta.working_dir,
            resolved_exe_path=exe_path,
            process_name=proc_name,
            source=source,
            description=meta.description,
        )
        raw_scored.append((score, _source_priority(source), app))

    # 2. Windows shell:AppsFolder (UWP / MSIX / Store)
    q_aumid = (query or "").strip().lower().removeprefix("shell:appsfolder\\")
    for name, aumid in discover_apps_folder():
        if q_aumid and aumid.strip().lower() == q_aumid:
            score = 100
        else:
            score = score_app_query(q_norm, name)
        if score <= 0:
            continue
        app = DiscoveredApp(
            display_name=name,
            launch_kind="aumid",
            launch_target=aumid,
            aumid=aumid,
            source="apps_folder",
        )
        raw_scored.append((score, _source_priority("apps_folder"), app))

    # 3. Registry Uninstall DisplayName + DisplayIcon / InstallLocation
    for name, exe_path in discover_uninstall_registry_apps():
        stem = Path(exe_path).stem
        score = score_app_query(q_norm, name, exe_stem=stem)
        if score <= 0:
            continue
        app = DiscoveredApp(
            display_name=name,
            launch_kind="executable",
            launch_target=exe_path,
            resolved_exe_path=exe_path,
            process_name=Path(exe_path).name,
            source="uninstall_reg",
        )
        raw_scored.append((score, _source_priority("uninstall_reg"), app))

    # 4. %LOCALAPPDATA%\Programs shallow executables
    for name, exe_path in discover_local_programs_exes():
        score = score_app_query(q_norm, name, exe_stem=name)
        if score <= 0:
            continue
        app = DiscoveredApp(
            display_name=name,
            launch_kind="executable",
            launch_target=exe_path,
            resolved_exe_path=exe_path,
            process_name=Path(exe_path).name,
            source="local_programs",
        )
        raw_scored.append((score, _source_priority("local_programs"), app))

    raw_scored.sort(key=lambda item: (item[0], item[1], -len(item[2].display_name)), reverse=True)

    deduped: list[tuple[int, DiscoveredApp]] = []
    seen_identities: set[str] = set()
    for score, _prio, app in raw_scored:
        id_key = _identity_dedup_key(app)
        if id_key in seen_identities:
            continue
        seen_identities.add(id_key)
        deduped.append((score, app))
        if len(deduped) >= max(1, min(20, int(limit))):
            break
    return deduped


def discover_all_installed_apps(*, force_refresh: bool = False, limit: int = 350) -> list[DiscoveredApp]:
    """Enumerate all installed Windows applications across shortcuts, AppsFolder, Registry, and Local Programs.

    Deduplicates entries by concrete OS target identity (AUMID or resolved exe+args) so the
    SQLite ``installed_apps`` registry holds one clean authoritative entry per installed app.

    Parameters
    ----------
    force_refresh:
        When True, bypasses in-memory TTL caches and performs a fresh filesystem/registry scan.
    limit:
        Maximum number of deduplicated apps to return (1..600).

    Returns
    -------
    list[DiscoveredApp]
        Deduplicated list of installed Windows applications prioritized by source reliability.
    """
    if force_refresh:
        clear_catalog_caches()

    cap = max(1, min(600, int(limit)))
    raw_items: list[tuple[int, DiscoveredApp]] = []

    eligible_shortcuts = [
        (name, lnk_path, source)
        for name, lnk_path, source in discover_shortcuts()
        if not _is_excluded_shortcut_name(name)
    ]
    if len(eligible_shortcuts) > 1:
        resolve_lnk_metadata_batch([p for _, p, _ in eligible_shortcuts])
    for name, lnk_path, source in eligible_shortcuts:
        meta = resolve_lnk_metadata(lnk_path)
        exe_path = meta.target_path if meta.target_path.lower().endswith(".exe") else ""
        proc_name = Path(exe_path).name if exe_path else ""
        app = DiscoveredApp(
            display_name=name,
            launch_kind="shortcut",
            launch_target=lnk_path,
            launch_args=list(meta.arguments),
            working_dir=meta.working_dir,
            resolved_exe_path=exe_path,
            process_name=proc_name,
            source=source,
            description=meta.description,
        )
        raw_items.append((_source_priority(source), app))

    for name, aumid in discover_apps_folder():
        if _is_excluded_shortcut_name(name):
            continue
        app = DiscoveredApp(
            display_name=name,
            launch_kind="aumid",
            launch_target=aumid,
            aumid=aumid,
            source="apps_folder",
        )
        raw_items.append((_source_priority("apps_folder"), app))

    for name, exe_path in discover_uninstall_registry_apps():
        if _is_excluded_shortcut_name(name):
            continue
        app = DiscoveredApp(
            display_name=name,
            launch_kind="executable",
            launch_target=exe_path,
            resolved_exe_path=exe_path,
            process_name=Path(exe_path).name,
            source="uninstall_reg",
        )
        raw_items.append((_source_priority("uninstall_reg"), app))

    for name, exe_path in discover_local_programs_exes():
        if _is_excluded_shortcut_name(name):
            continue
        app = DiscoveredApp(
            display_name=name,
            launch_kind="executable",
            launch_target=exe_path,
            resolved_exe_path=exe_path,
            process_name=Path(exe_path).name,
            source="local_programs",
        )
        raw_items.append((_source_priority("local_programs"), app))

    raw_items.sort(key=lambda item: (-item[0], item[1].display_name.lower()))
    deduped: list[DiscoveredApp] = []
    seen_identities: set[str] = set()
    for _prio, app in raw_items:
        id_key = _identity_dedup_key(app)
        if id_key in seen_identities:
            continue
        seen_identities.add(id_key)
        deduped.append(app)
        if len(deduped) >= cap:
            break
    return deduped


def _is_excluded_shortcut_name(name: str) -> bool:
    """Return True for uninstaller/readme/help/updater entries that should not pollute the app map."""
    low = normalize_app_alias_key(name)
    if not low or len(low) < 2:
        return True
    return any(kw in low for kw in _UNINSTALL_KEYWORDS)


def detect_ambiguous_candidates(scored: list[tuple[int, DiscoveredApp]]) -> bool:
    """Return True if the top two distinct candidates tie closely without an exact winner.

    Strategy
    --------
    - An exact normalized display-name match (score >= 96) wins unambiguously if no second
      distinct app also hits >= 96.
    - When the top score is below 96 and a distinct second app scores within 6 points,
      reporting ambiguity prevents silently launching the wrong variant.
    """
    if len(scored) < 2:
        return False
    top_score, top_app = scored[0]
    sec_score, sec_app = scored[1]
    if _identity_dedup_key(top_app) == _identity_dedup_key(sec_app):
        return False
    if top_score >= 96 and sec_score < 96:
        return False
    return (top_score - sec_score) <= 6


# ---------------------------------------------------------------------------
# Live Window Identity Introspection (Teach-by-Demonstration)
# ---------------------------------------------------------------------------


def _extract_title_hint(title: str) -> str:
    """Extract a clean distinguishing window title segment (e.g. ``'Antigravity 2.0'``)."""
    clean = (title or "").strip()
    if not clean:
        return ""
    parts = [p.strip() for p in re.split(r"\s+[-–—|]\s+", clean) if p.strip()]
    if not parts:
        return clean[:80]
    # Prefer the app-name segment (typically last in IDE/document titles like "file.py - proj - Antigravity")
    return parts[-1][:80]


def _match_shortcut_for_window(
    *,
    exe_path: str,
    safe_args: list[str],
    title: str,
) -> tuple[str, str]:
    """Find a matching Start Menu / Taskbar / Desktop `.lnk` shortcut for a running window."""
    if not exe_path and not safe_args:
        return "", ""
    app_id_arg = next((a.lower() for a in safe_args if a.lower().startswith("--app-id=")), "")
    app_url_arg = next((a.lower() for a in safe_args if a.lower().startswith("--app=")), "")
    exe_low = exe_path.lower()
    title_hint = _extract_title_hint(title)

    shortcuts = discover_shortcuts()
    if len(shortcuts) > 1:
        resolve_lnk_metadata_batch([p for _, p, _ in shortcuts])

    best: tuple[int, str, str] | None = None
    for sc_name, sc_path, source in shortcuts:
        meta = resolve_lnk_metadata(sc_path)
        meta_exe = meta.target_path.lower()
        meta_args_low = [a.lower() for a in meta.arguments]
        score = 0

        if app_id_arg and app_id_arg in meta_args_low:
            score = 120
        elif app_url_arg and app_url_arg in meta_args_low:
            score = 115
        elif exe_low and meta_exe == exe_low:
            # For generic hosts (chrome_proxy/msedge_proxy/electron), require matching args or title
            stem = Path(exe_low).stem
            if stem in _GENERIC_HOST_EXE_STEMS or stem in _BROWSER_PROXY_STEMS:
                if title_hint and score_app_query(title_hint, sc_name) >= 70:
                    score = 95
            else:
                score = 90 + (10 if title_hint and score_app_query(title_hint, sc_name) >= 70 else 0)

        if score > 0:
            rank = score + _source_priority(source)
            if best is None or rank > best[0]:
                best = (rank, sc_name, sc_path)

    return (best[2], best[1]) if best else ("", "")


def introspect_window_identity(
    hwnd: int,
    *,
    pid: int,
    title: str,
    process_name: str,
) -> WindowIdentity:
    """Capture a complete, deterministic launch identity from a live Windows window.

    Handles classic Win32, Electron, portable `.exe`, UWP/MSIX (`ApplicationFrameHost.exe`
    child CoreWindow AUMID), and Chromium/Edge PWA windows.
    """
    win_class = get_window_class_name(hwnd)
    effective_pid = resolve_effective_window_pid(hwnd, pid, process_name)
    exe_path = get_process_exe_path(effective_pid) or get_process_exe_path(pid)
    real_proc = Path(exe_path).name if exe_path else process_name
    aumid = get_process_aumid(effective_pid) or (get_process_aumid(pid) if effective_pid != pid else "")

    cmdline: list[str] = []
    try:
        cmdline = psutil.Process(effective_pid).cmdline()
    except Exception:
        if effective_pid != pid:
            try:
                cmdline = psutil.Process(pid).cmdline()
            except Exception:
                cmdline = []

    safe_args, is_pwa = extract_safe_pwa_args(cmdline)
    matched_lnk_path, matched_lnk_name = _match_shortcut_for_window(
        exe_path=exe_path,
        safe_args=safe_args,
        title=title,
    )

    # Choose the most reliable deterministic launch recipe
    if matched_lnk_path and (is_pwa or not aumid):
        launch_kind: Literal["executable", "shortcut", "aumid", "app_uri"] = "shortcut"
        launch_target = matched_lnk_path
        launch_args: list[str] = []
    elif aumid:
        launch_kind = "aumid"
        launch_target = aumid
        launch_args = []
    elif exe_path:
        launch_kind = "executable"
        launch_target = exe_path
        launch_args = list(safe_args)
    else:
        launch_kind = "executable"
        launch_target = real_proc or process_name or title
        launch_args = []

    title_hint = _extract_title_hint(title)
    return WindowIdentity(
        hwnd=hwnd,
        pid=pid,
        effective_pid=effective_pid,
        title=title,
        process_name=real_proc or process_name,
        exe_path=exe_path,
        aumid=aumid,
        window_class=win_class,
        safe_launch_args=safe_args,
        matched_shortcut_path=matched_lnk_path,
        matched_shortcut_name=matched_lnk_name,
        is_browser_pwa=is_pwa,
        suggested_launch_kind=launch_kind,
        suggested_launch_target=launch_target,
        suggested_launch_args=launch_args,
        suggested_window_title_hint=title_hint,
    )
