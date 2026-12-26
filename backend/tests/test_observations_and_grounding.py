"""Unit tests for grounding badge collision termination & ObservationService epoch invalidation."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.geometry import RectPx
from app.grounding import (
    GroundedCandidate,
    _place_non_overlapping_badge,
    needs_precision_pass,
    resolve_candidate_interior,
    PrecisionCropPacket,
)
from app.observations import ObservationService, resize_enforcing_max_width


def test_place_non_overlapping_badge_terminates_at_crowded_bottom_edge() -> None:
    # Previously an infinite while loop when 2+ badges collided at crop_h - 14!
    occupied: list[tuple[int, int, int, int]] = []
    for _ in range(40):
        b = _place_non_overlapping_badge(
            0, 315, tag_width=18, tag_height=14, crop_w=320, crop_h=320, occupied=occupied
        )
        assert 0 <= b[0] < b[2] <= 320 and 0 <= b[1] < b[3] <= 320
        occupied.append(b)
    assert len(occupied) == 40


def test_needs_precision_pass_and_resolve_candidate_interior_validation() -> None:
    small = GroundedCandidate("t1", "x", "button", RectPx(10, 10, 16, 16))
    big = GroundedCandidate("t2", "ok", "button", RectPx(100, 100, 80, 40))
    assert needs_precision_pass((18, 18), [small, big]) is True
    assert needs_precision_pass((140, 120), [small, big]) is False
    assert needs_precision_pass((101, 120), [small, big]) is True  # within 3px of left edge

    pkt = PrecisionCropPacket(
        frame_id="f1",
        crop_rect_px=RectPx(0, 0, 300, 300),
        candidate_ids=("t1", "t2"),
        marked_png_bytes=b"",
        clean_png_bytes=b"",
    )
    assert resolve_candidate_interior("t2", pkt, [small, big]) == (140, 120)
    with pytest.raises(ValueError, match="not a member"):
        resolve_candidate_interior("t_missing", pkt, [small, big])


def test_observation_service_topology_invalidation_resets_handles_and_reports_telemetry() -> None:
    svc = ObservationService()
    fake_sct = MagicMock()
    svc._local.sct = fake_sct
    svc._local.sct_epoch = 1
    svc._open_handles.append(fake_sct)

    new_epoch = svc.invalidate_topology()
    assert new_epoch == 2
    fake_sct.close.assert_called_once()
    assert svc.debug_snapshot()["desktop_epoch"] == 2
    assert svc.debug_snapshot()["stats"]["topology_invalidations"] == 1
    assert "[ObservationService]" in svc.format_debug_report()
    svc.close()

    # resize_enforcing_max_width safely no-ops on non-positive max_width
    img = MagicMock(width=3840, height=2160)
    assert resize_enforcing_max_width(img, max_width=0) is img
