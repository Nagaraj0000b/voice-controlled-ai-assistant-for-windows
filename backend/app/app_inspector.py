"""REA-inspired Windows App & UIA Reverse-Engineering Engine (v1.0.0).

Combines:
- `morluto/rea`'s evidence-first reporting discipline (`evidence`, `recovered_graph`, `unknowns`)
- `microsoft/UFO²`'s AppAgent knowledge cards (per-process UIA capabilities, `AutomationId`,
  `AcceleratorKey` keyboard shortcuts, and supported UIA patterns)
- Automatic persistence into `MemoryStore` (`category="app_card"`) so future tasks in the
  same application skip blind screenshot discovery and act directly via shortcuts / UIA!
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from pathlib import Path
import re
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .app_catalog import introspect_window_identity
from .memory_store import MemoryStore, MemoryUpsertRequest
from .rea_bridge import ReaBridge, ReaEvidenceReport
from .schemas import ListWindowsArgs

_SHARED_HOST_PROCESSES: frozenset[str] = frozenset(
    {
        "applicationframehost.exe",
        "electron.exe",
        "msedge_proxy.exe",
        "chrome_proxy.exe",
        "brave_proxy.exe",
        "python.exe",
        "pythonw.exe",
        "java.exe",
        "javaw.exe",
    }
)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL


def get_process_executable_path(pid: int) -> str | None:
    """Resolve full image path for a Windows PID via `QueryFullProcessImageNameW` (non-admin safe)."""
    if pid <= 0:
        return None
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return None
    finally:
        kernel32.CloseHandle(handle)


def get_window_class_name(hwnd: int) -> str:
    """Read the Win32 class name for `hwnd` (e.g. `Chrome_WidgetWin_1`, `ApplicationFrameWindow`)."""
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    n = int(user32.GetClassNameW(hwnd, buf, 256))
    return buf.value if n > 0 else ""


class AppCapabilityReport(BaseModel):
    """Structured REA-style App Card describing a Windows app's UIA & runtime capabilities."""

    model_config = ConfigDict(extra="forbid")

    process_name: str
    window_title: str
    window_class: str = ""
    exe_path: str = ""
    aumid: str = ""
    ui_stack: str = "unknown"
    recommended_strategy: str = "uia_then_cu"
    evidence: list[str] = Field(default_factory=list)
    recovered_graph: dict[str, Any] = Field(default_factory=dict)
    shortcuts: dict[str, str] = Field(default_factory=dict)
    unknowns: list[str] = Field(default_factory=list)
    cached_memory_id: str | None = None
    inspect_ms: float = 0.0


def classify_ui_stack(
    *,
    process_name: str,
    window_class: str,
    static_report: ReaEvidenceReport | None,
    uia_count: int,
) -> tuple[str, str]:
    """Classify the UI runtime stack and recommend the fastest reliable automation strategy."""
    proc = process_name.lower()
    cls = window_class.lower()

    if proc in ("msedge.exe", "chrome.exe", "brave.exe", "firefox.exe"):
        return "chromium_or_gecko_browser", "uia_or_visible_browser"
    if static_report and static_report.target_kind == "electron_chromium":
        return "electron_chromium", "uia_and_shortcuts" if uia_count >= 5 else "shortcuts_and_cu"
    if "chrome_widgetwin" in cls:
        return "electron_or_cef", "uia_and_shortcuts" if uia_count >= 5 else "shortcuts_and_cu"
    if "applicationframewindow" in cls or "winuidispatcher" in cls:
        return "winui_uwp", "uia_direct_invoke"
    if static_report and static_report.target_kind in ("wpf_dotnet", "qt_desktop", "webview2_hybrid"):
        return static_report.target_kind, "uia_direct_invoke" if uia_count >= 4 else "cu_visual"
    if uia_count >= 6:
        return "native_win32_accessible", "uia_direct_invoke"
    return "custom_or_canvas_surface", "cu_visual"


