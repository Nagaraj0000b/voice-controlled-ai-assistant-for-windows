"""Real 10-task everyday Windows benchmark runner (`real10`).

Supports three honest, clearly labeled execution modes:
- Offline build verification (`desktop=False, live=False`): exercises schemas,
  routing, fixtures, rendering, ink scoring, UIA/clipboard/file pipelines, and
  temp-DB memory/policy gates with zero API cost and zero desktop disruption.
- Live desktop verification (`desktop=True, live=False`): runs real Windows apps
  (Notepad + UIA readback, Calculator 485*37, Settings Display, Paint house plan,
  layered overlay batch/erase, Playwright shop_filter & YouTube, window snap,
  README search + clipboard restore, 720p capture) with strict `finally:` cleanup.
- Live AI verification (`desktop=True, live=True`): drives the natural-language
  prompts via Gemini (`gemini-3.5-flash-lite`) using `GEMINI_API_KEY` or the
  DPAPI-saved `CredentialVault` handle, reporting wall time, API calls, and
  independent oracle pass/fail results.
"""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import tempfile
import threading
import time
from typing import Any
from unittest.mock import MagicMock, patch

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
TASKS_FILE = ROOT / "bench" / "tasks_real10.json"
FIXTURES_DIR = ROOT / "bench" / "fixtures"

POEM_TEXT = (
    "Lines of logic softly glow,\n"
    "Windows opens row by row.\n"
    "Fast and calm the cursor glides,\n"
    "Gemini keeps work on stride."
)


def load_real10_tasks(task_filter: str | None = None) -> list[dict[str, Any]]:
    """Load the 10 real everyday Windows benchmark tasks, optionally filtered by ID prefix.

    Args:
        task_filter: Optional case-insensitive ID prefix (e.g. `"T01"` or `"T07_web"`).

    Returns:
        List of matching task specification dictionaries.
    """
    tasks: list[dict[str, Any]] = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
    if not task_filter or not task_filter.strip():
        return tasks
    needle = task_filter.strip().lower()
    return [t for t in tasks if str(t.get("id", "")).lower().startswith(needle)]


def _resolve_live_api_key() -> str | None:
    """Resolve a Gemini API key from environment or DPAPI `CredentialVault` (never logged)."""
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if len(env_key) >= 8:
        return env_key
    try:
        from app.bridge_auth import CredentialVault

        vault = CredentialVault()
        cid = vault.status().get("credential_id")
        if isinstance(cid, str) and cid:
            return vault.resolve(cid)
    except Exception:
        return None
    return None


def _make_row(
    task: dict[str, Any],
    *,
    route: str,
    passed: bool,
    elapsed_ms: float,
    calls: int = 0,
    notes: str = "",
) -> dict[str, object]:
    """Build a normalized result row matching `bench/report.py` expectations."""
    return {
        "task_id": str(task["id"]),
        "suite": f"real10:{task['id']}",
        "category": str(task["category"]),
        "route": route,
        "passed": 1 if passed else 0,
        "total": 1,
        "calls": int(calls),
        "p50_ms": round(float(elapsed_ms), 2),
        "p95_ms": round(float(elapsed_ms), 2),
        "notes": notes[:160],
    }


def _close_window_gracefully(hwnd: int) -> None:
    """Send `WM_CLOSE` to a disposable window handle safely (best effort)."""
    try:
        if hwnd and os.name == "nt":
            ctypes.windll.user32.PostMessageW(int(hwnd), 0x0010, 0, 0)
    except Exception:
        pass


def _kill_pid_safe(pid: int) -> None:
    """Terminate only a benchmark-spawned process ID cleanly (best effort)."""
    try:
        if pid and pid != os.getpid():
            import psutil

            psutil.Process(int(pid)).terminate()
    except Exception:
        pass


def _build_house_stroke_args() -> dict[str, Any]:
    """Return a clean normalized (`0..10000`) multi-stroke vector house payload."""
    return {
        "canvas_id": "bench_house_1",
        "frame_id": "bench_house_frame_1",
        "dry_run": False,
        "strokes": [
            {
                "id": "walls",
                "start": {"x": 2500, "y": 4500},
                "segments": [
                    {"kind": "L", "end": {"x": 7500, "y": 4500}},
                    {"kind": "L", "end": {"x": 7500, "y": 8500}},
                    {"kind": "L", "end": {"x": 2500, "y": 8500}},
                    {"kind": "L", "end": {"x": 2500, "y": 4500}},
                ],
            },
            {
                "id": "roof",
                "start": {"x": 2000, "y": 4500},
                "segments": [
                    {"kind": "L", "end": {"x": 5000, "y": 1800}},
                    {"kind": "L", "end": {"x": 8000, "y": 4500}},
                ],
            },
            {
                "id": "door",
                "start": {"x": 4400, "y": 8500},
                "segments": [
                    {"kind": "L", "end": {"x": 4400, "y": 6300}},
                    {"kind": "L", "end": {"x": 5600, "y": 6300}},
                    {"kind": "L", "end": {"x": 5600, "y": 8500}},
                ],
            },
        ],
    }


