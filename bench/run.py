r"""Phase 6 + v1.6.0 reproducible benchmark runner (`replay`, `browser`, `paint`, `real10`).

Usage:
  .\backend\.venv\Scripts\python.exe bench\run.py --suite real10
  .\backend\.venv\Scripts\python.exe bench\run.py --suite real10 --desktop
  .\backend\.venv\Scripts\python.exe bench\run.py --suite real10 --desktop --live --task T01
  .\backend\.venv\Scripts\python.exe bench\run.py --suite replay --seed 41
  .\backend\.venv\Scripts\python.exe bench\run.py --suite browser --route managed --trials 30 --desktop
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import random
import sys
import time
import threading

ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = Path(os.environ.get("BENCH_BACKEND_ROOT", str(ROOT / "backend"))).resolve()
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))
if str(ROOT / "bench") not in sys.path:
    sys.path.insert(0, str(ROOT / "bench"))

from PIL import Image, ImageDraw
from app.canvas import CanvasRegistration, score_drawn_ink
from app.geometry import RectPx, cu_desktop_to_pixel
from app.strokes import MouseDrawStrokesArgs, compile_stroke_batch, execute_stroke_batch
from report import format_markdown_summary, format_real10_markdown, percentile


def run_replay_suite(seed: int, trials: int = 30) -> list[dict[str, object]]:
    """Deterministic offline replay covering geometry, 12-stroke elephant ink scoring, and interruption safety."""
    rng = random.Random(seed)
    rows: list[dict[str, object]] = []

    # 1. Geometry accuracy benchmark (1,000 seeded targets across mixed displays)
    geo_durs: list[float] = []
    geo_ok = 0
    rects = [RectPx(0, 0, 1920, 1080), RectPx(-1920, 0, 1920, 1080), RectPx(0, 0, 2560, 1440)]
    for _ in range(1000):
        t0 = time.perf_counter()
        r = rng.choice(rects)
        x, y = rng.randint(0, 999), rng.randint(0, 999)
        px, py = cu_desktop_to_pixel(x, y, r)
        if r.contains(px, py) and px == r.left + (x * r.width) // 1000:
            geo_ok += 1
        geo_durs.append((time.perf_counter() - t0) * 1000.0)
    rows.append(
        {
            "suite": "replay:geometry",
            "route": "local_math",
            "passed": geo_ok,
            "total": 1000,
            "p50_ms": percentile(geo_durs, 50),
            "p95_ms": percentile(geo_durs, 95),
            "notes": "0..999 strict floor + negative origins",
        }
    )

    # 2. Fixed 12-stroke elephant reference replay + raster ink scoring
    spec = json.loads((ROOT / "bench" / "fixtures" / "elephant.json").read_text(encoding="utf-8"))
    args = MouseDrawStrokesArgs.model_validate({k: v for k, v in spec.items() if k != "name"})
    canvas = CanvasRegistration(canvas_id="bench_canvas_1", frame_id="bench_frame_1", hwnd=0, safe_rect=RectPx(40, 40, 720, 480), brush_radius_px=3)
    compiled, _pts, _est = compile_stroke_batch(args, canvas)

    paint_durs: list[float] = []
    paint_ok = 0
    for _ in range(trials):
        t0 = time.perf_counter()
        before = Image.new("RGB", (800, 560), (255, 255, 255))
        after = before.copy()
        draw = ImageDraw.Draw(after)
        pen = {"down": False, "last": None}

        def mv(px: int, py: int) -> None:
            if pen["down"] and pen["last"] is not None:
                draw.line([pen["last"], (px, py)], fill=(17, 17, 19), width=6)
            pen["last"] = (px, py)

        def dn(px: int, py: int) -> None:
            pen["down"] = True
            pen["last"] = (px, py)

        def up(_px: int, _py: int) -> None:
            pen["down"] = False

        def _verify_stroke(st) -> bool:
            s_one = score_drawn_ink(
                before,
                after,
                [st.points_px],
                safe_rect=canvas.safe_rect,
                brush_radius_px=3,
                min_coverage=0.90,
                max_stray_ratio=0.95,
            )
            return s_one.new_ink_pixels > 0

        res = execute_stroke_batch(
            args,
            canvas,
            move_fn=mv,
            down_fn=dn,
            up_fn=up,
            sleep_fn=lambda _: None,
            verify_stroke_fn=_verify_stroke,
        )
        score = score_drawn_ink(before, after, [c.points_px for c in compiled], safe_rect=canvas.safe_rect, brush_radius_px=3)
        if res["status"] == "verified" and score.passed:
            paint_ok += 1
        paint_durs.append((time.perf_counter() - t0) * 1000.0)

    rows.append(
        {
            "suite": "replay:paint_elephant_12",
            "route": "vector_strokes",
            "passed": paint_ok,
            "total": trials,
            "p50_ms": percentile(paint_durs, 50),
            "p95_ms": percentile(paint_durs, 95),
            "notes": ">=98% coverage, <=2% stray, 0 OOB",
        }
    )
    return rows


async def run_browser_suite(trials: int) -> list[dict[str, object]]:
    """Exercise the actual independent browser against local, repeatable DOM tasks."""
    from app.surfaces.base import Intent, LeaseToken, Scope
    from app.surfaces.browser import AgentBrowserSurface

    class QuietHandler(SimpleHTTPRequestHandler):
        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(ROOT / "bench" / "fixtures")))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/friends.html"
    surface = AgentBrowserSurface(owner_id="benchmark")
    durations: list[float] = []
    observations: list[float] = []
    passed = 0

    async def choose(role, label, value=None):
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            started = time.perf_counter()
            obs = await surface.observe(Scope(include_image=False, max_candidates=45))
            observations.append((time.perf_counter() - started) * 1000)
            target = next((c for c in obs.candidates if c["role"] in role and label(c["name"])), None)
            if target:
                action = await surface.resolve(obs, Intent(op="fill" if value is not None else "click", target_id=target["target_id"],
                                                          args={"value": value} if value is not None else {}))
                receipt = await surface.perform(action, LeaseToken(run_id="bench", owner_id="benchmark", revision=1,
                                                generation=obs.epoch, deadline_monotonic=time.monotonic() + 4))
                return receipt.status == "issued" and (value is None or receipt.data.get("readback_match") is True)
            await asyncio.sleep(0.025)
        return False

    try:
        await surface.worker.navigate(url)
        await surface.observe(Scope(include_image=False))
        for _ in range(trials):
            t0 = time.perf_counter()
            await surface.worker.navigate(url)
            ok = await choose(("tab", "button"), lambda n: n == "Friends")
            ok = ok and await choose(("textbox", "searchbox"), lambda _n: True, "Mira")
            ok = ok and await choose(("button",), lambda n: n == "Mira Test")
            ok = ok and await choose(("button",), lambda n: "10" in n)
            ok = ok and await choose(("button",), lambda n: "Review" in n)
            state = await surface.worker._page.evaluate("() => window.__FIXTURE_STATE")
            ok = ok and state["selectedId"] == "f_mira_test" and str(state["selectedTime"]) == "10" and state["reviewOpened"] and not state["submitted"]
            passed += int(bool(ok))
            durations.append((time.perf_counter() - t0) * 1000)
    finally:
        await surface.close()
        server.shutdown()
        server.server_close()

    return [{"suite": "browser:local_friends_review", "route": "managed", "passed": passed, "total": trials,
             "p50_ms": percentile(durations, 50), "p95_ms": percentile(durations, 95),
             "notes": f"Exact target + review, zero submit; observation p50={percentile(observations,50):.1f}ms p95={percentile(observations,95):.1f}ms"}]


def _load_baseline(path: Path) -> list[dict[str, object]] | None:
    """Load saved baseline rows JSON if present and valid."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("rows"), list):
            return list(data["rows"])
        if isinstance(data, list):
            return list(data)
    except Exception:
        return None
    return None


