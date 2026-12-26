"""Unit tests for hardened canvas.py and strokes.py (v1.17.20)."""

from __future__ import annotations

import math
import threading
import time
from types import SimpleNamespace

import pytest

from app import canvas as canvas_mod
from app import strokes as strokes_mod
from app.geometry import RectPx


def test_resample_polyline_enforces_spacing_and_handles_invalid_spacing() -> None:
    # 7.9 px segment with spacing=4.0 must produce intermediate point (ceil = 2 steps, <= 4px each)
    pts = strokes_mod.resample_polyline([(0.0, 0.0), (7.9, 0.0)], spacing_px=4.0)
    assert len(pts) == 3
    for i in range(1, len(pts)):
        assert math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]) <= 4.1

    # Zero / NaN spacing must clamp cleanly instead of ZeroDivisionError
    pts_zero = strokes_mod.resample_polyline([(0.0, 0.0), (5.0, 0.0)], spacing_px=0.0)
    assert pts_zero[0] == (0, 0) and pts_zero[-1] == (5, 0)
    pts_nan = strokes_mod.resample_polyline([(0.0, 0.0), (10.0, 0.0)], spacing_px=float("nan"))
    assert pts_nan[0] == (0, 0) and pts_nan[-1] == (10, 0)


def test_pace_delay_wakes_immediately_on_cancel_event() -> None:
    cancel = threading.Event()
    t = threading.Timer(0.015, cancel.set)
    t.start()
    try:
        t0 = time.perf_counter()
        interrupted = strokes_mod._pace_delay(
            1.0,
            sleep_fn=time.sleep,
            cancel_event=cancel,
            check_focus_fn=None,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
    finally:
        t.cancel()
        t.join()

    assert interrupted is True
    assert elapsed_ms < 200.0


def test_execute_stroke_batch_isolates_verify_error_and_reports_telemetry() -> None:
    reg = canvas_mod.CanvasRegistration("c1", "f1", 1, RectPx(0, 0, 400, 300), brush_radius_px=2)
    args = strokes_mod.MouseDrawStrokesArgs.model_validate(
        {
            "frame_id": "f1",
            "canvas_id": "c1",
            "speed_px_s": 1000,
            "dry_run": False,
            "strokes": [
                {
                    "id": "s1",
                    "start": {"x": 1000, "y": 1000},
                    "segments": [{"kind": "L", "end": {"x": 4000, "y": 1000}}],
                }
            ],
        }
    )

    ups = []

    def _bad_verify(_st):
        raise RuntimeError("transient capture failure")

    res = strokes_mod.execute_stroke_batch(
        args,
        reg,
        move_fn=lambda *_: None,
        down_fn=lambda *_: None,
        up_fn=lambda x, y: ups.append((x, y)),
        sleep_fn=lambda _: None,
        verify_stroke_fn=_bad_verify,
    )
    assert res["status"] == "partial"
    assert res["uncertain_ids"] == ["s1"]
    assert len(ups) == 1
    assert strokes_mod.debug_snapshot()["stats"]["verify_errors"] >= 1
    assert "StrokeExec" in strokes_mod.format_debug_report()


def test_canvas_score_drawn_ink_rejects_mismatched_sizes_and_caches_lut() -> None:
    before = SimpleNamespace(size=(100, 100), mode="RGB")
    after = SimpleNamespace(size=(200, 100), mode="RGB")
    with pytest.raises(ValueError, match="identical dimensions"):
        canvas_mod.score_drawn_ink(before, after, [], safe_rect=RectPx(0, 0, 100, 100))

    lut = canvas_mod._threshold_lut(24)
    assert len(lut) == 256 and lut[23] == 0 and lut[24] == 255
    assert "CanvasVerify" in canvas_mod.format_debug_report()