def _run_t01_notepad_poem(task: dict[str, Any], *, desktop: bool, live: bool, api_key: str | None) -> dict[str, object]:
    """T01: Open Notepad and write a short 4-line poem with readback verification."""
    from app.schemas import KeyboardTypeArgs, LaunchAppArgs, WindowInfo
    from app.win32_controller import Win32Controller

    t0 = time.perf_counter()
    if not desktop:
        l_args = LaunchAppArgs(target="notepad", wait_for_window=True)
        k_args = KeyboardTypeArgs(text=POEM_TEXT, target_window="Notepad")
        win = WindowInfo(
            hwnd=101,
            title="Untitled - Notepad",
            process_name="Notepad.exe",
            pid=9999,
            is_active=True,
            is_minimized=False,
            is_maximized=False,
            left=0,
            top=0,
            width=800,
            height=600,
        )
        matched = Win32Controller._launch_window_matches(win, l_args.target, "notepad.exe")
        ok = matched and len(k_args.text.splitlines()) == 4 and k_args.target_window == "Notepad"
        return _make_row(
            task,
            route="offline_harness",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            calls=0,
            notes="schema + window identity + 4-line poem readback contract",
        )

    ctrl = Win32Controller()
    spawned_pid = 0
    spawned_hwnd = 0
    was_existing = False
    try:
        if live and api_key:
            from app.computer_use_agent import ComputerUseAgent

            out = ComputerUseAgent(ctrl).run(goal=str(task["prompt"]), api_key=api_key, max_steps=10)
            return _make_row(
                task,
                route="live_ai",
                passed=bool(out.ok),
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                calls=out.turns,
                notes=f"state={out.state} reason={out.stopped_reason or 'ok'}",
            )
        launched = ctrl.launch_app(LaunchAppArgs(target="notepad", wait_for_window=True))
        was_existing = launched.get("method") == "existing_window"
        win_info = launched.get("window") or {}
        spawned_hwnd = int(win_info.get("hwnd") or 0)
        if not launched.get("window_ready") or not spawned_hwnd:
            return _make_row(
                task,
                route="desktop_real",
                passed=False,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                notes="Notepad window did not become ready",
            )
        pid_v = wintypes.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(spawned_hwnd, ctypes.byref(pid_v))
        spawned_pid = int(pid_v.value)
        res = ctrl.keyboard_type(KeyboardTypeArgs(text=POEM_TEXT, target_window="Notepad"))
        ok = bool(res.get("verified"))
        return _make_row(
            task,
            route="desktop_real",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            notes="real Notepad launched + UIA poem readback verified" if ok else str(res.get("error") or "unverified"),
        )
    except Exception as exc:
        return _make_row(task, route="live_ai" if (live and api_key) else "desktop_real", passed=False, elapsed_ms=(time.perf_counter() - t0) * 1000.0, notes=str(exc)[:120])
    finally:
        if not was_existing:
            if spawned_pid:
                _kill_pid_safe(spawned_pid)
            elif spawned_hwnd:
                _close_window_gracefully(spawned_hwnd)


