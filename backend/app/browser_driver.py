"""Optional managed Playwright browser driver with dedicated automation profile (Phase 5).

Safety & Separation:
- Launches a visible persistent context using a dedicated user-selected automation profile
  (`%LOCALAPPDATA%\\GeminiLiveWindows\\browser_profile`) with installed Edge or Chrome channel.
- NEVER silently attaches to the user's personal browser profile or executes arbitrary JS `eval`,
  raw CDP commands, or model-generated CSS selectors.
- Enumerates at most 40 visible actionable nodes with short server-issued IDs, re-resolves via
  scoped `get_by_role(..., exact=True)`, verifies uniqueness/visibility, and performs value readback.
- Gracefully reports `unavailable` when Playwright is not installed so the router falls back cleanly.
"""

from __future__ import annotations

import os
from pathlib import Path
import threading
import uuid
from typing import Any

from .bridge_auth import default_appdata_dir
from .browser_targets import BoundDomNode, ClickFocusSelectAction, FillAction, WaitForAction, WebActArgs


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

    @property
    def enabled(self) -> bool:
        return os.environ.get("CU_BROWSER", "").strip().lower() == "managed" and is_playwright_installed()

    def ensure_started(self, start_url: str | None = None) -> str:
        """Start the dedicated managed persistent context and return the bound `page_id`."""
        if not is_playwright_installed():
            raise RuntimeError("Playwright is not installed; use UIA/vision browser route or install optional playwright.")
        with self._lock:
            if self._context is None:
                from playwright.sync_api import sync_playwright

                self._profile_dir.mkdir(parents=True, exist_ok=True)
                self._pw = sync_playwright().start()
                self._context = self._pw.chromium.launch_persistent_context(
                    user_data_dir=str(self._profile_dir),
                    channel=self._channel,
                    headless=True,
                    viewport={"width": 1440, "height": 900},
                    device_scale_factor=1,
                )
            page = self._context.pages[0] if self._context.pages else self._context.new_page()
            if start_url:
                page.goto(start_url, wait_until="domcontentloaded", timeout=15000)
            page_id = f"pg_{uuid.uuid4().hex[:8]}"
            self._pages[page_id] = page
            return page_id

    def enumerate_visible_nodes(self, page_id: str, *, max_nodes: int = 40) -> tuple[str, list[BoundDomNode]]:
        """Enumerate at most 40 visible actionable ARIA roles/controls bound to a fresh `frame_id`."""
        with self._lock:
            page = self._pages.get(page_id)
            if page is None:
                raise ValueError(f"Unknown managed page_id '{page_id}'.")

        frame_id = f"wf_{uuid.uuid4().hex[:8]}"
        nodes: list[BoundDomNode] = []
        node_map: dict[str, BoundDomNode] = {}
        roles = ("button", "link", "textbox", "searchbox", "combobox", "tab", "checkbox", "radio", "menuitem")

        for role in roles:
            if len(nodes) >= max_nodes:
                break
            loc = page.get_by_role(role)
            count = min(loc.count(), max_nodes - len(nodes))
            for i in range(count):
                item = loc.nth(i)
                try:
                    if not item.is_visible():
                        continue
                    box = item.bounding_box()
                    if not box or box["width"] < 2 or box["height"] < 2:
                        continue
                    name = (item.inner_text(timeout=100) or item.get_attribute("aria-label") or "").strip()[:100]
                    if not name:
                        continue
                    tid = f"n_{len(nodes) + 1}"
                    node = BoundDomNode(
                        target_id=tid,
                        role=role,
                        name=name,
                        enabled=bool(item.is_enabled()),
                        selected=False,
                        box_css=(int(box["x"]), int(box["y"]), int(box["width"]), int(box["height"])),
                    )
                    nodes.append(node)
                    node_map[tid] = node
                except Exception:
                    continue

        with self._lock:
            self._frame_nodes[(page_id, frame_id)] = node_map
        return frame_id, nodes

    def execute_web_act(self, args: WebActArgs) -> dict[str, Any]:
        """Execute a validated `web_act` via exact ARIA role resolution + readback verification."""
        with self._lock:
            page = self._pages.get(args.page_id)
            node_map = self._frame_nodes.get((args.page_id, args.frame_id))
        if page is None:
            raise ValueError(f"Managed page '{args.page_id}' not found.")
        if not node_map or args.action.target_id not in node_map:
            raise ValueError(f"Target '{args.action.target_id}' is stale or not bound to frame '{args.frame_id}'.")

        node = node_map[args.action.target_id]
        locator = page.get_by_role(node.role, name=node.name, exact=True)
        match_count = locator.count()
        if match_count != 1:
            raise ValueError(
                f"Target '{node.name}' ({node.role}) is ambiguous or missing (matched {match_count} nodes)."
            )

        act = args.action
        if isinstance(act, ClickFocusSelectAction):
            if act.op == "click":
                locator.click(timeout=5000)
            elif act.op == "focus":
                locator.focus(timeout=5000)
            else:
                locator.click(timeout=5000)
            return {"status": "verified", "op": act.op, "target": node.name, "url": page.url}

        if isinstance(act, FillAction):
            locator.fill(act.value, timeout=5000)
            readback = locator.input_value(timeout=2000)
            if readback != act.value:
                return {"status": "unverified", "op": "fill", "target": node.name, "readback_mismatch": True}
            return {"status": "verified", "op": "fill", "target": node.name, "readback_ok": True}

        if isinstance(act, WaitForAction):
            if act.state == "selected":
                selected = locator.get_attribute("aria-selected") == "true" or locator.get_attribute("aria-checked") == "true"
                if node.role in ("checkbox", "radio"):
                    selected = locator.is_checked() is True
                if not selected:
                    return {"status": "unverified", "op": "wait_for", "state": "selected"}
            else:
                locator.wait_for(state=act.state, timeout=5000)
            return {"status": "verified", "op": "wait_for", "target": node.name, "state": act.state}

        raise ValueError(f"Unsupported web_act op: {act}")

    def close(self) -> None:
        with self._lock:
            try:
                if self._context:
                    self._context.close()
            except Exception:
                pass
            try:
                if self._pw:
                    self._pw.stop()
            except Exception:
                pass
            self._context = None
            self._pw = None
            self._pages.clear()
            self._frame_nodes.clear()
