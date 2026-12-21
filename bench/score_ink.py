"""Standalone CLI + library wrapper around `app.canvas.score_drawn_ink` (Phase 6)."""

from __future__ import annotations

import json
from pathlib import Path
import sys

BACKEND_ROOT = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from PIL import Image
from app.canvas import CanvasRegistration, InkScore, score_drawn_ink
from app.geometry import RectPx
from app.strokes import MouseDrawStrokesArgs, compile_stroke_batch


def score_fixture_images(
    before_path: Path,
    after_path: Path,
    reference_json_path: Path,
    *,
    safe_rect: RectPx,
    brush_radius_px: int = 3,
) -> InkScore:
    before = Image.open(before_path).convert("RGB")
    after = Image.open(after_path).convert("RGB")
    spec = json.loads(reference_json_path.read_text(encoding="utf-8"))
    args = MouseDrawStrokesArgs.model_validate({k: v for k, v in spec.items() if k != "name"})
    canvas = CanvasRegistration(
        canvas_id=args.canvas_id,
        frame_id=args.frame_id,
        hwnd=0,
        safe_rect=safe_rect,
        brush_radius_px=brush_radius_px,
    )
    compiled, _pts, _est = compile_stroke_batch(args, canvas)
    return score_drawn_ink(
        before,
        after,
        [c.points_px for c in compiled],
        safe_rect=safe_rect,
        brush_radius_px=brush_radius_px,
    )
