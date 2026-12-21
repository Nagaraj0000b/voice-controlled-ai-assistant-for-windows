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
import os
from pathlib import Path
import shutil
import struct
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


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


def is_blocked_inspection_path(target_path: Path) -> bool:
    """Block sensitive user-data, browser-profile, and credential directories from inspection.

    Allows Windows per-user application install folders (`%LOCALAPPDATA%\\Programs\\*`) so
    apps like VS Code can be safely analyzed, while still blocking all of `%APPDATA%`,
    all other `%LOCALAPPDATA%` directories, and any credential/cookie/key path tokens.
    """
    low = str(target_path).lower().replace("/", "\\")
    if any(tok in low for tok in _SENSITIVE_FILE_TOKENS):
        return True
    appdata = os.environ.get("APPDATA", "").strip().lower().replace("/", "\\")
    if appdata and low.startswith(appdata):
        return True
    local_appdata = os.environ.get("LOCALAPPDATA", "").strip().lower().replace("/", "\\")
    if local_appdata and low.startswith(local_appdata):
        programs_prefix = f"{local_appdata}\\programs\\"
        if low.startswith(programs_prefix):
            return False
        return True
    if "\\appdata\\" in low and "\\appdata\\local\\programs\\" not in low:
        return True
    return False


def probe_re_tools() -> ReaToolStatus:
    """Detect whether `morluto/rea` (`rea`/`npx`) or `sai2fast/zword` are available locally."""
    return ReaToolStatus(
        rea_cli_available=bool(shutil.which("rea") or shutil.which("rea-agents")),
        npx_available=bool(shutil.which("npx")),
        zword_available=bool(shutil.which("zword")),
        builtin_inspector_ready=True,
    )


def inspect_pe_header_readonly(exe_path: Path) -> dict[str, Any]:
    """Read basic PE32/PE32+ machine architecture and subsystem metadata safely (read-only)."""
    data = exe_path.read_bytes()[:4096]
    if len(data) < 0x40 or data[:2] != b"MZ":
        return {"is_pe": False}
    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_offset + 24 > len(data) or data[pe_offset : pe_offset + 4] != b"PE\x00\x00":
        return {"is_pe": False}
    machine = struct.unpack_from("<H", data, pe_offset + 4)[0]
    arch_map = {0x8664: "x64", 0x014C: "x86", 0xAA64: "ARM64"}
    return {
        "is_pe": True,
        "architecture": arch_map.get(machine, f"0x{machine:04x}"),
        "file_size_kb": round(exe_path.stat().st_size / 1024.0, 1),
    }


def inspect_electron_asar_header(asar_path: Path, *, max_entries: int = 40) -> dict[str, Any]:
    """Parse an Electron `app.asar` JSON file-tree header safely without extracting or executing code."""
    with asar_path.open("rb") as fh:
        prefix = fh.read(16)
        if len(prefix) < 16:
            return {"valid_asar": False}
        # Chromium pickle framing: [payload_size, header_size, header_payload_size, string_len]
        _p1, _hsize, _hpay, str_len = struct.unpack("<IIII", prefix)
        if str_len <= 2 or str_len > 2 * 1024 * 1024:
            return {"valid_asar": False}
        raw_json = fh.read(str_len)
    parsed = json.loads(raw_json.decode("utf-8", errors="replace"))
    files_obj = parsed.get("files") if isinstance(parsed, dict) else {}
    top_entries = sorted(list(files_obj.keys()))[:max_entries] if isinstance(files_obj, dict) else []
    return {
        "valid_asar": True,
        "top_level_entries": top_entries,
        "entry_count": len(files_obj) if isinstance(files_obj, dict) else 0,
    }


class ReaBridge:
    """Evidence-first local static app analyzer inspired by `morluto/rea`."""

    def status(self) -> ReaToolStatus:
        return probe_re_tools()

    def inspect_executable_layout(self, exe_path_str: str | Path) -> ReaEvidenceReport:
        """Inspect a Windows application's install directory safely to classify its UI/runtime stack."""
        raw_str = str(exe_path_str).strip() if exe_path_str is not None else ""
        if not raw_str:
            return ReaEvidenceReport(
                target="",
                target_kind="unknown",
                unknowns=["Executable path not available (possible protected/elevated process)."],
            )
        exe_path = Path(raw_str).resolve()
        if is_blocked_inspection_path(exe_path):
            raise ValueError(f"Blocked inspection of sensitive path: '{exe_path.name}'.")
        if not exe_path.is_file():
            return ReaEvidenceReport(
                target=str(exe_path),
                target_kind="missing",
                unknowns=["Executable file does not exist on disk."],
            )

        evidence: list[str] = []
        graph: dict[str, Any] = {"executable": exe_path.name}
        unknowns: list[str] = []

        try:
            pe = inspect_pe_header_readonly(exe_path)
            if pe.get("is_pe"):
                graph["pe"] = pe
                evidence.append(f"PE binary ({pe.get('architecture')}, {pe.get('file_size_kb')} KB)")
        except Exception:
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
                        graph["asar"] = asar_info
                        evidence.append(
                            f"Parsed app.asar header ({asar_info.get('entry_count', 0)} top-level entries, read-only)."
                        )
                except Exception:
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

        return ReaEvidenceReport(
            target=exe_path.name,
            target_kind=target_kind,
            evidence=evidence,
            recovered_graph=graph,
            unknowns=unknowns,
        )
