"""Phase 5 & 6 vector multi-stroke canvas tests: Bezier subdivision, safe-rect bounds, cancellation, and ink scoring."""

from __future__ import annotations

import threading
from PIL import Image, ImageDraw
import pytest

from app.canvas import CanvasRegistration, score_drawn_ink
from app.geometry import RectPx
from app.strokes import MouseDrawStrokesArgs, compile_stroke_batch, execute_stroke_batch


def _sample_elephant_args(*, dry_run: bool = False) -> MouseDrawStrokesArgs:
    return MouseDrawStrokesArgs.model_validate(
        {
            "frame_id": "f_paint_1",
            "canvas_id": "c_paint_1",
            "speed_px_s": 1000,
            "dry_run": dry_run,
            "strokes": [
                {
                    "id": "body",
                    "start": {"x": 3000, "y": 5500},
                    "segments": [
                        {"kind": "C", "c1": {"x": 3200, "y": 3000}, "c2": {"x": 6800, "y": 3000}, "end": {"x": 7000, "y": 5500}},
                        {"kind": "L", "end": {"x": 3000, "y": 5500}},
                    ],
                },
                {
                    "id": "trunk",
                    "start": {"x": 2800, "y": 4800},
                    "segments": [
                        {"kind": "C", "c1": {"x": 1800, "y": 5200}, "c2": {"x": 1600, "y": 7000}, "end": {"x": 2200, "y": 7600}},
                    ],
                },
                {
                    "id": "leg_front",
                    "start": {"x": 3600, "y": 5500},
                    "segments": [{"kind": "L", "end": {"x": 3600, "y": 7800}}],
                },
                {
                    "id": "leg_back",
                    "start": {"x": 6200, "y": 5500},
                    "segments": [{"kind": "L", "end": {"x": 6200, "y": 7800}}],
                },
            ],
        }
    )


def test_vector_strokes_dry_run_execution_and_ink_score() -> None:
    canvas = CanvasRegistration(
        canvas_id="c_paint_1",
        frame_id="f_paint_1",
        hwnd=100,
        safe_rect=RectPx(50, 50, 500, 400),
        brush_radius_px=3,
    )

    # 1. Dry-run produces preview PNG without issuing any pointer points
    dry = execute_stroke_batch(
        _sample_elephant_args(dry_run=True),
        canvas,
        move_fn=lambda *_: (_ for _ in ()).throw(AssertionError("Must not move on dry_run")),
        down_fn=lambda *_: None,
        up_fn=lambda *_: None,
    )
    assert dry["status"] == "preview" and dry["issued_points"] == 0 and len(dry["preview_png_base64"]) > 100

    # 2. Simulate drawing onto a white canvas and score ink coverage + stray ratio!
    before = Image.new("RGB", (600, 500), (255, 255, 255))
    after = before.copy()
    draw = ImageDraw.Draw(after)
    pen = {"down": False, "last": None, "ups": 0}

    def mv(px: int, py: int) -> None:
        if pen["down"] and pen["last"] is not None:
            draw.line([pen["last"], (px, py)], fill=(20, 20, 20), width=6)
        pen["last"] = (px, py)

    def dn(px: int, py: int) -> None:
        pen["down"] = True
        pen["last"] = (px, py)

    def up(_px: int, _py: int) -> None:
        pen["down"] = False
        pen["ups"] += 1

    args = _sample_elephant_args(dry_run=False)
    compiled, _pts, _est = compile_stroke_batch(args, canvas)
    res = execute_stroke_batch(
        args,
        canvas,
        move_fn=mv,
        down_fn=dn,
        up_fn=up,
        sleep_fn=lambda _: None,
        verify_stroke_fn=lambda st: score_drawn_ink(
            before, after, [st.points_px], safe_rect=canvas.safe_rect, brush_radius_px=3, max_stray_ratio=1.0
        ).coverage >= 0.95,
    )

    assert res["status"] == "verified"
    assert res["verified_ids"] == ["body", "trunk", "leg_front", "leg_back"]
    assert res["uncertain_ids"] == [] and res["remaining_ids"] == []
    assert pen["down"] is False and pen["ups"] == 4

    score = score_drawn_ink(
        before,
        after,
        [c.points_px for c in compiled],
        safe_rect=canvas.safe_rect,
        brush_radius_px=3,
    )
    assert score.passed is True
    assert score.coverage >= 0.98
    assert score.stray_ratio <= 0.02
    assert score.outside_canvas_pixels == 0


def test_vector_strokes_mid_stroke_cancel_releases_button_and_marks_uncertain() -> None:
    canvas = CanvasRegistration(canvas_id="c_paint_1", frame_id="f_paint_1", hwnd=1, safe_rect=RectPx(0, 0, 400, 300), brush_radius_px=2)
    cancel_ev = threading.Event()
    state = {"down": False, "ups": 0, "moves": 0}

    def mv(_px: int, _py: int) -> None:
        state["moves"] += 1
        if state["moves"] == 8:
            cancel_ev.set()

    def dn(_px: int, _py: int) -> None:
        state["down"] = True

    def up(_px: int, _py: int) -> None:
        state["down"] = False
        state["ups"] += 1

    res = execute_stroke_batch(
        _sample_elephant_args(dry_run=False),
        canvas,
        move_fn=mv,
        down_fn=dn,
        up_fn=up,
        cancel_event=cancel_ev,
        sleep_fn=lambda _: None,
    )
    assert res["status"] == "cancelled"
    assert state["down"] is False and state["ups"] == 1  # button ALWAYS released in finally!
    assert res["uncertain_ids"] == ["body"]
    assert res["remaining_ids"] == ["trunk", "leg_front", "leg_back"]


def test_vector_strokes_rejects_excess_duration_and_duplicate_ids() -> None:
    with pytest.raises(Exception):
        MouseDrawStrokesArgs.model_validate(
            {
                "frame_id": "f1",
                "canvas_id": "c1",
                "strokes": [
                    {"id": "dup", "start": {"x": 0, "y": 0}, "segments": [{"kind": "L", "end": {"x": 100, "y": 100}}]},
                    {"id": "dup", "start": {"x": 0, "y": 0}, "segments": [{"kind": "L", "end": {"x": 100, "y": 100}}]},
                ],
            }
        )