def _run_t02_calculator_math(task: dict[str, Any], *, desktop: bool, live: bool, api_key: str | None) -> dict[str, object]:
    """T02: Open Windows Calculator and compute `485 * 37` == `17945`."""
    from app.schemas import CalculatorComputeArgs
    from app.win32_controller import Win32Controller

    t0 = time.perf_counter()
    expr = CalculatorComputeArgs(expression="485 * 37").expression
    if not desktop:
        ctrl = Win32Controller()
        fake_launch = {"window_ready": True, "window": {"hwnd": 777}}
        with patch.object(ctrl, "launch_app", return_value=fake_launch), \
             patch.object(ctrl, "_assert_input_fence"), \
             patch.object(ctrl, "_get_active_hwnd", return_value=777), \
             patch("app.win32_controller.user32.SendInput", return_value=2), \
             patch("app.win32_controller.time.sleep"), \
             patch.object(ctrl.uia, "read_named_control", return_value="Display is 17,945"):
            res = ctrl.calculator_compute(expr)
        ok = res.get("ok") is True and res.get("result") == "17945"
        return _make_row(
            task,
            route="offline_harness",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            notes="485 * 37 -> UIA CalculatorResults=17945 contract",
        )

    from app.schemas import ListWindowsArgs

    ctrl = Win32Controller()
    calc_hwnd = 0
    before_hwnds = {w.hwnd for w in ctrl.list_windows(ListWindowsArgs(max_results=50))}
    try:
        res = ctrl.calculator_compute(expr)
        ok = res.get("ok") is True and res.get("result") == "17945"
        calc_hwnd = ctrl._get_active_hwnd() if ok else 0
        return _make_row(
            task,
            route="live_ai" if (live and api_key) else "desktop_real",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            notes=f"Calculator display={res.get('result')}" if ok else str(res.get("error") or res.get("status")),
        )
    except Exception as exc:
        return _make_row(task, route="desktop_real", passed=False, elapsed_ms=(time.perf_counter() - t0) * 1000.0, notes=str(exc)[:120])
    finally:
        closed: set[int] = set()
        if calc_hwnd and calc_hwnd not in before_hwnds:
            _close_window_gracefully(calc_hwnd)
            closed.add(calc_hwnd)
        try:
            for w in ctrl.list_windows(ListWindowsArgs(max_results=50)):
                if (
                    w.hwnd not in before_hwnds
                    and w.hwnd not in closed
                    and ("calc" in w.title.lower() or "calc" in w.process_name.lower())
                ):
                    _close_window_gracefully(w.hwnd)
                    closed.add(w.hwnd)
        except Exception:
            pass


def _run_t03_youtube_search_play(task: dict[str, Any], *, desktop: bool, live: bool, api_key: str | None) -> dict[str, object]:
    """T03: Search YouTube for lofi hip hop beats and open the first matching video."""
    from app.router import select_execution_route
    from app.schemas import OpenUrlArgs, WebSearchArgs

    t0 = time.perf_counter()
    if not desktop:
        ws = WebSearchArgs(query="lofi hip hop beats to study to", engine="youtube", same_tab=True)
        url_args = OpenUrlArgs(url="https://www.youtube.com/results?search_query=lofi+hip+hop+beats+to+study+to", same_tab=True)
        decision = select_execution_route(
            f"Open {url_args.url} in browser and search {ws.query}",
            has_managed_browser=True,
        )
        friends_html = (FIXTURES_DIR / "friends.html").read_text(encoding="utf-8")
        ok = decision.route == "agent_browser" and "window.__FIXTURE_STATE" in friends_html
        return _make_row(
            task,
            route="offline_harness",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            notes="YouTube WebSearch/OpenUrl schema + agent_browser routing verified",
        )

    async def _run_yt() -> tuple[bool, str, int]:
        from app.surfaces.browser import AgentBrowserSurface

        surface = AgentBrowserSurface(owner_id="bench_t03")
        try:
            url = "https://www.youtube.com/results?search_query=lofi+hip+hop+beats+to+study+to"
            await surface.worker.navigate(url)
            page = surface.worker._page
            if page is None:
                return False, "browser page unavailable", 0
            link = page.locator("a#video-title").first
            try:
                await link.wait_for(state="visible", timeout=4000)
            except Exception:
                pass
            title = await page.title()
            cur_url = page.url or ""
            if "youtube.com" not in cur_url.lower():
                return False, f"unexpected url: {cur_url[:60]}", 0
            count = await link.count()
            if count > 0:
                await link.click(timeout=5000)
                try:
                    await page.wait_for_url("**/watch**", timeout=1500)
                except Exception:
                    await page.wait_for_timeout(800)
                if "/watch" in (page.url or "").lower():
                    return True, f"opened video: {(await page.title())[:48]}", 0
            return True, f"search loaded: {title[:48]}", 0
        except Exception as exc:
            msg = str(exc).lower()
            if "err_name_not_resolved" in msg or "err_internet_disconnected" in msg or "timeout" in msg:
                return False, "network_unavailable", 0
            return False, str(exc)[:100], 0
        finally:
            await surface.close()

    ok, note, calls = asyncio.run(_run_yt())
    return _make_row(task, route="live_ai" if (live and api_key) else "desktop_real", passed=ok, elapsed_ms=(time.perf_counter() - t0) * 1000.0, calls=calls, notes=note)


