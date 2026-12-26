"""Unit tests for hardened stroke_planner.py and verify.py (v1.17.16)."""

from __future__ import annotations

from pathlib import Path
import tempfile

import pytest

from app import stroke_planner
from app.geometry import RectPx
from app.verify import StuckLoopDetector, _diff_stats_l, is_visually_stable, verify_roi_change


def test_stuck_loop_detector_revision_isolation_bounds_and_telemetry() -> None:
    det = StuckLoopDetector(max_unresolved_repeats=0, max_history=8, max_signatures=16)
    # Cross-revision A -> B (rev 1) then A -> B (rev 2) must NOT false-trigger oscillation
    assert det.record(goal_revision=1, target_id="t", action_norm="click", predicate="p", roi_fingerprint="A", made_progress=True) == "ok"
    assert det.record(goal_revision=1, target_id="t", action_norm="click", predicate="p", roi_fingerprint="B", made_progress=True) == "ok"
    assert det.record(goal_revision=2, target_id="t", action_norm="click", predicate="p", roi_fingerprint="A", made_progress=True) == "ok"
    assert det.record(goal_revision=2, target_id="t", action_norm="click", predicate="p", roi_fingerprint="B", made_progress=True) == "ok"

    # Same revision A -> B -> A -> B DOES trigger oscillation
    assert det.record(goal_revision=2, target_id="t", action_norm="click", predicate="p", roi_fingerprint="A", made_progress=True) == "ok"
    assert det.record(goal_revision=2, target_id="t", action_norm="click", predicate="p", roi_fingerprint="B", made_progress=True) == "stuck"

    # Signature map stays bounded even under high cardinality
    for i in range(40):
        det.record(goal_revision=3, target_id=f"t{i}", action_norm="click|pipe", predicate="p", roi_fingerprint=f"fp{i}", made_progress=False)
    snap = det.debug_snapshot()
    assert snap["tracked_signatures"] <= 16
    assert snap["history_len"] <= 8
    assert snap["stuck_oscillation_count"] == 1
    assert "StuckLoopDetector" in det.format_debug_report()

    det.reset()
    assert det.debug_snapshot()["tracked_signatures"] == 0
    assert det.debug_snapshot()["history_len"] == 0


def test_verify_roi_histogram_fast_path_and_invalid_roi_guard() -> None:
    class _HistDiff:
        def __init__(self, hist: list[int]) -> None:
            self._hist = hist

        def histogram(self) -> list[int]:
            return list(self._hist)

    hist = [0] * 256
    hist[0] = 900
    hist[20] = 100
    mad, ratio = _diff_stats_l(_HistDiff(hist), pixel_threshold=14)
    assert mad == pytest.approx(2.0)
    assert ratio == pytest.approx(0.1)

    mad_hi, ratio_hi = _diff_stats_l(_HistDiff(hist), pixel_threshold=300)
    assert mad_hi == pytest.approx(2.0)
    assert ratio_hi == 0.0

    # Empty ROI raises clear ValueError instead of crashing deep inside PIL
    with pytest.raises(ValueError, match="positive dimensions"):
        verify_roi_change(object(), object(), RectPx(0, 0, 0, 10))


def test_stroke_planner_caching_corrupt_fixture_fallback_and_clamping() -> None:
    stroke_planner.clear_fixture_cache()

    # Built-in house plan skips completed strokes, clamps speed, accepts list/tuple
    plan = stroke_planner.build_vector_plan(
        goal="draw a simple house",
        canvas_id="canvas_1",
        frame_id="frame_1",
        completed_stroke_ids=["walls", "roof"],
        speed_px_s=99999,
        dry_run=True,
    )
    ids = [s.id for s in plan.strokes]
    assert "walls" not in ids and "roof" not in ids
    assert plan.speed_px_s == stroke_planner.MAX_SPEED_PX_S
    assert plan.dry_run is True

    # Elephant fixture uses cache on second call
    p1 = stroke_planner.build_vector_plan(goal="Draw an Elephant", canvas_id="c1", frame_id="f1")
    snap1 = stroke_planner.debug_snapshot()
    p2 = stroke_planner.build_vector_plan(goal="draw elephant", canvas_id="c1", frame_id="f1")
    snap2 = stroke_planner.debug_snapshot()
    assert [s.id for s in p1.strokes] == [s.id for s in p2.strokes]
    assert snap2["stats"]["fixture_cache_hits"] >= snap1["stats"]["fixture_cache_hits"] + 1

    # Corrupt fixture falls back cleanly to house strokes without crashing
    orig_dir = stroke_planner.FIXTURES_DIR
    try:
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "elephant.json"
            bad.write_text("{not valid json", encoding="utf-8")
            stroke_planner.FIXTURES_DIR = Path(td)
            stroke_planner.clear_fixture_cache()
            fb = stroke_planner.build_vector_plan(goal="draw elephant", canvas_id="c1", frame_id="f1")
            assert fb.strokes[0].id == "walls"
    finally:
        stroke_planner.FIXTURES_DIR = orig_dir
        stroke_planner.clear_fixture_cache()

    assert "StrokePlanner" in stroke_planner.format_debug_report()
