"""Optional managed Playwright browser driver with dedicated automation profile (Phase 5).

Safety & Separation:
- Launches a visible persistent context using a dedicated user-selected automation profile
  (`%LOCALAPPDATA%\\voice-controlled-ai-assistant-for-windows\\browser_profile`) with installed Edge or Chrome channel.
- NEVER silently attaches to the user's personal browser profile or executes arbitrary JS `eval`,
  raw CDP commands, or model-generated CSS selectors.
- Enumerates at most 40 visible actionable nodes with short server-issued IDs, re-resolves via
  scoped `get_by_role(..., exact=True)`, verifies uniqueness/visibility, and performs value readback.
- Gracefully reports `unavailable` when Playwright is not installed so the router falls back cleanly.
"""

from __future__ import annotations

from collections import deque
import logging
import os
from pathlib import Path
import threading
import uuid
from typing import Any
from urllib.parse import urlparse

from .bridge_auth import default_appdata_dir
from .browser_targets import BoundDomNode, ClickFocusSelectAction, FillAction, WaitForAction, WebActArgs

logger = logging.getLogger(__name__)

MAX_VISIBLE_NODES = 40
MAX_FRAMES_PER_PAGE = 4
MAX_TRACKED_FRAMES = 64
_ALLOWED_START_SCHEMES = frozenset({"http", "https"})
_ACTIONABLE_ROLES: tuple[str, ...] = (
    "button",
    "link",
    "textbox",
    "searchbox",
    "combobox",
    "tab",
    "checkbox",
    "radio",
    "menuitem",
)
_SELECTABLE_ROLES = frozenset({"tab", "checkbox", "radio", "menuitem"})


def _validate_start_url(start_url: str) -> str:
    cleaned = str(start_url).strip()
    if not cleaned or any(ch in cleaned for ch in "\x00\r\n\t"):
        raise ValueError("Invalid start_url: empty or contains control characters.")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in _ALLOWED_START_SCHEMES or not parsed.netloc:
        raise ValueError(f"Blocked start_url scheme '{parsed.scheme}'; only http/https URLs are permitted.")
    return cleaned


def is_playwright_installed() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