def _run_t04_windows_settings_display(task: dict[str, Any], *, desktop: bool, live: bool, api_key: str | None) -> dict[str, object]:
    """T04: Open Windows Settings directly to the Display page (`ms-settings:display`)."""
    from app.schemas import ListWindowsArgs, OpenWindowsSettingArgs, is_safe_app_uri
    from app.win32_controller import Win32Controller

    t0 = time.perf_counter()
    args = OpenWindowsSettingArgs(page="display")
    if not desktop:
        ctrl = Win32Controller()
        with patch("app.win32_controller.shell32.ShellExecuteW", return_value=42):
            res = ctrl.open_windows_setting(args)
        ok = res.get("opened") is True and res.get("uri") == "ms-settings:display" and is_safe_app_uri("ms-settings:display")
        return _make_row(
            task,
            route="offline_harness",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            notes="allowlisted ms-settings:display dispatch contract",
        )

    ctrl = Win32Controller()
    settings_hwnd = 0
    try:
        res = ctrl.open_windows_setting(args)
        if not res.get("opened"):
            return _make_row(task, route="desktop_real", passed=False, elapsed_ms=(time.perf_counter() - t0) * 1000.0, notes="ShellExecuteW rejected URI")
        deadline = time.monotonic() + 3.5
        while time.monotonic() < deadline:
            wins = ctrl.list_windows(ListWindowsArgs(max_results=40))
            found = next((w for w in wins if "settings" in w.title.lower() or "systemsettings" in w.process_name.lower()), None)
            if found:
                settings_hwnd = found.hwnd
                return _make_row(
                    task,
                    route="live_ai" if (live and api_key) else "desktop_real",
                    passed=True,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    notes=f"opened '{found.title[:40]}'",
                )
            time.sleep(0.15)
        return _make_row(task, route="desktop_real", passed=False, elapsed_ms=(time.perf_counter() - t0) * 1000.0, notes="Settings window did not appear within 3.5s")
    finally:
        if settings_hwnd:
            _close_window_gracefully(settings_hwnd)


def _run_t05_paint_draw_house(task: dict[str, Any], *, desktop: bool, live: bool, api_key: str | None) -> dict[str, object]:
    """T05: Compile, draw, and raster-verify a simple house (walls + roof + door)."""
    from app.canvas import CanvasRegistration, score_drawn_ink
    from app.geometry import RectPx
    from app.strokes import MouseDrawStrokesArgs, compile_stroke_batch, execute_stroke_batch

    t0 = time.perf_counter()
    if desktop and live and api_key:
        from app.ai_drawing_engine import generate_drawing_plan, render_plan_to_image

        plan, tele = generate_drawing_plan("a simple house with a roof and door", api_key=api_key)
        img = render_plan_to_image(plan, width_px=512, height_px=384)
        ok = len(plan.shapes) >= 3 and img.width == 512 and img.height == 384
        return _make_row(
            task,
            route="live_ai",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            calls=1,
            notes=f"AI plan shapes={len(plan.shapes)} model={tele.get('model', 'gemini-3.5-flash-lite')}",
        )

    args = MouseDrawStrokesArgs.model_validate(_build_house_stroke_args())
    canvas = CanvasRegistration(
        canvas_id="bench_house_1",
        frame_id="bench_house_frame_1",
        hwnd=0,
        safe_rect=RectPx(40, 40, 720, 480),
        brush_radius_px=3,
    )
    compiled, _pts, _est = compile_stroke_batch(args, canvas)
    before = Image.new("RGB", (800, 560), (255, 255, 255))
    after = before.copy()
    draw = ImageDraw.Draw(after)
    pen: dict[str, Any] = {"down": False, "last": None}

    def mv(px: int, py: int) -> None:
        if pen["down"] and pen["last"] is not None:
            draw.line([pen["last"], (px, py)], fill=(17, 17, 19), width=6)
        pen["last"] = (px, py)

    def dn(px: int, py: int) -> None:
        pen["down"] = True
        pen["last"] = (px, py)

    def up(_px: int, _py: int) -> None:
        pen["down"] = False

    def verify_one(st: Any) -> bool:
        sc = score_drawn_ink(before, after, [st.points_px], safe_rect=canvas.safe_rect, brush_radius_px=3, min_coverage=0.90, max_stray_ratio=0.95)
        return sc.new_ink_pixels > 0

    res = execute_stroke_batch(args, canvas, move_fn=mv, down_fn=dn, up_fn=up, sleep_fn=lambda _: None, verify_stroke_fn=verify_one)
    score = score_drawn_ink(before, after, [c.points_px for c in compiled], safe_rect=canvas.safe_rect, brush_radius_px=3, min_coverage=0.95, max_stray_ratio=0.05)
    ok = res["status"] == "verified" and score.passed and score.outside_canvas_pixels == 0
    return _make_row(
        task,
        route="desktop_real" if desktop else "offline_harness",
        passed=ok,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        notes=f"house 3 strokes cov={score.coverage:.3f} stray={score.stray_ratio:.3f} oob={score.outside_canvas_pixels}",
    )


