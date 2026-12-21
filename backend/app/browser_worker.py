"""Dedicated single-event-loop async Playwright worker for Independent Agent Browser (Sol Delivery 3).

Strict isolation invariants:
- NEVER imports or calls `win32_controller`, `screen_capture`, `uia_inspector`, `ctypes.windll.user32`,
  host clipboard, host focus, or host MSS capture — even during errors, fallback, or shutdown.
- Owns its own asyncio event loop on a dedicated worker thread so Playwright objects are NEVER
  shared across arbitrary threads.
- Launches headless Chromium/Edge/Chrome with an isolated automation profile (`1440x900` CSS
  viewport, `device_scale_factor=1`) so the human keeps full control of their host mouse & keyboard.
- Emits monotonic `CursorUpdateEvent`s (`cursor_seq`) in CSS pixels for the Pill's Agent View.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Callable
import uuid

from .surfaces.base import CursorPhase, CursorUpdateEvent

ACTIONABLE_ROLES: tuple[str, ...] = (
    "button",
    "link",
    "tab",
    "textbox",
    "searchbox",
    "combobox",
    "checkbox",
    "radio",
    "option",
    "menuitem",
)


@dataclass(frozen=True)
class IndexedDomNode:
    """Single actionable DOM control bound to a specific `(frame_id, epoch)` observation."""

    target_id: str
    role: str
    name: str
    x: int
    y: int
    width: int
    height: int
    enabled: bool
    selected: bool | None
    nth: int = 0
    handle: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "role": self.role,
            "name": self.name,
            "box": {"x": self.x, "y": self.y, "width": self.width, "height": self.height},
            "enabled": self.enabled,
            "selected": self.selected,
        }


def probe_playwright_available() -> tuple[bool, str]:
    """Check whether `playwright` Python package is installed in the active environment."""
    try:
        import playwright.async_api  # noqa: F401
        return True, "playwright_installed"
    except ImportError:
        return False, "playwright_not_installed"


class AgentBrowserWorker:
    """Single-loop headless Playwright worker providing an independent browser + virtual cursor."""

    def __init__(
        self,
        *,
        surface_id: str,
        width: int = 1440,
        height: int = 900,
        profile_dir: Path | None = None,
        channel: str | None = None,
        on_cursor: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.surface_id = surface_id
        self.width = width
        self.height = height
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        if profile_dir is None:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="pill_agent_browser_")
            self.profile_dir = Path(self._temp_dir.name)
        else:
            self.profile_dir = profile_dir
        self._channel = channel
        self._on_cursor = on_cursor

        self._pw: Any = None
        self._context: Any = None
        self._page: Any = None
        self._started = False
        self._paused = False
        self._human_takeover = False
        self._epoch = 1
        self._cursor_seq = 0
        self._last_frame_id = f"bf_{uuid.uuid4().hex[:10]}"
        self._nodes_by_frame: dict[str, dict[str, IndexedDomNode]] = {}
        self._frame_order: list[str] = []
        self._held_buttons: list[str] = []
        self._lock = threading.Lock()

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def is_started(self) -> bool:
        return self._started

    @property
    def is_paused(self) -> bool:
        return self._paused or self._human_takeover

    def _emit_cursor(
        self,
        *,
        run_id: str,
        revision: int,
        action_id: str | None,
        x: int,
        y: int,
        phase: CursorPhase,
        buttons: tuple[str, ...] = (),
        semantic_label: str | None = None,
    ) -> None:
        if not self._on_cursor:
            return
        with self._lock:
            self._cursor_seq += 1
            cseq = self._cursor_seq
        ev = CursorUpdateEvent(
            run_id=run_id,
            revision=revision,
            surface_id=self.surface_id,
            epoch=self._epoch,
            frame_id=self._last_frame_id,
            cursor_seq=cseq,
            action_id=action_id,
            space="css",
            x=int(x),
            y=int(y),
            phase=phase,
            buttons=buttons,
            semantic_label=semantic_label,
        )
        try:
            self._on_cursor(ev.to_wire())
        except Exception:
            pass

    async def start(self) -> dict[str, Any]:
        """Launch isolated headless browser context (tries installed Edge/Chrome channel, then bundled Chromium)."""
        if self._started and self._page is not None:
            return {"started": True, "engine": self._channel or "chromium", "viewport": [self.width, self.height]}

        from playwright.async_api import async_playwright

        self._pw = await async_playwright().start()
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        channels_to_try: list[str | None] = (
            [self._channel] if self._channel else ["msedge", "chrome", None]
        )
        last_err: Exception | None = None
        for ch in channels_to_try:
            try:
                launch_kwargs: dict[str, Any] = {
                    "user_data_dir": str(self.profile_dir),
                    "headless": True,
                    "viewport": {"width": self.width, "height": self.height},
                    "device_scale_factor": 1,
                }
                if ch:
                    launch_kwargs["channel"] = ch
                self._context = await self._pw.chromium.launch_persistent_context(**launch_kwargs)
                self._channel = ch or "chromium"
                break
            except Exception as exc:
                last_err = exc
                continue

        if self._context is None:
            await self._pw.stop()
            self._pw = None
            raise RuntimeError(f"Could not launch headless Agent Browser: {last_err}")

        self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()
        await self._page.set_viewport_size({"width": self.width, "height": self.height})
        self._started = True
        self._epoch += 1
        return {"started": True, "engine": self._channel, "viewport": [self.width, self.height]}

    async def navigate(self, url: str) -> dict[str, Any]:
        if not self._started:
            await self.start()
        await self._page.goto(url, wait_until="domcontentloaded", timeout=15000)
        self._epoch += 1
        self._nodes_by_frame.clear()
        self._frame_order.clear()
        return {"navigated": True, "url": self._page.url, "epoch": self._epoch}

    async def observe(self, *, include_image: bool = True, max_candidates: int = 40) -> dict[str, Any]:
        """Capture clean viewport PNG and enumerate up to `max_candidates` visible actionable controls."""
        if not self._started:
            await self.start()

        frame_id = f"bf_{uuid.uuid4().hex[:10]}"
        self._last_frame_id = frame_id
        nodes: list[IndexedDomNode] = []
        node_map: dict[str, IndexedDomNode] = {}
        counter = 0

        for role in ACTIONABLE_ROLES:
            if counter >= max_candidates:
                break
            loc = self._page.get_by_role(role)
            try:
                handles = await loc.element_handles()
            except Exception:
                continue
            # One DOM read per element, concurrently, instead of seven sequential
            # Playwright RPCs (visibility, bounds, labels, text, enabled, and selection).
            sample = handles[:25]
            details = await asyncio.gather(*[
                handle.evaluate("""el => {
                    const r = el.getBoundingClientRect(), style = getComputedStyle(el);
                    const label = el.getAttribute('aria-label') ||
                        Array.from(el.labels || []).map(x => x.innerText).join(' ') ||
                        el.innerText || el.getAttribute('placeholder') || '';
                    const selected = el.getAttribute('aria-selected') ?? el.getAttribute('aria-pressed') ??
                        el.getAttribute('aria-checked') ?? (typeof el.checked === 'boolean' ? String(el.checked) : null);
                    return {visible: el.isConnected && r.width >= 2 && r.height >= 2 &&
                        style.visibility !== 'hidden' && style.visibility !== 'collapse' && el.getClientRects().length > 0,
                        x: r.x, y: r.y, width: r.width, height: r.height, label,
                        enabled: !el.matches(':disabled') && !el.closest('[aria-disabled="true"]'), selected};
                }""") for handle in sample
            ], return_exceptions=True)
            retained_handles = set()
            for idx, (handle, info) in enumerate(zip(sample, details)):
                if counter >= max_candidates:
                    break
                try:
                    if not isinstance(info, dict) or not info.get("visible"):
                        continue
                    name = (str(info.get("label") or "").strip() or role)[:80]
                    selected = None if info.get("selected") is None else info["selected"] == "true"
                    counter += 1
                    tid = f"el_{counter}"
                    node = IndexedDomNode(
                        target_id=tid,
                        role=role,
                        name=name,
                        x=int(round(info["x"])),
                        y=int(round(info["y"])),
                        width=int(round(info["width"])),
                        height=int(round(info["height"])),
                        enabled=bool(info["enabled"]),
                        selected=selected,
                        nth=idx,
                        handle=handle,
                    )
                    nodes.append(node)
                    node_map[tid] = node
                    retained_handles.add(handle)
                except Exception:
                    continue
            for handle in handles:
                if handle not in retained_handles:
                    try:
                        await handle.dispose()
                    except Exception:
                        pass

        self._nodes_by_frame[frame_id] = node_map
        self._frame_order.append(frame_id)
        while len(self._frame_order) > 8:
            old = self._frame_order.pop(0)
            old_nodes = self._nodes_by_frame.pop(old, {})
            for old_node in old_nodes.values():
                if old_node.handle is not None:
                    try:
                        await old_node.handle.dispose()
                    except Exception:
                        pass

        png_bytes: bytes | None = None
        if include_image:
            png_bytes = await self._page.screenshot(type="png")

        title = ""
        try:
            title = await self._page.title()
        except Exception:
            pass

        return {
            "frame_id": frame_id,
            "epoch": self._epoch,
            "url": self._page.url,
            "title": title,
            "width": self.width,
            "height": self.height,
            "image_png": png_bytes,
            "candidates": [n.to_dict() for n in nodes],
        }

    def _resolve_node(self, frame_id: str, target_id: str) -> IndexedDomNode:
        fmap = self._nodes_by_frame.get(frame_id)
        if fmap is None:
            raise ValueError(f"Stale frame_id '{frame_id}' — re-observe page before acting.")
        node = fmap.get(target_id)
        if node is None:
            raise ValueError(f"Unknown target_id '{target_id}' on frame '{frame_id}'.")
        return node

    async def _locate_unique(self, node: IndexedDomNode) -> Any:
        loc = self._page.get_by_role(node.role, name=node.name, exact=True)
        cnt = await loc.count()
        if cnt == 1:
            candidate = loc.first
            if node.handle is None or await candidate.evaluate("(el, original) => el === original && el.isConnected", node.handle):
                return node.handle or candidate
            raise ValueError("Browser target identity changed; re-observe before acting.")
        if cnt > 1:
            raise ValueError(f"Ambiguous browser target '{node.name}' ({cnt} matching {node.role} nodes).")
        # Some textboxes expose a placeholder instead of an accessible name.
        # An ordinal is only usable if the exact observed DOM node survived.
        fallback = self._page.get_by_role(node.role).nth(node.nth)
        if await fallback.count() == 0 or node.handle is None or not await fallback.evaluate("(el, original) => el === original && el.isConnected", node.handle):
            raise ValueError(f"Target '{node.name}' ({node.role}) is no longer present.")
        current_name = await node.handle.evaluate("""el => el.getAttribute('aria-label') ||
            Array.from(el.labels || []).map(x => x.innerText).join(' ') || el.innerText || el.getAttribute('placeholder') || ''""")
        if (str(current_name or "").strip() or node.role)[:80] != node.name:
            raise ValueError("Observed browser target label changed; re-observe.")
        return node.handle

    async def execute_action(
        self,
        *,
        run_id: str,
        revision: int,
        action_id: str,
        frame_id: str,
        op: str,
        target_id: str | None = None,
        value: str | None = None,
        state: str | None = None,
        x: int | None = None,
        y: int | None = None,
        timeout_ms: int = 3500,
    ) -> dict[str, Any]:
        """Execute one page-local action with virtual cursor telemetry and zero host OS calls."""
        if self.is_paused:
            return {"status": "rejected", "error": "Agent Browser is paused or under human takeover."}

        if op == "navigate" and value:
            res = await self.navigate(value)
            return {"status": "issued", "op": "navigate", **res}

        if op == "click_xy" and x is not None and y is not None:
            self._emit_cursor(run_id=run_id, revision=revision, action_id=action_id, x=x, y=y, phase="targeting")
            await self._page.mouse.move(x, y)
            self._emit_cursor(run_id=run_id, revision=revision, action_id=action_id, x=x, y=y, phase="pressed", buttons=("left",))
            await self._page.mouse.down(button="left")
            self._held_buttons.append("left")
            try:
                await asyncio.sleep(0.015)
            finally:
                await self._page.mouse.up(button="left")
                if "left" in self._held_buttons:
                    self._held_buttons.remove("left")
            self._emit_cursor(run_id=run_id, revision=revision, action_id=action_id, x=x, y=y, phase="released")
            return {"status": "issued", "op": "click_xy", "x": x, "y": y}

        if op == "press_key":
            key_name = (value or "Enter").strip()
            await self._page.keyboard.press(key_name)
            return {"status": "issued", "op": "press_key", "key": key_name}

        if op == "scroll":
            dy = 520
            if value:
                low_v = str(value).strip().lower()
                if low_v == "up":
                    dy = -520
                else:
                    try:
                        dy = int(low_v)
                    except ValueError:
                        dy = 520
            await self._page.mouse.wheel(0, dy)
            return {"status": "issued", "op": "scroll", "delta_y": dy}

        if not target_id:
            raise ValueError(f"Operation '{op}' requires a valid target_id.")

        node = self._resolve_node(frame_id, target_id)
        cx = node.x + node.width // 2
        cy = node.y + node.height // 2
        loc = await self._locate_unique(node)

        if op == "click":
            self._emit_cursor(run_id=run_id, revision=revision, action_id=action_id, x=cx, y=cy, phase="targeting")
            self._emit_cursor(run_id=run_id, revision=revision, action_id=action_id, x=cx, y=cy, phase="pressed", buttons=("left",))
            try:
                await loc.click(timeout=timeout_ms)
            except Exception as exc:
                return {"status": "uncertain", "op": "click", "error": str(exc), "target_id": target_id}
            self._emit_cursor(run_id=run_id, revision=revision, action_id=action_id, x=cx, y=cy, phase="released")
            return {"status": "issued", "op": "click", "target_id": target_id, "x": cx, "y": cy}

        if op == "focus":
            self._emit_cursor(
                run_id=run_id, revision=revision, action_id=action_id, x=cx, y=cy, phase="targeting", semantic_label="Selected by control"
            )
            await loc.focus(timeout=timeout_ms)
            return {"status": "issued", "op": "focus", "target_id": target_id, "x": cx, "y": cy}

        if op == "fill":
            if value is None:
                raise ValueError("fill requires value.")
            self._emit_cursor(
                run_id=run_id, revision=revision, action_id=action_id, x=cx, y=cy, phase="targeting", semantic_label="Selected by control"
            )
            try:
                await loc.fill(value, timeout=timeout_ms)
                readback = await loc.input_value(timeout=timeout_ms)
            except Exception as exc:
                return {"status": "uncertain", "op": "fill", "error": str(exc), "target_id": target_id}
            return {
                "status": "verified" if readback == value else "issued",
                "op": "fill",
                "target_id": target_id,
                "readback_match": readback == value,
                "x": cx,
                "y": cy,
            }

        if op == "select":
            self._emit_cursor(
                run_id=run_id, revision=revision, action_id=action_id, x=cx, y=cy, phase="targeting", semantic_label="Selected by control"
            )
            try:
                await loc.click(timeout=timeout_ms)
            except Exception as exc:
                return {"status": "uncertain", "op": "select", "error": str(exc), "target_id": target_id}
            return {"status": "issued", "op": "select", "target_id": target_id, "x": cx, "y": cy}

        if op == "wait_for":
            desired = (state or "visible").lower()
            if desired == "visible":
                await loc.wait_for_element_state("visible", timeout=timeout_ms)
                return {"status": "verified", "op": "wait_for", "state": "visible"}
            if desired == "hidden":
                await loc.wait_for_element_state("hidden", timeout=timeout_ms)
                return {"status": "verified", "op": "wait_for", "state": "hidden"}
            if desired == "selected":
                deadline = time.monotonic() + (timeout_ms / 1000.0)
                while time.monotonic() < deadline:
                    aria_sel = await loc.get_attribute("aria-selected")
                    aria_chk = await loc.get_attribute("aria-checked")
                    aria_prs = await loc.get_attribute("aria-pressed")
                    if any(v and v.lower() == "true" for v in (aria_sel, aria_chk, aria_prs)):
                        return {"status": "verified", "op": "wait_for", "state": "selected"}
                    await asyncio.sleep(0.05)
                raise TimeoutError(f"Target '{node.name}' did not reach selected state within {timeout_ms}ms.")

        raise ValueError(f"Unsupported Agent Browser operation '{op}'.")

    async def draw_polylines_css(
        self,
        *,
        run_id: str,
        revision: int,
        action_id: str,
        polylines: list[list[tuple[int, int]]],
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Draw verified vector polylines directly onto a page canvas via `page.mouse` (zero host input)."""
        if self.is_paused:
            return {"status": "rejected", "issued_points": 0, "error": "Surface is paused."}
        issued = 0
        for poly in polylines:
            if not poly:
                continue
            if cancel_event and cancel_event.is_set():
                return {"status": "cancelled", "issued_points": issued}
            sx, sy = poly[0]
            self._emit_cursor(run_id=run_id, revision=revision, action_id=action_id, x=sx, y=sy, phase="targeting")
            await self._page.mouse.move(sx, sy)
            await self._page.mouse.down(button="left")
            self._held_buttons.append("left")
            self._emit_cursor(run_id=run_id, revision=revision, action_id=action_id, x=sx, y=sy, phase="dragging", buttons=("left",))
            issued += 1
            try:
                for idx, (px, py) in enumerate(poly[1:]):
                    if cancel_event and cancel_event.is_set():
                        return {"status": "cancelled", "issued_points": issued}
                    await self._page.mouse.move(px, py)
                    issued += 1
                    if idx % 4 == 0:
                        self._emit_cursor(
                            run_id=run_id, revision=revision, action_id=action_id, x=px, y=py, phase="dragging", buttons=("left",)
                        )
            finally:
                await self._page.mouse.up(button="left")
                if "left" in self._held_buttons:
                    self._held_buttons.remove("left")
                lx, ly = poly[-1]
                self._emit_cursor(run_id=run_id, revision=revision, action_id=action_id, x=lx, y=ly, phase="released")
        return {"status": "issued", "issued_points": issued}

    async def pause(self, *, run_id: str, revision: int) -> dict[str, Any]:
        self._paused = True
        await self.release_held_buttons()
        self._emit_cursor(run_id=run_id, revision=revision, action_id=None, x=0, y=0, phase="paused")
        return {"paused": True, "epoch": self._epoch}

    async def resume(self) -> dict[str, Any]:
        self._paused = False
        self._human_takeover = False
        self._epoch += 1
        self._nodes_by_frame.clear()
        return {"paused": False, "epoch": self._epoch}

    async def take_over(self, *, run_id: str, revision: int) -> dict[str, Any]:
        self._human_takeover = True
        self._paused = True
        await self.release_held_buttons()
        self._epoch += 1
        self._nodes_by_frame.clear()
        self._emit_cursor(run_id=run_id, revision=revision, action_id=None, x=0, y=0, phase="hidden")
        return {"takeover": True, "epoch": self._epoch}

    async def return_control(self) -> dict[str, Any]:
        self._human_takeover = False
        self._paused = False
        self._epoch += 1
        self._nodes_by_frame.clear()
        return {"takeover": False, "epoch": self._epoch}

    async def release_held_buttons(self) -> int:
        released = 0
        if self._page is not None:
            for btn in list(reversed(self._held_buttons)):
                try:
                    await self._page.mouse.up(button=btn)
                    released += 1
                except Exception:
                    pass
        self._held_buttons.clear()
        return released

    async def close(self) -> None:
        await self.release_held_buttons()
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
            self._context = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None
        self._page = None
        self._started = False
        if self._temp_dir is not None:
            try:
                self._temp_dir.cleanup()
            except Exception:
                pass
            self._temp_dir = None
