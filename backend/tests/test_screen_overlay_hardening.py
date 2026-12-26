"""Hardening, optimization & regression tests for ScreenOverlayService (v1.17.34)."""

from __future__ import annotations

import math
import threading
import time
from unittest.mock import patch

from PIL import Image

from app.schemas import MonitorInfo
from app.screen_overlay import (
    OverlayShape,
    ScreenOverlayService,
    _MAX_ACTIVE_SHAPES,
    _rgba_to_premultiplied_bgra,
    render_overlay_rgba,
    resolve_color,
)


def test_premultiplied_bgra_matches_reference_across_alpha_values() -> None:
    img = Image.new("RGBA", (4, 1), (0, 0, 0, 0))
    pixels = [
        (255, 0, 0, 255),      # opaque red -> BGRA (0, 0, 255, 255)
        (0, 128, 255, 128),    # semi-transparent blue/green
        (200, 100, 50, 64),    # low alpha
        (10, 20, 30, 0),       # fully transparent -> (0, 0, 0, 0)
    ]
    for idx, px in enumerate(pixels):
        img.putpixel((idx, 0), px)

    premul = img.convert("RGBa")
    r, g, b, a = premul.split()
    expected = Image.merge("RGBA", (b, g, r, a)).tobytes()
    actual = _rgba_to_premultiplied_bgra(img)
    assert actual == expected
    assert len(actual) == 4 * 1 * 4


def test_resolve_color_shorthand_and_nan_opacity_and_degenerate_shapes() -> None:
    assert resolve_color("#f0a") == (255, 0, 170)
    assert resolve_color("  #0F8  ") == (0, 255, 136)
    assert resolve_color("#123456") == (0x12, 0x34, 0x56)
    assert resolve_color("not-a-color", default=(1, 2, 3)) == (1, 2, 3)
    assert resolve_color(None, default=(4, 5, 6)) == (4, 5, 6)

    # Non-finite fill_opacity, zero-length arrow, and huge freehand point list must render cleanly
    shapes = [
        OverlayShape(
            kind="highlight_box",
            color=(34, 211, 238),
            expires_at=None,
            x=10,
            y=10,
            x2=200,
            y2=120,
            fill_opacity=float("nan"),
            label="SECRET_LABEL_SHOULD_NOT_LEAK_TO_DEBUG",
        ),
        OverlayShape(
            kind="text_box",
            color=(250, 204, 21),
            expires_at=None,
            x=40,
            y=140,
            x2=340,
            y2=260,
            fill_opacity=float("inf"),
            label="Hello",
        ),
        OverlayShape(
            kind="arrow",
            color=(239, 68, 68),
            expires_at=None,
            x=100,
            y=100,
            x2=100,
            y2=100,
            thickness=4,
        ),
        OverlayShape(
            kind="freehand",
            color=(34, 197, 94),
            expires_at=None,
            points=[(i % 300, i % 200) for i in range(5000)],
            thickness=3,
        ),
    ]
    img = render_overlay_rgba(400, 300, shapes)
    assert img.size == (400, 300)
    assert math.isnan(shapes[0].fill_opacity)


def test_overlay_evicts_bounded_shapes_and_reports_privacy_safe_telemetry() -> None:
    svc = ScreenOverlayService()
    mon = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
    with patch.object(svc, "_ensure_started"), patch.object(svc, "_queue_redraw"):
        svc._hwnd = 0
        now = time.monotonic()
        batch = [
            OverlayShape(
                kind="ripple" if i < 20 else "rectangle",
                color=(34, 197, 94),
                expires_at=(now - 5.0) if i < 10 else None,
                x=10,
                y=10,
                x2=50,
                y2=50,
                label="PRIVATE_USER_TEXT_999",
            )
            for i in range(_MAX_ACTIVE_SHAPES + 25)
        ]
        svc.add_shapes(mon, batch, wait_for_paint=False)

    assert len(svc._shapes) == _MAX_ACTIVE_SHAPES
    snap = svc.debug_snapshot()
    assert snap["shapes_added"] == _MAX_ACTIVE_SHAPES + 25
    assert snap["shapes_evicted"] >= 25
    assert snap["active_shapes"] == _MAX_ACTIVE_SHAPES
    report = svc.format_debug_report()
    assert "ScreenOverlay[" in report
    assert "PRIVATE_USER_TEXT_999" not in str(snap)
    assert "PRIVATE_USER_TEXT_999" not in report


def test_ensure_dib_rejects_invalid_dims_and_cleans_up_on_select_object_failure() -> None:
    svc = ScreenOverlayService()
    with patch("app.screen_overlay.user32.GetDC") as get_dc:
        assert svc._ensure_dib(0, 100) is False
        assert svc._ensure_dib(100, -5) is False
        assert svc._ensure_dib(20000, 1080) is False
        assert get_dc.call_count == 0

    def fake_create_dib(_hdc, _bmi, _usage, bits_ptr_ref, _sec, _off):
        bits_ptr_ref._obj.value = 0x12345678
        return 999

    with (
        patch("app.screen_overlay.user32.GetDC", return_value=11),
        patch("app.screen_overlay.user32.ReleaseDC") as rel_dc,
        patch("app.screen_overlay.gdi32.CreateCompatibleDC", return_value=22),
        patch("app.screen_overlay.gdi32.CreateDIBSection", side_effect=fake_create_dib),
        patch("app.screen_overlay.gdi32.SelectObject", return_value=0),
        patch("app.screen_overlay.gdi32.DeleteObject") as del_obj,
        patch("app.screen_overlay.gdi32.DeleteDC") as del_dc,
    ):
        assert svc._ensure_dib(100, 100) is False
        del_obj.assert_called_once_with(999)
        del_dc.assert_called_once_with(22)
        rel_dc.assert_called_once_with(None, 11)


def test_stop_wakes_pending_paint_waiters_immediately() -> None:
    svc = ScreenOverlayService()
    ev = threading.Event()
    with svc._lock:
        svc._paint_waiters[42] = ev
    svc.stop()
    assert ev.is_set()
    assert svc._paint_results[42]["painted"] is False
    assert "stopped" in svc._paint_results[42]["error"].lower()