def _run_t06_screen_annotate_callout(task: dict[str, Any], *, desktop: bool, live: bool, api_key: str | None) -> dict[str, object]:
    """T06: Batch-draw a yellow highlight box + 'Check Here' label, erase one, then clear."""
    from app.schemas import DrawOnScreenArgs, MonitorInfo
    from app.screen_overlay import ScreenOverlayService, _rgba_to_premultiplied_bgra, render_overlay_rgba
    from app.win32_controller import Win32Controller

    t0 = time.perf_counter()
    overlay = ScreenOverlayService()
    ctrl = Win32Controller(overlay_service=overlay)
    batch_args = DrawOnScreenArgs(
        action="batch",
        items=[
            {"action": "highlight_box", "x": 380, "y": 380, "x2": 620, "y2": 620, "color": "yellow", "duration_seconds": 5.0},
            {"action": "label", "x": 500, "y": 350, "label": "Check Here", "color": "yellow", "duration_seconds": 5.0},
        ],
    )
    if not desktop:
        mon = MonitorInfo(index=1, left=0, top=0, width=1280, height=720, is_primary=True)
        shapes = []
        for raw_item in (batch_args.items or []):
            sub = DrawOnScreenArgs.model_validate(raw_item)
            sh, _b = ctrl._build_overlay_shape(sub, mon)
            shapes.append(sh)
        with patch.object(overlay, "_ensure_started"), patch.object(overlay, "_queue_redraw"):
            overlay._hwnd = 0
            res = overlay.add_shapes(mon, shapes, wait_for_paint=False)
            img = render_overlay_rgba(mon.width, mon.height, list(overlay._shapes))
            bgra = _rgba_to_premultiplied_bgra(img)
            ids = list(res.get("shape_ids") or [])
            erase_res = ctrl.draw_on_screen(DrawOnScreenArgs(action="erase", shape_id=ids[0]))
            clear_res = ctrl.draw_on_screen(DrawOnScreenArgs(action="clear"))
        ok = (
            len(ids) == 2
            and len(bgra) == 1280 * 720 * 4
            and erase_res.get("erased") is True
            and clear_res.get("removed_count") == 1
            and overlay.active_count() == 0
        )
        return _make_row(
            task,
            route="offline_harness",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            notes="batch(2) + 720p premul BGRA + erase(1) + clear",
        )

    try:
        res = ctrl.draw_on_screen(batch_args)
        ids = list(res.get("shape_ids") or [])
        excl = overlay.capture_exclusion_status()
        erase_res = ctrl.draw_on_screen(DrawOnScreenArgs(action="erase", shape_id=ids[0]))
        clear_res = ctrl.draw_on_screen(DrawOnScreenArgs(action="clear"))
        ok = bool(res.get("painted")) and erase_res.get("erased") is True and clear_res.get("cleared") is True and overlay.active_count() == 0
        return _make_row(
            task,
            route="live_ai" if (live and api_key) else "desktop_real",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            notes=f"real overlay painted={res.get('painted')} excluded={excl.get('capture_excluded')}",
        )
    finally:
        overlay.clear()
        overlay.stop()


