"""REA (`morluto/rea` — Reverse Engineer Anything) local diagnostics & evidence-first inspection bridge (v1.0.0).

Design & Safety:
- Adopts REA's evidence-based reporting contract (`evidence`, `recovered_graph`, `unknowns`)
  for local-first software analysis with zero cloud uploads and zero hallucination.
- Probes whether external GitHub RE tooling (`rea` / `rea-agents` via `npx`, or `zword`) is
  installed on PATH without silently downloading or running untrusted binaries.
- Provides safe read-only static inspection for Electron `app.asar` manifests (header JSON
  only — never executing target code) and Windows PE headers (`MZ` / `PE` architecture &
  subsystem metadata) while strictly blocking `%APPDATA%`, `%LOCALAPPDATA%`, credential stores,
  browser profiles, `.env`, and private keys.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import shutil
import struct
import threading
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

_MAX_PE_OFFSET = 1024 * 1024  # 1 MiB sanity bound for e_lfanew
_MAX_ASAR_HEADER_BYTES = 2 * 1024 * 1024
_TOOL_PROBE_TTL_S = 60.0

_PE_ARCH_MAP: dict[int, str] = {
    0x8664: "x64",
    0x014C: "x86",
    0xAA64: "ARM64",
}

_PE_SUBSYSTEM_MAP: dict[int, str] = {
    1: "native",
    2: "windows_gui",
    3: "windows_cui",
    9: "windows_ce_gui",
    10: "efi_application",
}

_SENSITIVE_FILE_TOKENS: tuple[str, ...] = (
    ".env",
    "credentials",
    "cred.dpapi",
    "cookies",
    "login data",
    "local state",
    "user data",
    "id_rsa",
    "id_ed25519",
    ".pem",
    ".pfx",
    ".key",
    "wallet",
    "tokens",
    "secrets",
)

_probe_lock = threading.Lock()
_cached_probe: tuple[float, "ReaToolStatus"] | None = None


class ReaToolStatus(BaseModel):
    """Availability status of local GitHub reverse-engineering CLI tools."""

    model_config = ConfigDict(extra="forbid")

    rea_cli_available: bool = False
    npx_available: bool = False
    zword_available: bool = False
    builtin_inspector_ready: bool = True
    recommended_install: str = "npx rea-agents@latest setup"


class ReaEvidenceReport(BaseModel):
    """REA-style three-part evidence report (`evidence`, `recovered_graph`, `unknowns`)."""

    model_config = ConfigDict(extra="forbid")

    target: str
    target_kind: str
    evidence: list[str] = Field(default_factory=list)
    recovered_graph: dict[str, Any] = Field(default_factory=dict)
    unknowns: list[str] = Field(default_factory=list)


def _is_under_dir(path_low: str, dir_low: str) -> bool:
    base = dir_low.rstrip("\\")
    return bool(base) and (path_low == base or path_low.startswith(base + "\\"))


def is_blocked_inspection_path(target_path: Path | str) -> bool:
    """Block sensitive user-data, UNC/device paths, browser profiles, and credentials.

    Allows Windows per-user application install folders (`%LOCALAPPDATA%\\Programs\\*`) so
    apps like VS Code can be safely analyzed, while still blocking all of `%APPDATA%`,
    all other `%LOCALAPPDATA%` directories, UNC network shares (`\\\\server\\share`),
    Windows device paths (`\\\\.\\`), and any credential/cookie/key path tokens.
    """
    raw = str(target_path)
    if "\x00" in raw:
        return True
    low = raw.lower().replace("/", "\\")

    # Block Windows device paths and UNC network shares (prevents SMB/NTLM leaks)
    if low.startswith("\\\\.\\") or low.startswith("\\\\?\\unc\\"):
        return True
    if low.startswith("\\\\?\\"):
        low = low[4:]
    elif low.startswith("\\\\"):
        return True

    if any(tok in low for tok in _SENSITIVE_FILE_TOKENS):
        return True
    appdata = os.environ.get("APPDATA", "").strip().lower().replace("/", "\\")
    if appdata and _is_under_dir(low, appdata):
        return True
    local_appdata = os.environ.get("LOCALAPPDATA", "").strip().lower().replace("/", "\\")
    if local_appdata and _is_under_dir(low, local_appdata):
        programs_prefix = f"{local_appdata.rstrip(chr(92))}\\programs"
        if _is_under_dir(low, programs_prefix):
            return False
        return True
    if "\\appdata\\" in low and "\\appdata\\local\\programs\\" not in low:
        return True
    return False


def probe_re_tools(*, force_refresh: bool = False) -> ReaToolStatus:
    """Detect whether `morluto/rea` (`rea`/`npx`) or `sai2fast/zword` are available locally."""
    global _cached_probe
    now = time.monotonic()
    with _probe_lock:
        if not force_refresh and _cached_probe is not None and (now - _cached_probe[0]) < _TOOL_PROBE_TTL_S:
            return _cached_probe[1].model_copy()

    status = ReaToolStatus(
        rea_cli_available=bool(shutil.which("rea") or shutil.which("rea-agents")),
        npx_available=bool(shutil.which("npx")),
        zword_available=bool(shutil.which("zword")),
        builtin_inspector_ready=True,
    )
    with _probe_lock:
        _cached_probe = (now, status)
    return status.model_copy()


def inspect_pe_header_readonly(exe_path: Path) -> dict[str, Any]:
    """Read PE32/PE32+ machine architecture and subsystem metadata with bounded O(1) I/O."""
    file_size = exe_path.stat().st_size
    if file_size < 0x40:
        return {"is_pe": False}

    with exe_path.open("rb") as fh:
        dos_header = fh.read(0x40)
        if len(dos_header) < 0x40 or dos_header[:2] != b"MZ":
            return {"is_pe": False}
        pe_offset = struct.unpack_from("<I", dos_header, 0x3C)[0]
        if pe_offset < 0x40 or pe_offset > _MAX_PE_OFFSET or pe_offset + 24 > file_size:
            return {"is_pe": False}
        fh.seek(pe_offset)
        pe_buf = fh.read(120)

    if len(pe_buf) < 24 or pe_buf[:4] != b"PE\x00\x00":
        return {"is_pe": False}
    machine = struct.unpack_from("<H", pe_buf, 4)[0]
    opt_header_size = struct.unpack_from("<H", pe_buf, 20)[0]

    result: dict[str, Any] = {
        "is_pe": True,
        "architecture": _PE_ARCH_MAP.get(machine, f"0x{machine:04x}"),
        "file_size_kb": round(file_size / 1024.0, 1),
    }

    if opt_header_size >= 2 and len(pe_buf) >= 26:
        magic = struct.unpack_from("<H", pe_buf, 24)[0]
        if magic == 0x20B:
            result["pe_format"] = "PE32+"
        elif magic == 0x10B:
            result["pe_format"] = "PE32"
        # OptionalHeader.Subsystem is at offset +68 from start of OptionalHeader (24 + 68 = 92)
        if opt_header_size >= 70 and len(pe_buf) >= 94:
            subsys = struct.unpack_from("<H", pe_buf, 92)[0]
            if subsys in _PE_SUBSYSTEM_MAP:
                result["subsystem"] = _PE_SUBSYSTEM_MAP[subsys]
    return result


def inspect_electron_asar_header(asar_path: Path, *, max_entries: int = 40) -> dict[str, Any]:
    """Parse an Electron `app.asar` JSON file-tree header safely without extracting or executing code."""
    limit = max(1, int(max_entries))
    with asar_path.open("rb") as fh:
        prefix = fh.read(16)
        if len(prefix) < 16:
            return {"valid_asar": False}
        # Chromium pickle framing: [payload_size, header_size, header_payload_size, string_len]
        _p1, _hsize, hpay, str_len = struct.unpack("<IIII", prefix)
        if str_len <= 2 or str_len > _MAX_ASAR_HEADER_BYTES or (hpay and str_len > hpay):
            return {"valid_asar": False}
        raw_json = fh.read(str_len)
        if len(raw_json) < str_len:
            return {"valid_asar": False}

    try:
        parsed = json.loads(raw_json.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {"valid_asar": False}

    files_obj = parsed.get("files") if isinstance(parsed, dict) else None
    if not isinstance(files_obj, dict):
        return {"valid_asar": False}
    top_entries = sorted(str(k) for k in files_obj.keys())[:limit]
    return {
        "valid_asar": True,
        "top_level_entries": top_entries,
        "entry_count": len(files_obj),
    }


class ReaBridge:
    """Evidence-first local static app analyzer inspired by `morluto/rea`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inspections = 0
        self._blocked_count = 0
        self._missing_count = 0
        self._pe_parsed = 0
        self._asar_parsed = 0
        self._kind_counts: dict[str, int] = {}

    def status(self, *, force_refresh: bool = False) -> ReaToolStatus:
        return probe_re_tools(force_refresh=force_refresh)

    def debug_snapshot(self) -> dict[str, Any]:
        """Return privacy-safe inspection counters (no paths or filenames)."""
        with self._lock:
            return {
                "inspections": self._inspections,
                "blocked_count": self._blocked_count,
                "missing_count": self._missing_count,
                "pe_parsed": self._pe_parsed,
                "asar_parsed": self._asar_parsed,
                "kind_counts": dict(self._kind_counts),
            }

    def format_debug_report(self) -> str:
        """Return a compact single-line testing-mode summary."""
        s = self.debug_snapshot()
        return (
            f"ReaBridge inspections={s['inspections']} blocked={s['blocked_count']} "
            f"missing={s['missing_count']} pe={s['pe_parsed']} asar={s['asar_parsed']}"
        )

    def inspect_executable_layout(self, exe_path_str: str | Path) -> ReaEvidenceReport:
        """Inspect a Windows application's install directory safely to classify its UI/runtime stack."""
        raw_str = str(exe_path_str).strip() if exe_path_str is not None else ""
        if not raw_str:
            return ReaEvidenceReport(
                target="",
                target_kind="unknown",
                unknowns=["Executable path not available (possible protected/elevated process)."],
            )

        raw_path = Path(raw_str)
        if is_blocked_inspection_path(raw_str):
            with self._lock:
                self._blocked_count += 1
            raise ValueError(f"Blocked inspection of sensitive path: '{raw_path.name}'.")

        exe_path = raw_path.resolve()
        if is_blocked_inspection_path(exe_path):
            with self._lock:
                self._blocked_count += 1
            raise ValueError(f"Blocked inspection of sensitive path: '{exe_path.name}'.")

        if not exe_path.is_file():
            with self._lock:
                self._missing_count += 1
            return ReaEvidenceReport(
                target=exe_path.name,
                target_kind="missing",
                unknowns=["Executable file does not exist on disk."],
            )

        evidence: list[str] = []
        graph: dict[str, Any] = {"executable": exe_path.name}
        unknowns: list[str] = []
        pe_ok = False
        asar_ok = False

        try:
            pe = inspect_pe_header_readonly(exe_path)
            if pe.get("is_pe"):
                pe_ok = True
                graph["pe"] = pe
                evidence.append(f"PE binary ({pe.get('architecture')}, {pe.get('file_size_kb')} KB)")
        except Exception as exc:
            logger.debug("rea_bridge: PE header read failed for %s: %s", exe_path.name, exc)
            unknowns.append("Could not read PE header bytes.")

        app_dir = exe_path.parent
        asar_candidates = [
            app_dir / "resources" / "app.asar",
            app_dir / "app.asar",
        ]
        found_asar = next((p for p in asar_candidates if p.is_file()), None)
        is_electron = found_asar is not None or (app_dir / "resources" / "electron.asar").is_file()
        has_webview2 = any((app_dir / dll).is_file() for dll in ("WebView2Loader.dll", "Microsoft.Web.WebView2.Core.dll"))
        has_qt = any(app_dir.glob("Qt*Core*.dll"))
        has_wpf = any((app_dir / dll).is_file() for dll in ("PresentationCore.dll", "WindowsBase.dll"))

        if is_electron:
            target_kind = "electron_chromium"
            evidence.append("Detected Electron/Chromium application bundle.")
            if found_asar is not None:
                try:
                    asar_info = inspect_electron_asar_header(found_asar)
                    if asar_info.get("valid_asar"):
                        asar_ok = True
                        graph["asar"] = asar_info
                        evidence.append(
                            f"Parsed app.asar header ({asar_info.get('entry_count', 0)} top-level entries, read-only)."
                        )
                    else:
                        unknowns.append("app.asar present but header format was invalid.")
                except Exception as exc:
                    logger.debug("rea_bridge: app.asar parse failed: %s", exc)
                    unknowns.append("app.asar present but header could not be parsed.")
        elif has_webview2:
            target_kind = "webview2_hybrid"
            evidence.append("Detected Microsoft Edge WebView2 runtime DLL.")
        elif has_qt:
            target_kind = "qt_desktop"
            evidence.append("Detected Qt Core runtime DLL.")
        elif has_wpf:
            target_kind = "wpf_dotnet"
            evidence.append("Detected .NET WPF assemblies.")
        else:
            target_kind = "native_win32_or_uwp"
            evidence.append("Standard Windows native/UWP executable layout.")
            unknowns.append("Internal UI framework not deterministically identified from sibling DLLs alone.")

        with self._lock:
            self._inspections += 1
            if pe_ok:
                self._pe_parsed += 1
            if asar_ok:
                self._asar_parsed += 1
            self._kind_counts[target_kind] = self._kind_counts.get(target_kind, 0) + 1

        return ReaEvidenceReport(
            target=exe_path.name,
            target_kind=target_kind,
            evidence=evidence,
            recovered_graph=graph,
            unknowns=unknowns,
        )
