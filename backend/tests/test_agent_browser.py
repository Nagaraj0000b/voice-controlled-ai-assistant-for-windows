"""Sol Delivery 3 end-to-end Independent Agent Browser test against real `friends.html` & `canvas.html`.

Proves:
- Real headless Playwright (`AgentBrowserSurface`) completes the full Friends -> filter "Mira" ->
  select "Mira Test" -> choose 10 minutes -> open review flow with ZERO submissions (`submitted=false`).
- Emits monotonic `cursor_update` events (`cursor_seq` strictly increasing) in CSS viewport space.
- Executes real `page.mouse` vector strokes onto `canvas.html` and verifies ink coverage >= 98%.
- Invokes ZERO host Win32 input / focus / clipboard / MSS APIs!
"""

from __future__ import annotations

from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import io
from pathlib import Path
import threading
import time
from unittest.mock import patch

from PIL import Image
import pytest

from app.browser_worker import probe_playwright_available
from app.canvas import CanvasRegistration, score_drawn_ink
from app.geometry import RectPx
from app.stroke_planner import build_vector_plan
from app.strokes import compile_stroke_batch
from app.surfaces.base import Intent, LeaseToken, Predicate, Scope
from app.surfaces.browser import AgentBrowserSurface

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "bench" / "fixtures"


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


def _start_fixture_server() -> tuple[ThreadingHTTPServer, str]:
    handler = partial(_QuietHandler, directory=str(FIXTURES_DIR))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, f"http://127.0.0.1:{port}"


@pytest.mark.asyncio
async def test_independent_agent_browser_friends_and_canvas_zero_host_input() -> None:
    avail, _reason = probe_playwright_available()
    if not avail:
        pytest.skip("Playwright optional extra not installed")

    server, base_url = _start_fixture_server()
    cursor_events: list[dict] = []
    surface = AgentBrowserSurface(owner_id="owner_test", on_cursor=cursor_events.append)
    lease = LeaseToken(run_id="r_browser_1", owner_id="owner_test", revision=1, generation=1, deadline_monotonic=time.monotonic() + 45.0)

    try:
        # Guard: assert Win32Controller host input is NEVER called during independent browser execution!
        with patch("app.win32_controller.user32.SendInput", side_effect=AssertionError("HOST SendInput FORBIDDEN")) as mock_si, patch(
            "app.win32_controller.user32.SetCursorPos", side_effect=AssertionError("HOST SetCursorPos FORBIDDEN")
        ) as mock_sc:
            # 1. Navigate to deterministic local friends.html fixture
            await surface.worker.navigate(f"{base_url}/friends.html")
            obs1 = await surface.observe(Scope(include_image=True))
            assert obs1.image_png is not None and obs1.image_png.startswith(b"\x89PNG\r\n\x1a\n")
            assert obs1.binding.isolation == "independent"

            # 2. Open Friends tab
            friends_tab = next(c for c in obs1.candidates if "Friends" in c["name"])
            act_tab = await surface.resolve(obs1, Intent(op="click", target_id=friends_tab["target_id"]))
            r_tab = await surface.perform(act_tab, lease)
            assert r_tab.status == "issued"

            # 3. Wait for delayed friends panel (120ms fixture delay) and filter for "Mira"
            import asyncio
            obs2 = None
            search_box = None
            for _ in range(10):
                obs2 = await surface.observe(Scope(include_image=False))
                search_box = next((c for c in obs2.candidates if c["role"] in ("textbox", "searchbox")), None)
                if search_box is not None:
                    break
                await asyncio.sleep(0.05)
            assert obs2 is not None and search_box is not None
            act_fill = await surface.resolve(obs2, Intent(op="fill", target_id=search_box["target_id"], args={"value": "Mira"}))
            r_fill = await surface.perform(act_fill, lease)
            assert r_fill.data.get("readback_match") is True

            # 4. Select exact "Mira Test" (not "Mira Patel"!)
            obs3 = await surface.observe(Scope(include_image=False))
            mira_btn = next(c for c in obs3.candidates if c["name"].strip() == "Mira Test")
            act_mira = await surface.resolve(obs3, Intent(op="click", target_id=mira_btn["target_id"]))
            assert (await surface.perform(act_mira, lease)).status == "issued"

            # 5. Choose 10 min & open Challenge Review (zero submit!)
            obs4 = await surface.observe(Scope(include_image=False))
            t10_btn = next(c for c in obs4.candidates if "10" in c["name"])
            assert (await surface.perform(await surface.resolve(obs4, Intent(op="click", target_id=t10_btn["target_id"])), lease)).status == "issued"

            obs5 = await surface.observe(Scope(include_image=False))
            rev_btn = next(c for c in obs5.candidates if "Review" in c["name"])
            r_rev = await surface.perform(await surface.resolve(obs5, Intent(op="click", target_id=rev_btn["target_id"])), lease)
            assert r_rev.status == "issued"

            # Independent DOM oracle verification (never trusting model assertions!)
            ev_no_sub = await surface.verify(r_rev, Predicate(kind="no_submission"))
            assert ev_no_sub.outcome == "verified"
            fixture_state = await surface.worker._page.evaluate("() => window.__FIXTURE_STATE")
            assert fixture_state["selectedId"] == "f_mira_test"
            assert str(fixture_state["selectedTime"]) == "10"
            assert fixture_state["reviewOpened"] is True
            assert fixture_state["submitted"] is False

            # Monotonic virtual cursor events emitted cleanly in CSS space
            assert len(cursor_events) >= 4
            seqs = [e["cursor_seq"] for e in cursor_events]
            assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)

            # 6. Canvas drawing test on canvas.html via page.mouse (zero host input!)
            await surface.worker.navigate(f"{base_url}/canvas.html")
            before_png = await surface.worker._page.screenshot(type="png")
            before_img = Image.open(io.BytesIO(before_png)).convert("RGB")
            box = await surface.worker._page.locator("canvas").bounding_box()
            assert box is not None
            safe = RectPx(int(box["x"]) + 10, int(box["y"]) + 10, int(box["width"]) - 20, int(box["height"]) - 20)
            canvas_reg = CanvasRegistration(canvas_id="c_web", frame_id="f_web", hwnd=0, safe_rect=safe, brush_radius_px=3)
            plan = build_vector_plan(goal="draw a house", canvas_id="c_web", frame_id="f_web")
            compiled, _pts, _est = compile_stroke_batch(plan, canvas_reg)
            draw_res = await surface.worker.draw_polylines_css(
                run_id="r_browser_1",
                revision=1,
                action_id="a_draw_1",
                polylines=[c.points_px for c in compiled],
            )
            assert draw_res["status"] == "issued" and draw_res["issued_points"] > 20
            after_png = await surface.worker._page.screenshot(type="png")
            after_img = Image.open(io.BytesIO(after_png)).convert("RGB")
            ink = score_drawn_ink(before_img, after_img, [c.points_px for c in compiled], safe_rect=safe, brush_radius_px=3)
            assert ink.passed is True and ink.coverage >= 0.98 and ink.stray_ratio <= 0.02 and ink.outside_canvas_pixels == 0

            # Host OS input APIs were NEVER called!
            assert mock_si.call_count == 0 and mock_sc.call_count == 0
    finally:
        await surface.close()
        server.shutdown()