class AppIntrospector:
    """Builds and caches evidence-based Windows App Cards via UIA + REA static analysis."""

    def __init__(
        self,
        controller: Any,
        memory: MemoryStore,
        *,
        rea_bridge: ReaBridge | None = None,
    ) -> None:
        self._controller = controller
        self._memory = memory
        self._rea = rea_bridge or ReaBridge()

    def inspect_app(
        self,
        *,
        title_or_process: str | None = None,
        deep: bool = False,
        save_to_memory: bool = True,
    ) -> AppCapabilityReport:
        """Inspect the active or named Windows app and persist a compact App Card into `MemoryStore`."""
        started = time.perf_counter()
        target_win = None
        wins = self._controller.list_windows(ListWindowsArgs(max_results=40))
        if title_or_process and title_or_process.strip():
            q = title_or_process.strip().lower()
            target_win = next(
                (w for w in wins if q in w.title.lower() or q in w.process_name.lower()),
                None,
            )
        if target_win is None:
            active_hwnd = self._controller._get_active_hwnd()
            target_win = next((w for w in wins if w.hwnd == active_hwnd), None) or (wins[0] if wins else None)

        if target_win is None:
            return AppCapabilityReport(
                process_name="unknown",
                window_title="Desktop",
                unknowns=["No visible target window found on the interactive desktop."],
                inspect_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )

        hwnd = int(target_win.hwnd)
        pid = int(target_win.pid)
        proc_name = str(target_win.process_name or "unknown.exe")
        win_title = str(target_win.title or "")
        win_class = get_window_class_name(hwnd)
        exe_path = get_process_executable_path(pid)
        aumid = ""
        try:
            win_id = introspect_window_identity(hwnd, pid=pid, title=win_title, process_name=proc_name)
            if not exe_path and win_id.exe_path:
                exe_path = win_id.exe_path
            aumid = win_id.aumid
            if win_id.window_class and not win_class:
                win_class = win_id.window_class
        except Exception:
            pass

        evidence: list[str] = [f"Window '{win_title[:80]}' (process={proc_name}, class={win_class or 'unknown'})"]
        unknowns: list[str] = []

        static_report: ReaEvidenceReport | None = None
        if exe_path:
            try:
                static_report = self._rea.inspect_executable_layout(exe_path)
                evidence.extend(static_report.evidence)
                unknowns.extend(static_report.unknowns)
            except ValueError as exc:
                unknowns.append(str(exc))
            except Exception:
                unknowns.append("Static executable layout check skipped.")
        else:
            unknowns.append("Executable image path inaccessible (possible elevated/UWP sandbox).")

        monitor = self._controller.screen.get_monitor(1)
        try:
            monitor = self._controller._monitor_for_point(
                target_win.left + max(1, target_win.width // 2),
                target_win.top + max(1, target_win.height // 2),
            )
        except Exception:
            pass

        uia_elements: list[dict[str, Any]] = []
        try:
            uia_elements = self._controller.uia.inspect_hwnds(
                hwnds=[("active_window", hwnd)],
                monitor=monitor,
                max_elements=80 if deep else 45,
                deadline_ms=900.0 if deep else 450.0,
                include_metadata=True,
            )
        except Exception:
            unknowns.append("UIA tree traversal failed or timed out for this window.")

        shortcuts: dict[str, str] = {}
        value_inputs: list[str] = []
        invoke_controls: list[str] = []
        type_counts: dict[str, int] = {}

        for el in uia_elements:
            t = str(el.get("type", "control"))
            type_counts[t] = type_counts.get(t, 0) + 1
            nm = str(el.get("name", "")).strip()
            accel = str(el.get("accelerator_key", "")).strip()
            pats = el.get("patterns") or []
            if nm and accel and len(shortcuts) < 20:
                shortcuts[nm[:48]] = accel
            if nm and ("value" in pats or t in ("input", "combobox")) and len(value_inputs) < 12:
                value_inputs.append(nm[:48])
            if nm and ("invoke" in pats or "toggle" in pats or t == "button") and len(invoke_controls) < 18:
                invoke_controls.append(nm[:48])

        evidence.append(f"UIA exposed {len(uia_elements)} interactive controls across {len(type_counts)} control types.")
        if shortcuts:
            evidence.append(f"Discovered {len(shortcuts)} keyboard accelerator(s).")
        if len(uia_elements) == 0:
            unknowns.append("Zero UIA interactive controls exposed; canvas/GPU-rendered UI requires visual Computer Use.")

        ui_stack, strategy = classify_ui_stack(
            process_name=proc_name,
            window_class=win_class,
            static_report=static_report,
            uia_count=len(uia_elements),
        )

        recovered_graph: dict[str, Any] = {
            "control_type_counts": type_counts,
            "value_inputs": value_inputs,
            "invoke_controls": invoke_controls,
            "sample_controls": [
                {
                    "name": el.get("name"),
                    "type": el.get("type"),
                    **({"id": el["automation_id"]} if el.get("automation_id") else {}),
                    **({"patterns": el["patterns"]} if el.get("patterns") else {}),
                }
                for el in uia_elements[:20]
            ],
        }
        if static_report and static_report.recovered_graph:
            recovered_graph["static"] = static_report.recovered_graph

        cached_id: str | None = None
        if save_to_memory and proc_name and proc_name != "unknown":
            shortcut_txt = ", ".join(f"{k}={v}" for k, v in list(shortcuts.items())[:8]) or "none"
            inputs_txt = ", ".join(value_inputs[:8]) or "none"
            controls_txt = ", ".join(invoke_controls[:10]) or "none"
            summary = (
                f"Stack={ui_stack}; Strategy={strategy}; "
                f"Inputs=[{inputs_txt}]; Buttons=[{controls_txt}]; Shortcuts=[{shortcut_txt}]."
            )
            card_key = f"app_card:{proc_name.lower()}"
            if proc_name.lower() in _SHARED_HOST_PROCESSES:
                disambig = aumid or (Path(exe_path).parent.name if exe_path else "") or win_title[:40]
                slug = re.sub(r"[^a-z0-9]+", "_", disambig.lower()).strip("_")[:48]
                if slug:
                    card_key = f"app_card:{proc_name.lower()}:{slug}"
            saved, _err = self._memory.upsert(
                MemoryUpsertRequest(
                    category="app_card",
                    canonical_key=card_key,
                    app_process=proc_name.lower(),
                    title=f"App Card: {win_title[:60] if proc_name.lower() in _SHARED_HOST_PROCESSES and win_title else proc_name}",
                    content=summary[:1800],
                    metadata={
                        "ui_stack": ui_stack,
                        "strategy": strategy,
                        "uia_count": len(uia_elements),
                        "window_class": win_class,
                        **({"exe_path": exe_path} if exe_path else {}),
                        **({"aumid": aumid} if aumid else {}),
                    },
                    confidence=0.95,
                )
            )
            if saved is not None:
                cached_id = saved.id

        return AppCapabilityReport(
            process_name=proc_name,
            window_title=win_title,
            window_class=win_class,
            exe_path=exe_path or "",
            aumid=aumid,
            ui_stack=ui_stack,
            recommended_strategy=strategy,
            evidence=evidence,
            recovered_graph=recovered_graph,
            shortcuts=shortcuts,
            unknowns=unknowns,
            cached_memory_id=cached_id,
            inspect_ms=round((time.perf_counter() - started) * 1000.0, 2),
        )