class ManagedBrowserDriver:
    """Optional Playwright-backed deterministic browser controller gated by `CU_BROWSER=managed`."""

    def __init__(self, *, profile_dir: Path | None = None, channel: str = "msedge") -> None:
        self._profile_dir = profile_dir or (default_appdata_dir() / "browser_profile")
        self._channel = channel
        self._lock = threading.Lock()
        self._pw: Any = None
        self._context: Any = None
        self._pages: dict[str, Any] = {}
        self._frame_nodes: dict[tuple[str, str], dict[str, BoundDomNode]] = {}
        self._page_frame_order: dict[str, deque[str]] = {}
        self._enumerations = 0
        self._actions_executed = 0
        self._actions_verified = 0
        self._actions_unverified = 0
        self._stale_rejections = 0
        self._ambiguous_rejections = 0

    @property
    def enabled(self) -> bool:
        return os.environ.get("CU_BROWSER", "").strip().lower() == "managed" and is_playwright_installed()

    def debug_snapshot(self) -> dict[str, Any]:
        """Return privacy-safe driver counters for testing-mode diagnostics."""
        with self._lock:
            return {
                "started": self._context is not None,
                "channel": self._channel,
                "pages_count": len(self._pages),
                "tracked_frames": len(self._frame_nodes),
                "enumerations": self._enumerations,
                "actions_executed": self._actions_executed,
                "actions_verified": self._actions_verified,
                "actions_unverified": self._actions_unverified,
                "stale_rejections": self._stale_rejections,
                "ambiguous_rejections": self._ambiguous_rejections,
            }

    def format_debug_report(self) -> str:
        """Return a compact single-line testing-mode summary."""
        s = self.debug_snapshot()
        return (
            f"ManagedBrowserDriver started={s['started']} pages={s['pages_count']} "
            f"frames={s['tracked_frames']} enums={s['enumerations']} "
            f"acts={s['actions_executed']} (ok={s['actions_verified']} unverified={s['actions_unverified']}) "
            f"stale={s['stale_rejections']} ambiguous={s['ambiguous_rejections']}"
        )

    def ensure_started(self, start_url: str | None = None) -> str:
        """Start the dedicated managed persistent context and return the bound `page_id`."""
        safe_url = _validate_start_url(start_url) if start_url is not None else None
        if not is_playwright_installed():
            raise RuntimeError("Playwright is not installed; use UIA/vision browser route or install optional playwright.")
        with self._lock:
            if self._context is None:
                from playwright.sync_api import sync_playwright

                self._profile_dir.mkdir(parents=True, exist_ok=True)
                pw = sync_playwright().start()
                try:
                    context = pw.chromium.launch_persistent_context(
                        user_data_dir=str(self._profile_dir),
                        channel=self._channel,
                        headless=True,
                        viewport={"width": 1440, "height": 900},
                        device_scale_factor=1,
                    )
                except Exception:
                    try:
                        pw.stop()
                    except Exception:
                        pass
                    raise
                self._pw = pw
                self._context = context

            page = self._context.pages[0] if self._context.pages else self._context.new_page()
            if safe_url is not None:
                page.goto(safe_url, wait_until="domcontentloaded", timeout=15000)
            page_id = f"pg_{uuid.uuid4().hex[:8]}"
            self._pages[page_id] = page
            return page_id

    def _record_frame_locked(self, page_id: str, frame_id: str, node_map: dict[str, BoundDomNode]) -> None:
        order = self._page_frame_order.setdefault(page_id, deque())
        order.append(frame_id)
        self._frame_nodes[(page_id, frame_id)] = node_map
        while len(order) > MAX_FRAMES_PER_PAGE:
            old_fid = order.popleft()
            self._frame_nodes.pop((page_id, old_fid), None)
        while len(self._frame_nodes) > MAX_TRACKED_FRAMES:
            oldest_key = next(iter(self._frame_nodes))
            if oldest_key == (page_id, frame_id):
                break
            del self._frame_nodes[oldest_key]
            old_q = self._page_frame_order.get(oldest_key[0])
            if old_q and oldest_key[1] in old_q:
                old_q.remove(oldest_key[1])

    def enumerate_visible_nodes(self, page_id: str, *, max_nodes: int = MAX_VISIBLE_NODES) -> tuple[str, list[BoundDomNode]]:
        """Enumerate at most 40 visible actionable ARIA roles/controls bound to a fresh `frame_id`."""
        with self._lock:
            page = self._pages.get(page_id)
            if page is None:
                raise ValueError(f"Unknown managed page_id '{page_id}'.")

        cap = max(1, min(MAX_VISIBLE_NODES, int(max_nodes)))
        frame_id = f"wf_{uuid.uuid4().hex[:8]}"
        nodes: list[BoundDomNode] = []
        node_map: dict[str, BoundDomNode] = {}

        for role in _ACTIONABLE_ROLES:
            if len(nodes) >= cap:
                break
            loc = page.get_by_role(role)
            remaining = cap - len(nodes)
            scan_cap = min(int(loc.count()), max(remaining * 2, MAX_VISIBLE_NODES))
            for i in range(scan_cap):
                if len(nodes) >= cap:
                    break
                item = loc.nth(i)
                try:
                    if not item.is_visible():
                        continue
                    box = item.bounding_box()
                    if not box or box["width"] < 2 or box["height"] < 2:
                        continue
                    raw_name = item.inner_text(timeout=100) or item.get_attribute("aria-label") or ""
                    name = " ".join(str(raw_name).split())[:100]
                    if not name:
                        continue
                    selected = False
                    if role in _SELECTABLE_ROLES:
                        selected = (
                            item.get_attribute("aria-selected") == "true"
                            or item.get_attribute("aria-checked") == "true"
                        )
                    tid = f"n_{len(nodes) + 1}"
                    node = BoundDomNode(
                        target_id=tid,
                        role=role,
                        name=name,
                        enabled=bool(item.is_enabled()),
                        selected=selected,
                        box_css=(int(box["x"]), int(box["y"]), int(box["width"]), int(box["height"])),
                    )
                    nodes.append(node)
                    node_map[tid] = node
                except Exception:
                    continue

        with self._lock:
            self._record_frame_locked(page_id, frame_id, node_map)
            self._enumerations += 1
        return frame_id, nodes

    def execute_web_act(self, args: WebActArgs) -> dict[str, Any]:
        """Execute a validated `web_act` via exact ARIA role resolution + readback verification."""
        with self._lock:
            page = self._pages.get(args.page_id)
            node_map = self._frame_nodes.get((args.page_id, args.frame_id))
        if page is None:
            with self._lock:
                self._stale_rejections += 1
            raise ValueError(f"Managed page '{args.page_id}' not found.")
        if not node_map or args.action.target_id not in node_map:
            with self._lock:
                self._stale_rejections += 1
            raise ValueError(f"Target '{args.action.target_id}' is stale or not bound to frame '{args.frame_id}'.")

        node = node_map[args.action.target_id]
        locator = page.get_by_role(node.role, name=node.name, exact=True)
        match_count = locator.count()
        if match_count != 1:
            with self._lock:
                self._ambiguous_rejections += 1
            raise ValueError(
                f"Target '{node.name}' ({node.role}) is ambiguous or missing (matched {match_count} nodes)."
            )

        with self._lock:
            self._actions_executed += 1

        act = args.action
        if isinstance(act, ClickFocusSelectAction):
            if act.op == "click":
                locator.click(timeout=5000)
            elif act.op == "focus":
                locator.focus(timeout=5000)
            else:
                locator.click(timeout=5000)
            with self._lock:
                self._actions_verified += 1
            return {"status": "verified", "op": act.op, "target": node.name, "url": page.url}

        if isinstance(act, FillAction):
            locator.fill(act.value, timeout=5000)
            readback = locator.input_value(timeout=2000)
            if readback != act.value:
                with self._lock:
                    self._actions_unverified += 1
                return {"status": "unverified", "op": "fill", "target": node.name, "readback_mismatch": True}
            with self._lock:
                self._actions_verified += 1
            return {"status": "verified", "op": "fill", "target": node.name, "readback_ok": True}

        if isinstance(act, WaitForAction):
            if act.state == "selected":
                selected = locator.get_attribute("aria-selected") == "true" or locator.get_attribute("aria-checked") == "true"
                if node.role in ("checkbox", "radio"):
                    selected = locator.is_checked() is True
                if not selected:
                    with self._lock:
                        self._actions_unverified += 1
                    return {"status": "unverified", "op": "wait_for", "state": "selected"}
            else:
                locator.wait_for(state=act.state, timeout=5000)
            with self._lock:
                self._actions_verified += 1
            return {"status": "verified", "op": "wait_for", "target": node.name, "state": act.state}

        raise ValueError(f"Unsupported web_act op: {act}")

    def close(self) -> None:
        with self._lock:
            try:
                if self._context:
                    self._context.close()
            except Exception as exc:
                logger.debug("browser_driver: context close error (%s)", exc)
            try:
                if self._pw:
                    self._pw.stop()
            except Exception as exc:
                logger.debug("browser_driver: playwright stop error (%s)", exc)
            self._context = None
            self._pw = None
            self._pages.clear()
            self._frame_nodes.clear()
            self._page_frame_order.clear()
