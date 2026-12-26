"""Native Windows UI Automation inspector: active window, taskbar, desktop & hover cursor.

Supports:
- `scope="active_window"`: interactive controls in the active (or named) app window.
- `scope="taskbar"`: Start button, Search, pinned/running taskbar apps, system tray, clock (`Shell_TrayWnd` + secondary taskbars).
- `scope="desktop"`: Desktop icons (`Progman` / `WorkerW`).
- `scope="all"`: Active window + Taskbar combined.
- `element_from_point(px, py)`: <3 ms discovery of the EXACT element under the user's cursor!
"""

from __future__ import annotations

import ctypes
import logging
import os
import threading
import time
from typing import Any

from .desktop_session import attach_thread_to_input_desktop
from .schemas import MonitorInfo

logger = logging.getLogger(__name__)

user32: Any = None
WNDENUMPROC: Any = None
if os.name == "nt":
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowExW.restype = wintypes.HWND
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
    user32.EnumChildWindows.restype = wintypes.BOOL
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int

INTERACTIVE_CONTROL_TYPES: dict[int, str] = {
    50000: "button",
    50002: "checkbox",
    50003: "combobox",
    50004: "input",
    50005: "link",
    50007: "listitem",
    50011: "menuitem",
    50013: "radiobutton",
    50019: "tab",
    50024: "treeitem",
    50025: "custom",
    50031: "splitbutton",
}

UIA_INVOKE_PATTERN_ID = 10000
UIA_VALUE_PATTERN_ID = 10002
UIA_SCROLL_PATTERN_ID = 10004
UIA_TOGGLE_PATTERN_ID = 10015
UIA_SELECTION_ITEM_PATTERN_ID = 10010
TREE_SCOPE_DESCENDANTS = 4
UIA_BOUNDING_RECTANGLE_PROPERTY_ID = 30001
UIA_CONTROL_TYPE_PROPERTY_ID = 30003
UIA_NAME_PROPERTY_ID = 30005
UIA_ACCELERATOR_KEY_PROPERTY_ID = 30006
UIA_ACCESS_KEY_PROPERTY_ID = 30007
UIA_IS_ENABLED_PROPERTY_ID = 30010
UIA_AUTOMATION_ID_PROPERTY_ID = 30011
UIA_IS_PASSWORD_PROPERTY_ID = 30019
UIA_IS_OFFSCREEN_PROPERTY_ID = 30022
UIA_IS_INVOKE_PATTERN_AVAILABLE_PROPERTY_ID = 30031
UIA_IS_SCROLL_PATTERN_AVAILABLE_PROPERTY_ID = 30034
UIA_IS_SELECTION_ITEM_PATTERN_AVAILABLE_PROPERTY_ID = 30036
UIA_IS_TOGGLE_PATTERN_AVAILABLE_PROPERTY_ID = 30041
UIA_IS_VALUE_PATTERN_AVAILABLE_PROPERTY_ID = 30043


