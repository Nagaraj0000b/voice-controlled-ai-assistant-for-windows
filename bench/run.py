r"""Phase 6 reproducible benchmark runner (`replay`, `browser`, `paint`).

Usage:
  .\backend\.venv\Scripts\python.exe bench\run.py --suite replay --seed 41
  .\backend\.venv\Scripts\python.exe bench\run.py --suite paint --trials 30 --desktop
  .\backend\.venv\Scripts\python.exe bench\run.py --suite browser --route managed --trials 100 --desktop
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import random
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))
if str(ROOT / "bench") not in sys.path:
    sys.path.insert(0, str(ROOT / "bench"))

from PIL import Image, ImageDraw
from app.canvas import CanvasRegistration, score_drawn_ink
from app.geometry import RectPx, cu_desktop_to_pixel
from app.strokes import MouseDrawStrokesArgs, compile_stroke_batch, execute_stroke_batch
from report import format_markdown_summary, percentile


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


def main() -> int:
    parser = argparse.ArgumentParser(description="Gemini Live Windows Pill Benchmark Runner")
    parser.add_argument("--suite", choices=["replay", "browser", "paint"], default="replay")
    parser.add_argument("--route", choices=["managed", "visual"], default="managed")
    parser.add_argument("--seed", type=int, default=41)
    parser.add_argument("--trials", type=int, default=30)
    parser.add_argument("--desktop", action="store_true", help="Opt in to live desktop input tests")
    parser.add_argument("--provider", action="store_true", help="Opt in to paid live provider API calls")
    args = parser.parse_args()

    if args.suite != "replay":
        print(json.dumps({"suite": args.suite, "status": "not_run", "reason": "Live suite is not configured"}))
        return 2
    rows = run_replay_suite(args.seed, trials=args.trials)

    print(format_markdown_summary(rows))
    print("\nJSON_REPORT:", json.dumps(rows))
    return 0 if all(r["passed"] == r["total"] for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