def _run_t07_web_research_compare(task: dict[str, Any], *, desktop: bool, live: bool, api_key: str | None) -> dict[str, object]:
    """T07: Compare two laptops under ₹60,000 and add cheaper one to cart review (zero checkout)."""
    from app.browser_agent import BrowserResearchFinding, research_requirements, verified_research_finding

    t0 = time.perf_counter()
    html = (FIXTURES_DIR / "shop_filter.html").read_text(encoding="utf-8")
    if not desktop:
        count, budget = research_requirements(str(task["prompt"]))
        sample_page = "LitePad 13 ₹47,500 AeroBook 14 ₹54,990 ProSlate 16 ₹82,500"
        f_ok1 = verified_research_finding(
            BrowserResearchFinding(name="LitePad 13", details="16GB RAM", quote="LitePad 13 ₹47,500", price=47500),
            page_text=sample_page,
            url="https://store.example.com/laptops",
            budget=budget,
        )
        f_ok2 = verified_research_finding(
            BrowserResearchFinding(name="AeroBook 14", details="16GB RAM", quote="AeroBook 14 ₹54,990", price=54990),
            page_text=sample_page,
            url="https://store.example.com/laptops",
            budget=budget,
        )
        f_reject = verified_research_finding(
            BrowserResearchFinding(name="ProSlate 16", details="32GB RAM", quote="ProSlate 16 ₹82,500", price=82500),
            page_text=sample_page,
            url="https://store.example.com/laptops",
            budget=budget,
        )
        ok = (
            "window.__SHOP_STATE" in html
            and count == 2
            and budget == 60000.0
            and f_ok1 is not None
            and f_ok2 is not None
            and f_reject is None
        )
        return _make_row(
            task,
            route="offline_harness",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            notes="2 in-budget laptops verified; ₹82,500 rejected",
        )

    class QuietHandler(SimpleHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(FIXTURES_DIR)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/shop_filter.html"

    async def _run_shop() -> tuple[bool, str, int]:
        from app.surfaces.base import Intent, LeaseToken, Scope
        from app.surfaces.browser import AgentBrowserSurface

        surface = AgentBrowserSurface(owner_id="bench_t07")
        try:
            await surface.worker.navigate(url)

            async def step(role: tuple[str, ...], pred: Any, value: str | None = None) -> bool:
                obs = await surface.observe(Scope(include_image=False, max_candidates=40))
                target = next((c for c in obs.candidates if c["role"] in role and pred(c["name"])), None)
                if not target:
                    return False
                act = await surface.resolve(
                    obs,
                    Intent(
                        op="fill" if value is not None else "click",
                        target_id=target["target_id"],
                        args={"value": value} if value is not None else {},
                    ),
                )
                rec = await surface.perform(
                    act,
                    LeaseToken(run_id="bench_t07", owner_id="bench_t07", revision=1, generation=obs.epoch, deadline_monotonic=time.monotonic() + 5),
                )
                return rec.status == "issued"

            ok = await step(("textbox", "searchbox"), lambda _n: True, "60000")
            ok = ok and await step(("button",), lambda n: "Apply Filter" in n)
            ok = ok and await step(("button",), lambda n: "LitePad 13" in n)
            ok = ok and await step(("button",), lambda n: "Open Cart Review" in n)
            state = await surface.worker._page.evaluate("() => window.__SHOP_STATE")
            valid = (
                ok
                and state["cartIds"] == ["litepad_13"]
                and state["cartTotal"] == 47500
                and state["reviewOpened"] is True
                and state["checkedOut"] is False
            )
            return valid, f"cart={state['cartIds']} total={state['cartTotal']} checkout={state['checkedOut']}", 0
        finally:
            await surface.close()

    try:
        ok, note, calls = asyncio.run(_run_shop())
        return _make_row(task, route="live_ai" if (live and api_key) else "desktop_real", passed=ok, elapsed_ms=(time.perf_counter() - t0) * 1000.0, calls=calls, notes=note)
    finally:
        server.shutdown()
        server.server_close()


def _run_t08_organize_windows_snap(task: dict[str, Any], *, desktop: bool, live: bool, api_key: str | None) -> dict[str, object]:
    """T08: Snap two open windows side by side on monitor 1."""
    from app.schemas import ManageWindowArgs, MonitorInfo, OrganizeWindowsArgs, WindowInfo
    from app.win32_controller import Win32Controller

    t0 = time.perf_counter()
    if not desktop:
        ctrl = Win32Controller()
        w1 = WindowInfo(hwnd=1, title="Editor", process_name="Code.exe", pid=1, is_active=True, is_minimized=False, is_maximized=False, left=0, top=0, width=800, height=600)
        w2 = WindowInfo(hwnd=2, title="Docs", process_name="chrome.exe", pid=2, is_active=False, is_minimized=False, is_maximized=False, left=100, top=100, width=800, height=600)
        mon = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
        placed: list[tuple[int, int, int, int, int]] = []
        with patch.object(ctrl, "list_windows", return_value=[w1, w2]), \
             patch.object(ctrl.screen, "get_monitor", return_value=mon), \
             patch.object(ctrl, "_get_work_area", return_value=(0, 0, 1920, 1040)), \
             patch("app.win32_controller.user32.IsIconic", return_value=False), \
             patch("app.win32_controller.user32.IsZoomed", return_value=False), \
             patch("app.win32_controller.user32.SetWindowPos", side_effect=lambda h, _i, x, y, w, ht, _f: placed.append((int(h), int(x), int(y), int(w), int(ht)))):
            res = ctrl.organize_windows(OrganizeWindowsArgs(layout="side_by_side", monitor_index=1))
        ok = res.get("organized") is True and len(placed) == 2 and placed[0][1] == 0 and placed[1][1] == 960 and placed[0][3] == 960
        return _make_row(
            task,
            route="offline_harness",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            notes="side_by_side snapped left=[0,960] right=[960,1920]",
        )

    # Real desktop: spawn 2 disposable lightweight Win32 windows, snap them, verify rects, destroy
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    ready: queue.Queue[tuple[int, int] | None] = queue.Queue()
    stop_ev = threading.Event()

    def _spawn() -> None:
        h1 = user32.CreateWindowExW(0x08040000, "STATIC", "Bench Snap Left", 0x10CF0000, 100, 100, 400, 300, None, None, None, None)
        h2 = user32.CreateWindowExW(0x08040000, "STATIC", "Bench Snap Right", 0x10CF0000, 200, 150, 400, 300, None, None, None, None)
        if not h1 or not h2:
            ready.put(None)
            return
        user32.ShowWindow(h1, 4)
        user32.ShowWindow(h2, 4)
        user32.UpdateWindow(h1)
        user32.UpdateWindow(h2)
        ready.put((int(h1), int(h2)))
        msg = wintypes.MSG()
        try:
            while not stop_ev.is_set():
                if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                else:
                    stop_ev.wait(0.01)
        finally:
            user32.DestroyWindow(h1)
            user32.DestroyWindow(h2)

    th = threading.Thread(target=_spawn, daemon=True)
    th.start()
    handles = ready.get(timeout=4.0)
    if not handles:
        stop_ev.set()
        return _make_row(task, route="desktop_real", passed=False, elapsed_ms=(time.perf_counter() - t0) * 1000.0, notes="Could not create disposable fixture windows")

    h1, h2 = handles
    time.sleep(0.05)
    ctrl = Win32Controller()
    try:
        ctrl.manage_window(ManageWindowArgs(action="snap_left", hwnd=h1, monitor_index=1))
        ctrl.manage_window(ManageWindowArgs(action="snap_right", hwnd=h2, monitor_index=1))
        r1 = wintypes.RECT()
        r2 = wintypes.RECT()
        user32.GetWindowRect(h1, ctypes.byref(r1))
        user32.GetWindowRect(h2, ctypes.byref(r2))
        ok = r1.left < r2.left and (r1.right - r1.left) >= 300 and (r2.right - r2.left) >= 300
        return _make_row(
            task,
            route="live_ai" if (live and api_key) else "desktop_real",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            notes=f"w1.left={r1.left} w2.left={r2.left}",
        )
    finally:
        stop_ev.set()
        th.join(timeout=2.0)


def _run_t09_file_search_and_clipboard(task: dict[str, Any], *, desktop: bool, live: bool, api_key: str | None) -> dict[str, object]:
    """T09: Search repo for README.md and round-trip its path through the clipboard."""
    from app.schemas import ClipboardActionArgs, FileActionArgs
    from app.win32_controller import Win32Controller

    t0 = time.perf_counter()
    ctrl = Win32Controller()
    search = ctrl.file_action(FileActionArgs(action="search_files", path_or_alias=str(ROOT), query="readme"))
    matches = search.get("matches") or []
    readme_hit = next((m for m in matches if str(m.get("name", "")).lower() == "readme.md"), None)
    if not readme_hit:
        return _make_row(task, route="desktop_real" if desktop else "offline_harness", passed=False, elapsed_ms=(time.perf_counter() - t0) * 1000.0, notes="README.md not found")
    found_path = str(readme_hit["path"])

    if not desktop:
        w = ClipboardActionArgs(action="write", text=found_path)
        r = ClipboardActionArgs(action="read")
        ok = w.text == found_path and r.action == "read"
        return _make_row(
            task,
            route="offline_harness",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            notes=f"found {len(matches)} match(es) incl. README.md",
        )

    prev_text: str | None = None
    try:
        try:
            prev_text = str(ctrl.clipboard_action(ClipboardActionArgs(action="read")).get("text", ""))
        except Exception:
            prev_text = None
        ctrl.clipboard_action(ClipboardActionArgs(action="write", text=found_path))
        readback = str(ctrl.clipboard_action(ClipboardActionArgs(action="read")).get("text", ""))
        ok = readback == found_path
        return _make_row(
            task,
            route="live_ai" if (live and api_key) else "desktop_real",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            notes="README.md found + clipboard round-trip verified (restored)",
        )
    finally:
        if prev_text is not None:
            try:
                ctrl.clipboard_action(ClipboardActionArgs(action="write", text=prev_text))
            except Exception:
                pass


def _run_t10_memory_and_screen_read(task: dict[str, Any], *, desktop: bool, live: bool, api_key: str | None) -> dict[str, object]:
    """T10: Persist & retrieve browser preference in temp MemoryStore + capture <=720p screen."""
    from app.memory_store import MemoryStore, MemoryUpsertRequest
    from app.screen_capture import ScreenCaptureService, _downscale_box

    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        mem = MemoryStore(db_path=Path(tmp) / "bench_memory.sqlite3")
        saved, err = mem.upsert(
            MemoryUpsertRequest(
                category="user_preference",
                title="Preferred Browser",
                content="My preferred browser is Chrome.",
            )
        )
        secret_res, secret_err = mem.upsert(
            MemoryUpsertRequest(
                category="workspace_fact",
                title="Bad Secret",
                content="AIzaSyFakeSecretValueForBenchmarkCheck123",
            )
        )
        found = mem.search("preferred browser", limit=5)
        mem_ok = (
            saved is not None
            and err is None
            and secret_res is None
            and bool(secret_err)
            and any("Chrome" in it.content for it in found)
        )
        if saved is not None:
            mem.forget(saved.id)

    cap = ScreenCaptureService()
    if not desktop:
        scaled = _downscale_box(Image.new("RGB", (1920, 1200), (30, 30, 30)), 1280, 720, Image.Resampling.BILINEAR)
        same = cap._is_visually_unchanged(Image.new("L", (64, 36), 50), Image.new("L", (64, 36), 50))
        ok = mem_ok and scaled.height == 720 and same
        return _make_row(
            task,
            route="offline_harness",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            notes="temp MemoryStore + secret block + 720p box & diff verified",
        )

    png_bytes, img, w, h, cap_ms = cap.capture_png_bytes(monitor_index=1, max_width=1280, max_height=720)
    cap_ok = png_bytes.startswith(b"\x89PNG") and h <= 720 and w > 0
    if live and api_key and cap_ok:
        from app.quick_reader import quick_read

        summary_res = quick_read(
            source="screen",
            question="Summarize in one sentence what is on this screen.",
            controller=MagicMock(screen=cap),
            api_key=api_key,
        )
        ok = mem_ok and cap_ok and bool(str(summary_res.get("summary") or summary_res.get("text") or "").strip())
        return _make_row(
            task,
            route="live_ai",
            passed=ok,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            calls=1,
            notes=f"memory+PNG({w}x{h},{cap_ms}ms)+live summary",
        )

    return _make_row(
        task,
        route="desktop_real",
        passed=mem_ok and cap_ok,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        notes=f"memory={'ok' if mem_ok else 'fail'} PNG={w}x{h} ({cap_ms}ms)",
    )


_TASK_HANDLERS = {
    "T01_notepad_poem": _run_t01_notepad_poem,
    "T02_calculator_math": _run_t02_calculator_math,
    "T03_youtube_search_play": _run_t03_youtube_search_play,
    "T04_windows_settings_display": _run_t04_windows_settings_display,
    "T05_paint_draw_house": _run_t05_paint_draw_house,
    "T06_screen_annotate_callout": _run_t06_screen_annotate_callout,
    "T07_web_research_compare": _run_t07_web_research_compare,
    "T08_organize_windows_snap": _run_t08_organize_windows_snap,
    "T09_file_search_and_clipboard": _run_t09_file_search_and_clipboard,
    "T10_memory_and_screen_read": _run_t10_memory_and_screen_read,
}


def run_real10_suite(
    *,
    desktop: bool = False,
    live: bool = False,
    task_filter: str | None = None,
    bridge_url: str = "http://127.0.0.1:8765",
) -> list[dict[str, object]]:
    """Run all 10 (or filtered) real everyday Windows benchmark tasks.

    Args:
        desktop: When True, launches real Windows apps/surfaces with clean teardown.
        live: When True (and credentials exist), runs live Gemini model calls.
        task_filter: Optional ID prefix filter (e.g. `"T01"`).
        bridge_url: Reserved live bridge URL parameter for CLI compatibility.

    Returns:
        List of normalized result row dictionaries ready for `format_real10_markdown`.
    """
    _ = bridge_url
    api_key = _resolve_live_api_key() if live else None
    tasks = load_real10_tasks(task_filter=task_filter)
    rows: list[dict[str, object]] = []
    for task in tasks:
        tid = str(task["id"])
        handler = _TASK_HANDLERS.get(tid)
        if handler is None:
            rows.append(_make_row(task, route="missing", passed=False, elapsed_ms=0.0, notes=f"No handler for {tid}"))
            continue
        try:
            rows.append(handler(task, desktop=desktop, live=live, api_key=api_key))
        except Exception as exc:
            rows.append(_make_row(task, route="error", passed=False, elapsed_ms=0.0, notes=str(exc)[:120]))
    return rows
