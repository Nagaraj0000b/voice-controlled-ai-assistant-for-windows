"""Phase 3 & 6 geometry property tests across DPI scales, negative origins, portrait displays, padded crops, and canvas."""

from __future__ import annotations

import random
import pytest

from app.actions import validate_desktop_action
from app.geometry import (
    PaddingPx,
    RectPx,
    canvas_norm_to_pixel,
    cu_desktop_to_pixel,
    dip_to_physical,
    padded_crop_to_pixel,
    physical_to_dip,
)


def test_desktop_cu_exact_boundary_formula() -> None:
    fhd = RectPx(0, 0, 1920, 1080)
    assert cu_desktop_to_pixel(0, 0, fhd) == (0, 0)
    assert cu_desktop_to_pixel(500, 500, fhd) == (960, 540)
    assert cu_desktop_to_pixel(999, 999, fhd) == (1918, 1078)

    # Negative virtual origin (left secondary monitor)
    left_mon = RectPx(-1920, -240, 1920, 1200)
    assert cu_desktop_to_pixel(0, 0, left_mon) == (-1920, -240)
    assert cu_desktop_to_pixel(500, 500, left_mon) == (-960, 360)
    assert cu_desktop_to_pixel(999, 999, left_mon) == (-2, 958)

    # Rejects bool, float, string, negative, and >=1000!
    for bad_x, bad_y in ((True, 500), (500.5, 500), ("500", 500), (-1, 500), (1000, 500), (None, 500)):
        with pytest.raises(ValueError):
            cu_desktop_to_pixel(bad_x, bad_y, fhd)


def test_geometry_property_sweep_2000_cases_scales_portrait_and_padding() -> None:
    rng = random.Random(41)
    rects = [
        RectPx(0, 0, 1920, 1080),
        RectPx(-2560, 0, 2560, 1440),
        RectPx(1920, -400, 1080, 1920),  # portrait
        RectPx(0, 0, 3840, 2160),        # 4K 200%
        RectPx(-1280, -720, 1280, 720),
    ]
    for _ in range(2000):
        r = rng.choice(rects)
        x = rng.randint(0, 999)
        y = rng.randint(0, 999)
        px, py = cu_desktop_to_pixel(x, y, r)
        assert r.contains(px, py)
        assert px == r.left + (x * r.width) // 1000
        assert py == r.top + (y * r.height) // 1000

        # Canvas 0..10000 always maps strictly inside safe_rect
        u = rng.randint(0, 10000)
        v = rng.randint(0, 10000)
        cx, cy = canvas_norm_to_pixel(u, v, r)
        assert r.contains(cx, cy)

    # Padded crop rejects points in padding and maps interior accurately
    pad = PaddingPx(left=100, top=50, right=100, bottom=50)
    with pytest.raises(ValueError, match="padding"):
        padded_crop_to_pixel(10, 500, source_rect=RectPx(0, 0, 1920, 1080), encoded_width=1000, encoded_height=600, padding=pad)
    px_c, py_c = padded_crop_to_pixel(500, 500, source_rect=RectPx(0, 0, 1920, 1080), encoded_width=1000, encoded_height=600, padding=pad)
    assert abs(px_c - 960) <= 1 and abs(py_c - 540) <= 1

    # Per-display DPI round-trip across 100/125/150/175/200%
    for dpi in (96, 120, 144, 168, 192):
        phys = dip_to_physical(400.0, dpi)
        assert abs(physical_to_dip(phys, dpi) - 400.0) <= 1.0


def test_strict_schema_before_motion_rejects_bad_actions() -> None:
    rect = RectPx(0, 0, 1920, 1080)
    # Valid click, drag_and_drop, scroll(magnitude_in_pixels), take_screenshot
    assert validate_desktop_action("click", {"x": 500, "y": 500}, rect).pixel_x == 960
    assert validate_desktop_action("drag_and_drop", {"start_x": 100, "start_y": 200, "end_x": 400, "end_y": 500}, rect).kind == "drag"
    sc = validate_desktop_action("scroll", {"x": 500, "y": 500, "direction": "down", "magnitude_in_pixels": 420}, rect)
    assert sc.magnitude_px == 420
    assert validate_desktop_action("take_screenshot", {}, rect).mutating is False

    # Reject missing coords, string booleans, partial chords, unknown buttons
    for name, bad_args in (
        ("click", {}),
        ("click", {"x": 1440, "y": 500}),
        ("click", {"x": 500, "y": 500, "button": "turbo"}),
        ("type", {"text": "hi", "press_enter": "false"}),
        ("hotkey", {"keys": ["ctrl", "nonexistent_key_xyz"]}),
        ("scroll", {"x": 500, "y": 500, "direction": "diagonal"}),
    ):
        with pytest.raises(ValueError):
            validate_desktop_action(name, bad_args, rect)


def test_geometry_rejects_negative_padding_non_finite_dpi_and_clamps_points() -> None:
    for kwargs in ({"left": -1}, {"top": -5}, {"right": True}, {"bottom": 1.5}):
        try:
            PaddingPx(**kwargs)  # type: ignore[arg-type]
            assert False, f"Expected ValueError for PaddingPx({kwargs})"
        except ValueError:
            pass

    rect = RectPx(-1920, -240, 1920, 1200)
    assert rect.clamp_point(-5000, -5000) == (-1920, -240)
    assert rect.clamp_point(5000, 5000) == (-1, 959)

    try:
        padded_crop_to_pixel(500, 500, source_rect=rect, encoded_width=0, encoded_height=720)
        assert False, "Expected ValueError for zero encoded_width"
    except ValueError:
        pass

    for bad_dpi in (0, -96, float("nan"), float("inf"), True):
        try:
            dip_to_physical(100.0, bad_dpi)  # type: ignore[arg-type]
            assert False, f"Expected ValueError for dpi={bad_dpi}"
        except ValueError:
            pass
        try:
            physical_to_dip(100, bad_dpi)  # type: ignore[arg-type]
            assert False, f"Expected ValueError for dpi={bad_dpi}"
        except ValueError:
            pass

    for bad_val in (float("nan"), float("inf"), True):
        try:
            dip_to_physical(bad_val, 96)  # type: ignore[arg-type]
            assert False, f"Expected ValueError for val={bad_val}"
        except ValueError:
            pass