def default_real10_baseline_path(mode: str) -> Path:
    """Return the baseline JSON path for a `real10` execution mode (`offline`, `desktop`, `live`)."""
    if mode == "offline":
        return ROOT / "bench" / "baselines" / "real10_baseline.json"
    return ROOT / "bench" / "baselines" / f"real10_{mode}_baseline.json"


def _save_baseline(path: Path, rows: list[dict[str, object]], *, suite: str, mode: str) -> None:
    """Persist sanitized benchmark baseline JSON (zero secrets or user content)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "suite": suite,
        "mode": mode,
        "saved_utc": datetime.now(timezone.utc).isoformat(),
        "rows": rows,
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def main() -> int:
    """CLI entry point for Voice-Controlled AI Assistant for Windows benchmark suites."""
    parser = argparse.ArgumentParser(description="Voice-Controlled AI Assistant for Windows Benchmark Runner")
    parser.add_argument("--suite", choices=["replay", "browser", "paint", "real10"], default="replay")
    parser.add_argument("--route", choices=["managed", "visual"], default="managed")
    parser.add_argument("--seed", type=int, default=41)
    parser.add_argument("--trials", type=int, default=30)
    parser.add_argument("--desktop", action="store_true", help="Opt in to live desktop input tests")
    parser.add_argument("--live", action="store_true", help="Opt in to live Gemini AI execution inside real10")
    parser.add_argument("--provider", action="store_true", help="Opt in to paid live provider API calls")
    parser.add_argument("--task", type=str, default=None, help="Filter real10 to a task ID prefix (e.g. T01)")
    parser.add_argument("--bridge-url", type=str, default="http://127.0.0.1:8765")
    parser.add_argument("--baseline", type=str, default=None)
    parser.add_argument("--save-baseline", action="store_true", help="Write baseline JSON when all tasks pass")
    parser.add_argument("--compare", action="store_true", help="Compare results against --baseline")
    args = parser.parse_args()

    if args.suite == "real10":
        from real_tasks import run_real10_suite

        mode = "live" if (args.live or args.provider) else ("desktop" if args.desktop else "offline")
        rows = run_real10_suite(
            desktop=args.desktop,
            live=(args.live or args.provider),
            task_filter=args.task,
            bridge_url=args.bridge_url,
        )
        baseline_path = Path(args.baseline) if args.baseline else default_real10_baseline_path(mode)
        baseline_rows = _load_baseline(baseline_path) if args.compare else None
        print(format_real10_markdown(rows, baseline_rows=baseline_rows))
        print("\nJSON_REPORT:", json.dumps(rows))
        all_ok = len(rows) > 0 and all(int(r["passed"]) >= int(r["total"]) for r in rows)
        if args.save_baseline and all_ok and not args.task:
            _save_baseline(baseline_path, rows, suite="real10", mode=mode)
            print(f"\nSaved baseline to {baseline_path}")
        return 0 if all_ok else 1

    if args.suite == "browser" and args.desktop and args.route == "managed":
        rows = asyncio.run(run_browser_suite(args.trials))
    elif args.suite != "replay":
        print(json.dumps({"suite": args.suite, "status": "not_run", "reason": "Live suite is not configured"}))
        return 2
    else:
        rows = run_replay_suite(args.seed, trials=args.trials)

    print(format_markdown_summary(rows))
    print("\nJSON_REPORT:", json.dumps(rows))
    return 0 if all(r["passed"] == r["total"] for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