class UIAutomationEngine:
    """Thread-safe Windows UI Automation engine backed by `CUIAutomation`."""

    def __init__(self) -> None:
        self._local = threading.local()
        self._mod_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._uia_mod: Any = None
        self._stats: dict[str, int] = {
            "inspect_calls": 0,
            "cache_request_hits": 0,
            "cache_request_fallbacks": 0,
            "activate_calls": 0,
            "set_value_calls": 0,
            "password_scans": 0,
            "private_window_checks": 0,
            "com_errors": 0,
        }

    def debug_snapshot(self) -> dict[str, Any]:
        """Return privacy-safe UIA COM usage counters for testing-mode diagnostics."""
        with self._stats_lock:
            return {"stats": dict(self._stats)}

    def format_debug_report(self) -> str:
        """Return a compact single-line testing-mode summary."""
        s = self.debug_snapshot()["stats"]
        return (
            f"UIAutomationEngine inspect={s['inspect_calls']} "
            f"cache_req={s['cache_request_hits']}h/{s['cache_request_fallbacks']}fb "
            f"activate={s['activate_calls']} set_val={s['set_value_calls']} "
            f"pw_scans={s['password_scans']} priv_checks={s['private_window_checks']} "
            f"com_err={s['com_errors']}"
        )

    def _bump(self, key: str, delta: int = 1) -> None:
        with self._stats_lock:
            self._stats[key] = self._stats.get(key, 0) + delta

    def _get_uia(self) -> tuple[Any, Any]:
        import comtypes
        import comtypes.client

        attach_thread_to_input_desktop()
        if self._uia_mod is None:
            with self._mod_lock:
                if self._uia_mod is None:
                    comtypes.CoInitialize()
                    self._uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")

        uia = getattr(self._local, "uia", None)
        if uia is None:
            comtypes.CoInitialize()
            uia = comtypes.client.CreateObject(
                self._uia_mod.CUIAutomation._reg_clsid_,
                interface=self._uia_mod.IUIAutomation,
            )
            self._local.uia = uia
        return self._uia_mod, uia

    def _get_cached_com_obj(self, uia: Any, slot: str, factory: Any) -> Any:
        """Cache per-thread COM helper objects keyed by `id(uia)` to eliminate repeat allocations."""
        cache = getattr(self._local, "com_cache", None)
        if cache is None or cache.get("_uia_id") != id(uia):
            cache = {"_uia_id": id(uia)}
            self._local.com_cache = cache
        obj = cache.get(slot)
        if obj is None:
            obj = factory()
            cache[slot] = obj
        return obj

    def _build_interactive_condition(self, uia: Any) -> Any:
        def _create() -> Any:
            type_conds = [
                uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY_ID, ct_id)
                for ct_id in INTERACTIVE_CONTROL_TYPES
                if ct_id != 50025
            ]
            combined = type_conds[0]
            for cond in type_conds[1:]:
                combined = uia.CreateOrCondition(combined, cond)
            onscreen = uia.CreatePropertyCondition(UIA_IS_OFFSCREEN_PROPERTY_ID, False)
            enabled = uia.CreatePropertyCondition(UIA_IS_ENABLED_PROPERTY_ID, True)
            return uia.CreateAndCondition(uia.CreateAndCondition(combined, onscreen), enabled)

        return self._get_cached_com_obj(uia, "interactive_cond", _create)

    def _normalize_rect(
        self, rect: Any, monitor: MonitorInfo, allow_edge_margin: int = 12
    ) -> tuple[int, int, int, int] | None:
        left, top, right, bottom = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        w = right - left
        h = bottom - top
        if w <= 2 or h <= 2:
            return None
        cx_px = left + w / 2.0
        cy_px = top + h / 2.0
        if not (
            monitor.left - allow_edge_margin <= cx_px <= monitor.left + monitor.width + allow_edge_margin
            and monitor.top - allow_edge_margin <= cy_px <= monitor.top + monitor.height + allow_edge_margin
        ):
            return None
        cx = max(0, min(1000, int(round(((cx_px - monitor.left) / max(1, monitor.width)) * 1000))))
        cy = max(0, min(1000, int(round(((cy_px - monitor.top) / max(1, monitor.height)) * 1000))))
        nw = max(1, int(round((w / max(1, monitor.width)) * 1000)))
        nh = max(1, int(round((h / max(1, monitor.height)) * 1000)))
        return cx, cy, nw, nh

    def get_taskbar_hwnds(self) -> list[int]:
        """Return Win32 + Windows 11 XAML Island bridge handles for all taskbars."""
        if user32 is None or WNDENUMPROC is None:
            return []
        attach_thread_to_input_desktop()
        roots: list[int] = []
        primary = user32.FindWindowW("Shell_TrayWnd", None)
        if primary:
            roots.append(int(primary))
        sec = user32.FindWindowExW(None, None, "Shell_SecondaryTrayWnd", None)
        while sec:
            roots.append(int(sec))
            sec = user32.FindWindowExW(None, sec, "Shell_SecondaryTrayWnd", None)

        results: list[int] = []
        seen: set[int] = set()
        for root in roots:
            bridges: list[int] = []

            @WNDENUMPROC
            def _child_cb(ch: int, _lp: int) -> bool:
                cls_buf = ctypes.create_unicode_buffer(128)
                user32.GetClassNameW(ch, cls_buf, 128)
                if cls_buf.value == "Windows.UI.Composition.DesktopWindowContentBridge":
                    bridges.append(int(ch))
                return True

            user32.EnumChildWindows(root, _child_cb, 0)
            for h in [*bridges, root]:
                if h not in seen:
                    seen.add(h)
                    results.append(h)
        return results

    def get_desktop_hwnd(self) -> int | None:
        """Return the Windows desktop icon container HWND (`Progman` / `WorkerW`)."""
        if user32 is None:
            return None
        attach_thread_to_input_desktop()
        progman = user32.FindWindowW("Progman", None)
        if progman:
            defview = user32.FindWindowExW(progman, None, "SHELLDLL_DefView", None)
            if defview:
                return int(defview)
        worker = user32.FindWindowExW(None, None, "WorkerW", None)
        while worker:
            defview = user32.FindWindowExW(worker, None, "SHELLDLL_DefView", None)
            if defview:
                return int(defview)
            worker = user32.FindWindowExW(None, worker, "WorkerW", None)
        return int(progman) if progman else None

    def element_from_point(self, px: int, py: int, monitor: MonitorInfo) -> dict[str, Any] | None:
        """Inspect the exact UI control currently beneath pixel coordinates `(px, py)`."""
        _mod, uia = self._get_uia()
        try:
            pt = wintypes.POINT(px, py)
            el = uia.ElementFromPoint(pt)
            if not el:
                return None
            name = (el.CurrentName or "").strip()
            ct_id = int(el.CurrentControlType)
            ct_name = INTERACTIVE_CONTROL_TYPES.get(ct_id, f"type_{ct_id}")
            rect = el.CurrentBoundingRectangle
            norm = self._normalize_rect(rect, monitor)
            return {
                "name": name or "(unnamed)",
                "type": ct_name,
                "x": norm[0] if norm else None,
                "y": norm[1] if norm else None,
                "w": norm[2] if norm else None,
                "h": norm[3] if norm else None,
                "pixel_bounds": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
            }
        except Exception:
            return None

    def read_focused_text(self, process_id: int) -> str | None:
        """Read only the focused editor in the explicitly targeted process."""
        try:
            mod, uia = self._get_uia()
            element = uia.GetFocusedElement()
            if not element or int(element.CurrentProcessId) != process_id or element.CurrentIsPassword:
                return None
            for pattern_id, iface_name in ((10014, "IUIAutomationTextPattern"), (UIA_VALUE_PATTERN_ID, "IUIAutomationValuePattern")):
                try:
                    raw = element.GetCurrentPattern(pattern_id)
                    if not raw:
                        continue
                    pattern = raw.QueryInterface(getattr(mod, iface_name))
                    return str(pattern.DocumentRange.GetText(12000) if pattern_id == 10014 else pattern.CurrentValue or "")
                except Exception:
                    continue
        except Exception:
            pass
        return None

    def read_named_control(self, hwnd: int, automation_id: str) -> str | None:
        """Read the exact accessibility identifier in one specified window."""
        aid = (automation_id or "").strip()
        if not hwnd or not aid:
            return None
        try:
            _mod, uia = self._get_uia()
            root = uia.ElementFromHandle(hwnd)
            if not root:
                return None
            match = root.FindFirst(TREE_SCOPE_DESCENDANTS, uia.CreatePropertyCondition(UIA_AUTOMATION_ID_PROPERTY_ID, aid))
            return str(match.CurrentName or "") if match else None
        except Exception:
            self._bump("com_errors")
            return None

    def focus_window_editor(self, hwnd: int, process_id: int) -> bool:
        """Ensure the inner Document or Edit control of `hwnd` has keyboard focus.

        Windows 11 Notepad (`RichEditD2DPT`) initializes its XAML chrome asynchronously,
        so typing immediately after the top-level window appears can miss the editor.

        Args:
            hwnd: Target top-level window handle.
            process_id: Expected owning PID of the editor control.

        Returns:
            ``True`` when an eligible non-password Document/Edit control in
            ``process_id`` is focused, otherwise ``False``.
        """
        try:
            _mod, uia = self._get_uia()
            el = uia.GetFocusedElement()
            if (
                el
                and int(el.CurrentProcessId) == process_id
                and not el.CurrentIsPassword
                and int(el.CurrentControlType) in (50030, 50004)
            ):
                return True
            root = uia.ElementFromHandle(hwnd)
            if not root:
                return False
            cond = uia.CreateOrCondition(
                uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY_ID, 50030),
                uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY_ID, 50004),
            )
            ed = root.FindFirst(TREE_SCOPE_DESCENDANTS, cond)
            if ed and int(ed.CurrentProcessId) == process_id and not ed.CurrentIsPassword:
                ed.SetFocus()
                return True
        except Exception:
            return False
        return False

    def read_window_editor_text(self, hwnd: int, process_id: int) -> str | None:
        """Read text from the first non-password Document/Edit descendant in `hwnd`.

        Used as a targeted fallback when ``GetFocusedElement()`` temporarily returns
        ``None`` (for example right after typing into WinUI 3 / ``RichEditD2DPT``).

        Args:
            hwnd: Target top-level window handle.
            process_id: Expected owning PID of the editor control.

        Returns:
            Extracted editor text, or ``None`` if unavailable or owned by another PID.
        """
        try:
            mod, uia = self._get_uia()
            root = uia.ElementFromHandle(hwnd)
            if not root:
                return None
            cond = uia.CreateOrCondition(
                uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY_ID, 50030),
                uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY_ID, 50004),
            )
            ed = root.FindFirst(TREE_SCOPE_DESCENDANTS, cond)
            if not ed or int(ed.CurrentProcessId) != process_id or ed.CurrentIsPassword:
                return None
            for pattern_id, iface_name in ((10014, "IUIAutomationTextPattern"), (UIA_VALUE_PATTERN_ID, "IUIAutomationValuePattern")):
                try:
                    raw = ed.GetCurrentPattern(pattern_id)
                    if not raw:
                        continue
                    pattern = raw.QueryInterface(getattr(mod, iface_name))
                    return str(pattern.DocumentRange.GetText(12000) if pattern_id == 10014 else pattern.CurrentValue or "")
                except Exception:
                    continue
        except Exception:
            return None
        return None

    def read_window_text_values(self, hwnd: int, max_elements: int = 80) -> list[str]:
        """Collect unique non-empty names/values from Text/Edit/Document descendants.

        Provides a fallback readback for alternative calculator apps (such as
        ``Calculator +``) that do not expose ``AutomationId="CalculatorResults"``.

        Args:
            hwnd: Target top-level window handle.
            max_elements: Maximum number of matching descendants to inspect.

        Returns:
            Ordered list of unique non-empty strings extracted from ``hwnd``.
        """
        values: list[str] = []
        seen: set[str] = set()
        try:
            mod, uia = self._get_uia()
            root = uia.ElementFromHandle(hwnd)
            if not root:
                return values
            cond = uia.CreateOrCondition(
                uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY_ID, 50020),
                uia.CreateOrCondition(
                    uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY_ID, 50004),
                    uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY_ID, 50030),
                ),
            )
            found = root.FindAll(TREE_SCOPE_DESCENDANTS, cond)
            if not found:
                return values
            count = min(int(found.Length), max(1, int(max_elements)))
            for idx in range(count):
                try:
                    el = found.GetElement(idx)
                    if not el or el.CurrentIsPassword:
                        continue
                    name = str(el.CurrentName or "").strip()
                    if name and name not in seen:
                        seen.add(name)
                        values.append(name)
                    raw_val = el.GetCurrentPattern(UIA_VALUE_PATTERN_ID)
                    if raw_val:
                        val_pat = raw_val.QueryInterface(getattr(mod, "IUIAutomationValuePattern"))
                        val = str(val_pat.CurrentValue or "").strip()
                        if val and val not in seen:
                            seen.add(val)
                            values.append(val)
                except Exception:
                    continue
        except Exception:
            return values
        return values

    def act_at_point(
        self, px: int, py: int, *, operation: str, text: str = "", replace: bool = False,
        direction: str = "", amount: int = 1, before_effect: Any = None,
    ) -> dict[str, Any] | None:
        """Operate the accessible control at a screen point without moving or focusing the mouse.

        None means no suitable pattern was available before any effect. Once an effect
        is attempted, return a receipt even on failure so callers never duplicate it
        through physical input fallback.
        """
        mod, uia = self._get_uia()
        try:
            el = uia.ElementFromPoint(wintypes.POINT(px, py))
            if not el or not el.CurrentIsEnabled or el.CurrentIsOffscreen:
                return None
            # ElementFromPoint often returns the nested Text element inside a button,
            # or a list item inside a scrollable pane. Find the nearest applicable
            # control rather than guessing a nearby clickable coordinate.
            if operation == "click" and int(el.CurrentControlType) not in INTERACTIVE_CONTROL_TYPES:
                walker = uia.ControlViewWalker
                for _ in range(4):
                    parent = walker.GetParentElement(el)
                    if not parent:
                        break
                    el = parent
                    if int(el.CurrentControlType) in INTERACTIVE_CONTROL_TYPES:
                        break
            elif operation == "scroll":
                walker = uia.ControlViewWalker
                for _ in range(4):
                    if el.GetCurrentPattern(UIA_SCROLL_PATTERN_ID):
                        break
                    parent = walker.GetParentElement(el)
                    if not parent:
                        break
                    el = parent
            if not el.CurrentIsEnabled or el.CurrentIsOffscreen:
                return None
            name = str(el.CurrentName or "")
            rect = el.CurrentBoundingRectangle
            if not (rect.left <= px < rect.right and rect.top <= py < rect.bottom):
                return None
            patterns = {
                "click": ((UIA_TOGGLE_PATTERN_ID, "IUIAutomationTogglePattern", "Toggle"),
                          (UIA_SELECTION_ITEM_PATTERN_ID, "IUIAutomationSelectionItemPattern", "Select"),
                          (UIA_INVOKE_PATTERN_ID, "IUIAutomationInvokePattern", "Invoke")),
                "type": ((UIA_VALUE_PATTERN_ID, "IUIAutomationValuePattern", "SetValue"),),
                "scroll": ((UIA_SCROLL_PATTERN_ID, "IUIAutomationScrollPattern", "Scroll"),),
            }.get(operation, ())
        except Exception:
            return None

        for pattern_id, iface_name, method_name in patterns:
            try:
                raw = el.GetCurrentPattern(pattern_id)
                iface = getattr(mod, iface_name, None)
                if not raw or iface is None:
                    continue
                pattern = raw.QueryInterface(iface)
                if method_name == "SetValue":
                    if pattern.CurrentIsReadOnly:
                        continue
                    # Appending is only safe when the current field is empty. An
                    # arbitrary caret or selection needs foreground input.
                    if not replace and str(pattern.CurrentValue or ""):
                        continue
                elif method_name == "Scroll":
                    axis = "Horizontally" if direction in ("left", "right") else "Vertically"
                    if not getattr(pattern, f"Current{axis}Scrollable"):
                        continue
                before = (pattern.CurrentToggleState if method_name == "Toggle" else
                          pattern.CurrentHorizontalScrollPercent if method_name == "Scroll" and direction in ("left", "right") else
                          pattern.CurrentVerticalScrollPercent if method_name == "Scroll" else None)
            except Exception:
                continue

            if before_effect:
                before_effect()
            receipt = {"method": f"uia_{method_name.lower()}", "name": name,
                       "pixel_x": px, "pixel_y": py, "independent": True, "verified": False}
            try:
                if method_name == "SetValue":
                    pattern.SetValue(text)
                    receipt["verified"] = str(pattern.CurrentValue or "") == text
                elif method_name == "Scroll":
                    # UI Automation ScrollAmount: large decrement/increment = 0/3,
                    # small decrement/increment = 1/4, no amount = 2.
                    value = (0 if amount > 2 else 1) if direction in ("left", "up") else (3 if amount > 2 else 4)
                    horizontal = direction in ("left", "right")
                    pattern.Scroll(value if horizontal else 2, 2 if horizontal else value)
                    after = pattern.CurrentHorizontalScrollPercent if horizontal else pattern.CurrentVerticalScrollPercent
                    receipt["verified"] = after != before
                else:
                    getattr(pattern, method_name)()
                    if method_name == "Toggle":
                        receipt["verified"] = pattern.CurrentToggleState != before
                    elif method_name == "Select":
                        receipt["verified"] = bool(pattern.CurrentIsSelected)
                return receipt
            except Exception:
                receipt["effect_unknown"] = True
                return receipt
        return None

    def _build_cache_request(self, uia: Any, *, include_metadata: bool) -> Any:
        """Build a UIA `CacheRequest` to fetch element properties in one COM IPC round-trip."""
        req = uia.CreateCacheRequest()
        req.AddProperty(UIA_NAME_PROPERTY_ID)
        req.AddProperty(UIA_CONTROL_TYPE_PROPERTY_ID)
        req.AddProperty(UIA_BOUNDING_RECTANGLE_PROPERTY_ID)
        if include_metadata:
            req.AddProperty(UIA_AUTOMATION_ID_PROPERTY_ID)
            req.AddProperty(UIA_ACCELERATOR_KEY_PROPERTY_ID)
            req.AddProperty(UIA_ACCESS_KEY_PROPERTY_ID)
            req.AddProperty(UIA_IS_INVOKE_PATTERN_AVAILABLE_PROPERTY_ID)
            req.AddProperty(UIA_IS_VALUE_PATTERN_AVAILABLE_PROPERTY_ID)
            req.AddProperty(UIA_IS_TOGGLE_PATTERN_AVAILABLE_PROPERTY_ID)
            req.AddProperty(UIA_IS_SELECTION_ITEM_PATTERN_AVAILABLE_PROPERTY_ID)
            req.AddProperty(UIA_IS_SCROLL_PATTERN_AVAILABLE_PROPERTY_ID)
        return req

    def inspect_hwnds(
        self,
        hwnds: list[tuple[str, int]],
        monitor: MonitorInfo,
        filter_query: str | None = None,
        max_elements: int = 50,
        deadline_ms: float = 450.0,
        include_metadata: bool = False,
    ) -> list[dict[str, Any]]:
        """Enumerate visible interactive controls across one or more `(source_label, hwnd)` roots.

        Uses `IUIAutomationCacheRequest` + `FindAllBuildCache` when available to read
        names, control types, bounds, metadata, and pattern flags in a single IPC pass,
        transparently falling back to `FindAll` if the COM provider rejects caching.
        """
        started = time.perf_counter()
        self._bump("inspect_calls")
        _mod, uia = self._get_uia()
        cond = self._build_interactive_condition(uia)
        needle = filter_query.strip().lower() if filter_query else None
        cap_elements = max(1, int(max_elements))
        safe_deadline_ms = max(25.0, float(deadline_ms))
        results: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str, int, int]] = set()
        pattern_specs = (
            (UIA_INVOKE_PATTERN_ID, UIA_IS_INVOKE_PATTERN_AVAILABLE_PROPERTY_ID, "invoke"),
            (UIA_VALUE_PATTERN_ID, UIA_IS_VALUE_PATTERN_AVAILABLE_PROPERTY_ID, "value"),
            (UIA_TOGGLE_PATTERN_ID, UIA_IS_TOGGLE_PATTERN_AVAILABLE_PROPERTY_ID, "toggle"),
            (UIA_SELECTION_ITEM_PATTERN_ID, UIA_IS_SELECTION_ITEM_PATTERN_AVAILABLE_PROPERTY_ID, "select"),
            (UIA_SCROLL_PATTERN_ID, UIA_IS_SCROLL_PATTERN_AVAILABLE_PROPERTY_ID, "scroll"),
        )

        for source_label, hwnd in hwnds:
            if not hwnd or (time.perf_counter() - started) * 1000.0 > safe_deadline_ms:
                break
            use_cache = False
            collection = None
            try:
                root = uia.ElementFromHandle(hwnd)
                if not root:
                    continue
                try:
                    cache_req = self._build_cache_request(uia, include_metadata=include_metadata)
                    collection = root.FindAllBuildCache(TREE_SCOPE_DESCENDANTS, cond, cache_req)
                    use_cache = collection is not None
                    if use_cache:
                        self._bump("cache_request_hits")
                except Exception:
                    self._bump("cache_request_fallbacks")
                    collection = root.FindAll(TREE_SCOPE_DESCENDANTS, cond)
                    use_cache = False
            except Exception:
                self._bump("com_errors")
                continue
            if not collection:
                continue

            total = min(int(collection.Length), 350)
            for idx in range(total):
                if (time.perf_counter() - started) * 1000.0 > safe_deadline_ms:
                    break
                try:
                    el = collection.GetElement(idx)
                    raw_name = ((el.CachedName if use_cache else el.CurrentName) or "").strip()
                    if not raw_name or len(raw_name) > 96:
                        continue
                    if needle and needle not in raw_name.lower():
                        continue
                    ct_id = int(el.CachedControlType if use_cache else el.CurrentControlType)
                    ct_name = INTERACTIVE_CONTROL_TYPES.get(ct_id, "control")
                    rect = el.CachedBoundingRectangle if use_cache else el.CurrentBoundingRectangle
                    # Windows 11 auto-hide taskbar slides ~55px off the screen edge until hovered
                    margin = 100 if source_label == "taskbar" else 12
                    norm = self._normalize_rect(rect, monitor, allow_edge_margin=margin)
                    if norm is None:
                        continue
                    cx, cy, nw, nh = norm
                    dedupe = (raw_name.lower(), ct_name, cx // 4, cy // 4)
                    if dedupe in seen_keys:
                        continue
                    seen_keys.add(dedupe)
                    entry: dict[str, Any] = {
                        "name": raw_name,
                        "type": ct_name,
                        "source": source_label,
                        "x": cx,
                        "y": cy,
                        "w": nw,
                        "h": nh,
                    }
                    if include_metadata:
                        entry["element_id"] = f"el_{len(results) + 1}"
                        entry["pixel_bounds"] = [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)]
                        if use_cache:
                            auto_id = (getattr(el, "CachedAutomationId", "") or "").strip()
                            accel = (getattr(el, "CachedAcceleratorKey", "") or "").strip()
                            access = (getattr(el, "CachedAccessKey", "") or "").strip()
                        else:
                            auto_id = (getattr(el, "CurrentAutomationId", "") or "").strip()
                            accel = (getattr(el, "CurrentAcceleratorKey", "") or "").strip()
                            access = (getattr(el, "CurrentAccessKey", "") or "").strip()
                        if auto_id:
                            entry["automation_id"] = auto_id[:64]
                        if accel:
                            entry["accelerator_key"] = accel[:40]
                        if access:
                            entry["access_key"] = access[:32]
                        pats: list[str] = []
                        for pid, avail_prop_id, pname in pattern_specs:
                            try:
                                if use_cache:
                                    if bool(el.GetCachedPropertyValue(avail_prop_id)):
                                        pats.append(pname)
                                elif el.GetCurrentPattern(pid):
                                    pats.append(pname)
                            except Exception:
                                pass
                        if pats:
                            entry["patterns"] = pats
                    results.append(entry)
                    if len(results) >= cap_elements:
                        return results
                except Exception:
                    continue

        return results

    def find_and_activate_in_hwnds(
        self,
        hwnds: list[tuple[str, int]],
        name_query: str,
        control_type: str | None = None,
        monitor: MonitorInfo | None = None,
        prefer_direct_invoke: bool = True,
    ) -> dict[str, Any] | None:
        """Locate a control across one or more HWNDs (window, taskbar, desktop) and activate it."""
        needle = (name_query or "").strip().lower()
        if not needle:
            return None
        self._bump("activate_calls")
        mod, uia = self._get_uia()
        cond = self._build_interactive_condition(uia)
        ct_filter = control_type.strip().lower() if control_type else None
        exact_match: Any = None
        partial_match: Any = None

        for source_label, hwnd in hwnds:
            if not hwnd:
                continue
            try:
                root = uia.ElementFromHandle(hwnd)
                collection = root.FindAll(TREE_SCOPE_DESCENDANTS, cond) if root else None
            except Exception:
                continue
            if not collection:
                continue

            total = min(int(collection.Length), 400)
            for idx in range(total):
                try:
                    el = collection.GetElement(idx)
                    raw_name = (el.CurrentName or "").strip()
                    if not raw_name:
                        continue
                    el_type = INTERACTIVE_CONTROL_TYPES.get(int(el.CurrentControlType), "control")
                    if ct_filter and el_type != ct_filter:
                        continue
                    low = raw_name.lower()
                    if low == needle:
                        exact_match = (el, raw_name, el_type, source_label)
                        break
                    if needle in low and partial_match is None:
                        partial_match = (el, raw_name, el_type, source_label)
                except Exception:
                    continue
            if exact_match is not None:
                break

        chosen = exact_match or partial_match
        if chosen is None:
            return None

        el, el_name, el_type, source_label = chosen
        rect = el.CurrentBoundingRectangle
        cx_px = int(round((int(rect.left) + int(rect.right)) / 2.0))
        cy_px = int(round((int(rect.top) + int(rect.bottom)) / 2.0))

        invoked = False
        method = "coordinates"
        if prefer_direct_invoke:
            for pattern_id, iface_name, action_name, method_label in (
                (UIA_INVOKE_PATTERN_ID, "IUIAutomationInvokePattern", "Invoke", "uia_invoke"),
                (UIA_TOGGLE_PATTERN_ID, "IUIAutomationTogglePattern", "Toggle", "uia_toggle"),
                (UIA_SELECTION_ITEM_PATTERN_ID, "IUIAutomationSelectionItemPattern", "Select", "uia_select"),
            ):
                try:
                    raw_pat = el.GetCurrentPattern(pattern_id)
                    if raw_pat:
                        iface = getattr(mod, iface_name, None)
                        if iface is not None:
                            pat = raw_pat.QueryInterface(iface)
                            getattr(pat, action_name)()
                            invoked = True
                            method = method_label
                            break
                except Exception:
                    continue

        norm_x = norm_y = None
        if monitor is not None:
            norm_x = max(0, min(1000, int(round(((cx_px - monitor.left) / max(1, monitor.width)) * 1000))))
            norm_y = max(0, min(1000, int(round(((cy_px - monitor.top) / max(1, monitor.height)) * 1000))))

        return {
            "found": True,
            "name": el_name,
            "type": el_type,
            "source": source_label,
            "invoked": invoked,
            "method": method,
            "pixel_x": cx_px,
            "pixel_y": cy_px,
            "norm_x": norm_x,
            "norm_y": norm_y,
        }

    def set_value_in_hwnds(
        self,
        hwnds: list[tuple[str, int]],
        name_query: str,
        value: str,
        *,
        automation_id: str | None = None,
        monitor: MonitorInfo | None = None,
    ) -> dict[str, Any] | None:
        """Set text directly on an input/combobox via UIA `ValuePattern.SetValue` (<15ms, zero click race)."""
        if "\x00" in value:
            raise ValueError("Value must not contain NUL bytes.")
        needle = (name_query or "").strip().lower()
        aid_raw = (automation_id or "").strip()
        aid_needle = aid_raw.lower()
        if not needle and not aid_needle:
            return None

        self._bump("set_value_calls")
        mod, uia = self._get_uia()
        cond = self._build_interactive_condition(uia)
        exact_match: Any = None
        partial_match: Any = None

        for source_label, hwnd in hwnds:
            if not hwnd:
                continue
            try:
                root = uia.ElementFromHandle(hwnd)
                if not root:
                    continue
                # Fast path: O(1) targeted lookup when caller provides exact AutomationId
                if aid_raw:
                    try:
                        direct = root.FindFirst(
                            TREE_SCOPE_DESCENDANTS,
                            uia.CreatePropertyCondition(UIA_AUTOMATION_ID_PROPERTY_ID, aid_raw),
                        )
                        if direct and getattr(direct, "CurrentIsEnabled", True) and not getattr(direct, "CurrentIsOffscreen", False):
                            d_name = (getattr(direct, "CurrentName", "") or "").strip()
                            d_type = INTERACTIVE_CONTROL_TYPES.get(int(direct.CurrentControlType), "control")
                            exact_match = (direct, d_name or aid_raw, d_type, source_label)
                            break
                    except Exception:
                        pass
                collection = root.FindAll(TREE_SCOPE_DESCENDANTS, cond)
            except Exception:
                self._bump("com_errors")
                continue
            if not collection:
                continue

            total = min(int(collection.Length), 400)
            for idx in range(total):
                try:
                    el = collection.GetElement(idx)
                    raw_name = (el.CurrentName or "").strip()
                    el_aid = (getattr(el, "CurrentAutomationId", "") or "").strip()
                    el_type = INTERACTIVE_CONTROL_TYPES.get(int(el.CurrentControlType), "control")
                    if aid_needle and el_aid.lower() == aid_needle:
                        exact_match = (el, raw_name or el_aid, el_type, source_label)
                        break
                    if not raw_name or not needle:
                        continue
                    low = raw_name.lower()
                    if low == needle:
                        exact_match = (el, raw_name, el_type, source_label)
                        break
                    if needle in low and partial_match is None:
                        partial_match = (el, raw_name, el_type, source_label)
                except Exception:
                    continue
            if exact_match is not None:
                break

        chosen = exact_match or partial_match
        if chosen is None:
            return None

        el, el_name, el_type, source_label = chosen
        rect = el.CurrentBoundingRectangle
        cx_px = int(round((int(rect.left) + int(rect.right)) / 2.0))
        cy_px = int(round((int(rect.top) + int(rect.bottom)) / 2.0))
        set_ok = False
        readback = ""
        is_pw = False
        try:
            is_pw = bool(getattr(el, "CurrentIsPassword", False))
            raw_pat = el.GetCurrentPattern(UIA_VALUE_PATTERN_ID)
            iface = getattr(mod, "IUIAutomationValuePattern", None)
            if raw_pat and iface is not None:
                pat = raw_pat.QueryInterface(iface)
                if getattr(pat, "CurrentIsReadOnly", False) is True:
                    set_ok = False
                else:
                    try:
                        el.SetFocus()
                    except Exception:
                        pass
                    pat.SetValue(value)
                    readback = str(getattr(pat, "CurrentValue", "") or "")
                    set_ok = True
        except Exception:
            self._bump("com_errors")
            set_ok = False

        norm_x = norm_y = None
        if monitor is not None:
            norm_x = max(0, min(1000, int(round(((cx_px - monitor.left) / max(1, monitor.width)) * 1000))))
            norm_y = max(0, min(1000, int(round(((cy_px - monitor.top) / max(1, monitor.height)) * 1000))))

        verified = set_ok and (is_pw or value == "" or value in readback)
        return {
            "found": True,
            "value_set": set_ok,
            "verified": verified,
            "name": el_name,
            "type": el_type,
            "source": source_label,
            "pixel_x": cx_px,
            "pixel_y": cy_px,
            "norm_x": norm_x,
            "norm_y": norm_y,
        }

    def find_password_field_rects(
        self,
        hwnd: int,
        monitor: MonitorInfo,
        *,
        max_elements: int = 24,
    ) -> list[tuple[int, int, int, int]]:
        """Return physical bounding rects of visible password inputs in `hwnd` via `UIA_IsPasswordPropertyId`.

        Used by `PrivacyShield` to mask password boxes before captured frames ever
        leave the PC. Fails safe (returns `[]`) on any COM error or hidden element.
        """
        if not hwnd:
            return []
        self._bump("password_scans")
        try:
            _mod, uia = self._get_uia()
            root = uia.ElementFromHandle(hwnd)
            if not root:
                return []
            cond = self._get_cached_com_obj(
                uia,
                "pw_cond",
                lambda: uia.CreateAndCondition(
                    uia.CreatePropertyCondition(UIA_IS_PASSWORD_PROPERTY_ID, True),
                    uia.CreatePropertyCondition(UIA_IS_OFFSCREEN_PROPERTY_ID, False),
                ),
            )
            use_cache = False
            collection = None
            try:
                rect_req = self._get_cached_com_obj(
                    uia,
                    "pw_rect_req",
                    lambda: (lambda r: (r.AddProperty(UIA_BOUNDING_RECTANGLE_PROPERTY_ID), r)[1])(
                        uia.CreateCacheRequest()
                    ),
                )
                collection = root.FindAllBuildCache(TREE_SCOPE_DESCENDANTS, cond, rect_req)
                use_cache = collection is not None
            except Exception:
                collection = root.FindAll(TREE_SCOPE_DESCENDANTS, cond)
                use_cache = False
            if not collection:
                return []
            mon_r = monitor.left + monitor.width
            mon_b = monitor.top + monitor.height
            rects: list[tuple[int, int, int, int]] = []
            total = min(int(collection.Length), max(1, int(max_elements)))
            for idx in range(total):
                try:
                    el = collection.GetElement(idx)
                    r = el.CachedBoundingRectangle if use_cache else el.CurrentBoundingRectangle
                    left = max(monitor.left, int(r.left) - 4)
                    top = max(monitor.top, int(r.top) - 4)
                    right = min(mon_r, int(r.right) + 4)
                    bottom = min(mon_b, int(r.bottom) + 4)
                    if right - left >= 8 and bottom - top >= 8:
                        rects.append((left, top, right, bottom))
                except Exception:
                    continue
            return rects
        except Exception:
            self._bump("com_errors")
            return []

    def is_private_browser_window(self, hwnd: int) -> bool:
        """Detect Incognito/InPrivate browser windows via a single combined UIA COM query."""
        if not hwnd:
            return False
        self._bump("private_window_checks")
        try:
            _mod, uia = self._get_uia()
            root = uia.ElementFromHandle(hwnd)
            if not root:
                return False
            root_name = str(getattr(root, "CurrentName", "") or "").lower()
            if any(tok in root_name for tok in ("incognito", "inprivate", "private browsing")):
                return True
            cond = self._get_cached_com_obj(
                uia,
                "private_badge_cond",
                lambda: uia.CreateAndCondition(
                    uia.CreateOrCondition(
                        uia.CreatePropertyCondition(UIA_NAME_PROPERTY_ID, "Incognito"),
                        uia.CreatePropertyCondition(UIA_NAME_PROPERTY_ID, "InPrivate"),
                    ),
                    uia.CreatePropertyCondition(UIA_IS_OFFSCREEN_PROPERTY_ID, False),
                ),
            )
            return bool(root.FindFirst(TREE_SCOPE_DESCENDANTS, cond))
        except Exception:
            self._bump("com_errors")
            return False
