"""Phase 3 & 6 verification, masked ROI, SoM precision crop, and stuck-loop tests."""

from __future__ import annotations

from PIL import Image, ImageDraw
import pytest

from app.geometry import RectPx
from app.grounding import GroundedCandidate, build_precision_crop, needs_precision_pass, resolve_candidate_interior
from app.verify import StuckLoopDetector, is_visually_stable, verify_roi_change


def test_masked_roi_ignores_clock_caret_and_overlay_noise() -> None:
    before = Image.new("RGB", (640, 360), (24, 24, 28))
    after = before.copy()
    # Mutate ONLY the bottom-right clock region (560..640, 320..360)
    ImageDraw.Draw(after).rectangle([570, 325, 635, 355], fill=(250, 250, 250))

    full = RectPx(0, 0, 640, 360)
    clock_mask = (RectPx(560, 320, 80, 40),)

    # With clock masked, NO false visual progress!
    diff_masked = verify_roi_change(before, after, full, mask_rects=clock_mask, min_changed_ratio=0.005)
    assert diff_masked.changed is False
    assert is_visually_stable(before, after, full, mask_rects=clock_mask) is True

    # Real dialog appearing in the middle triggers verified change!
    after_dialog = after.copy()
    ImageDraw.Draw(after_dialog).rectangle([180, 90, 460, 270], fill=(240, 240, 245))
    diff_real = verify_roi_change(before, after_dialog, full, mask_rects=clock_mask, min_changed_ratio=0.01)
    assert diff_real.changed is True and diff_real.changed_ratio > 0.15


def test_stuck_loop_detector_catches_repeats_and_oscillation() -> None:
    det = StuckLoopDetector(max_unresolved_repeats=2)
    assert det.record(goal_revision=1, target_id="btn1", action_norm="click:100,100", predicate="open", roi_fingerprint="fpA", made_progress=False) == "refresh_needed"
    assert det.record(goal_revision=1, target_id="btn1", action_norm="click:100,100", predicate="open", roi_fingerprint="fpA", made_progress=False) == "stuck"

    # A -> B -> A -> B oscillation
    osc = StuckLoopDetector(max_unresolved_repeats=5)
    assert osc.record(goal_revision=1, target_id="t", action_norm="click", predicate="p", roi_fingerprint="A", made_progress=True) == "ok"
    assert osc.record(goal_revision=1, target_id="t", action_norm="click", predicate="p", roi_fingerprint="B", made_progress=True) == "ok"
    assert osc.record(goal_revision=1, target_id="t", action_norm="click", predicate="p", roi_fingerprint="A", made_progress=True) == "ok"
    assert osc.record(goal_revision=1, target_id="t", action_norm="click", predicate="p", roi_fingerprint="B", made_progress=True) == "stuck"


def test_precision_crop_som_for_tiny_and_ambiguous_targets() -> None:
    full_img = Image.new("RGB", (1920, 1080), (20, 20, 24))
    mon = RectPx(0, 0, 1920, 1080)
    tiny = GroundedCandidate(target_id="c_tiny", label="Close", role="Button", bounds=RectPx(400, 300, 14, 14))
    normal = GroundedCandidate(target_id="c_big", label="Play", role="Button", bounds=RectPx(430, 300, 120, 44))

    assert needs_precision_pass((407, 307), [tiny, normal]) is True
    assert needs_precision_pass((490, 322), [tiny, normal]) is False

    packet = build_precision_crop(frame_id="f1", full_rgb=full_img, monitor_rect=mon, focus_px=(407, 307), candidates=[tiny, normal])
    assert "c_tiny" in packet.candidate_ids
    assert len(packet.marked_png_bytes) > 100 and packet.marked_png_bytes != packet.clean_png_bytes
    assert resolve_candidate_interior("c_tiny", packet, [tiny, normal]) == (407, 307)
    with pytest.raises(ValueError):
        resolve_candidate_interior("c_unknown", packet, [tiny, normal])
