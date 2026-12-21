"""Tests for v1.2.0 Active-Window Smart Crop + 2x Click Zoom (Pillar 3)."""

from __future__ import annotations

import base64
import io
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

from PIL import Image

from app.computer_use_agent import (
    ComputerUseAgent,
    clear_route_health_cache,
    compute_smart_window_rect,
    compute_zoom_rect,
)
from app.geometry import RectPx, cu_desktop_to_pixel
from app.providers.base import ProviderCall, ProviderTurn
from app.schemas import MonitorInfo


def _png_bytes(color: tuple[int, int, int], size: tuple[int, int] = (320, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_compute_smart_window_rect_clamps_negative_origin_and_respects_shell_goals() -> None:
    """Window smart crop clamps onto negative-origin monitors and stays full-monitor for taskbar/desktop goals."""
    mon_neg = MonitorInfo(index=2, left=-1920, top=0, width=1920, height=1080, is_primary=False)

    # Windowed Blender occupying ~42% of negative-origin monitor -> smart-cropped cleanly
    blender = RectPx(-1800, 100, 1000, 700)
    cropped = compute_smart_window_rect("Click the Add Modifier button", blender, mon_neg, capture_scope="auto")
    assert cropped == blender

    # Verify exact pixel mapping inside cropped window: (500, 500) -> center of Blender window!
    px, py = cu_desktop_to_pixel(500, 500, cropped)
    assert px == -1300 and py == 450

    # Cross-app / taskbar goal must NOT crop even if a smaller window is active
    full = compute_smart_window_rect("Click Start menu on taskbar", blender, mon_neg, capture_scope="auto")
    assert full == RectPx(-1920, 0, 1920, 1080)

    # Maximized window (>=85% monitor area) stays full monitor in auto mode
    maximized = RectPx(-1920, 0, 1920, 1040)
    assert compute_smart_window_rect("Click Save", maximized, mon_neg, capture_scope="auto") == RectPx(-1920, 0, 1920, 1080)

    # Partially offscreen window gets strictly clamped to monitor bounds
    offscreen = RectPx(-2100, -50, 900, 600)
    clamped = compute_smart_window_rect("Click File", offscreen, mon_neg, capture_scope="window")
    assert clamped == RectPx(-1920, 0, 720, 550)


def test_compute_zoom_rect_centers_and_clamps_edges() -> None:
    """2x zoom viewport centers on target pixel and clamps cleanly near screen corners."""
    mon = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)

    center_zoom = compute_zoom_rect(960, 540, mon, zoom_factor=2.0)
    assert center_zoom == RectPx(480, 270, 960, 540)

    corner_zoom = compute_zoom_rect(20, 15, mon, zoom_factor=2.0)
    assert corner_zoom.left == 0 and corner_zoom.top == 0
    assert corner_zoom.width == 960 and corner_zoom.height == 540


def test_unverified_click_triggers_2x_zoom_retry_preserving_png(monkeypatch) -> None:
    """When click produces zero pixel change, CU sends a 2x zoomed PNG crop on the retry turn."""
    clear_route_health_cache()
    img_same = _png_bytes((120, 120, 120))
    observed_results: list[dict] = []

    class _ZoomProbeProvider:
        route_name = "generate_cu"
        api_version = "v1"

        def __init__(self) -> None:
            self.turn = 0

        def start(self, *, jpeg_bytes, **_kwargs) -> ProviderTurn:
            assert jpeg_bytes.startswith(b"\x89PNG")  # Hard PNG invariant!
            self.turn = 1
            return ProviderTurn(
                provider="generate_cu",
                model="gemini-3.5-flash-lite",
                opaque_cursor=None,
                status="requires_action",
                calls=[ProviderCall(ordinal=0, provider_id="c1", name="click", args={"x": 500, "y": 500})],
            )

        def advance(self, *, ordered_results, **_kwargs) -> ProviderTurn:
            for r in ordered_results:
                assert r.post_jpeg.startswith(b"\x89PNG")  # Hard PNG invariant on zoomed retry too!
                observed_results.append(dict(r.observed))
            return ProviderTurn(
                provider="generate_cu",
                model="gemini-3.5-flash-lite",
                opaque_cursor=None,
                status="completed",
                public_text="Observed zoomed viewport.",
                calls=[],
            )

        def close(self) -> None:
            pass

    monkeypatch.setattr("app.computer_use_agent.create_provider", lambda *_a, **_kw: _ZoomProbeProvider())
    ctrl = MagicMock()
    ctrl._abort_event = threading.Event()
    ctrl.input_guard = None
    ctrl.overlay = MagicMock()
    ctrl.screen.get_monitor.return_value = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
    b64 = base64.b64encode(img_same).decode("ascii")
    ctrl.screen.capture_jpeg = MagicMock(return_value=SimpleNamespace(base64_jpeg=b64, width=320, height=180))
    ctrl._get_active_hwnd.return_value = 100
    ctrl._get_window_title.return_value = "Blender"
    ctrl.inspect_ui.return_value = {"elements": []}
    ctrl.mouse_click.return_value = {"pixel_x": 960, "pixel_y": 540}

    agent = ComputerUseAgent(ctrl)
    agent.run(goal="Click small icon", api_key="AIzaSyTestKey1234567890", provider_route="generate")

    assert observed_results
    assert observed_results[0].get("viewport_zoomed") is True
    assert "2x zoomed crop" in str(observed_results[0].get("viewport_note", ""))


def test_window_crop_freshness_check_and_policy_use_same_physical_viewport(monkeypatch) -> None:
    from app.win32_controller import Win32Controller

    clear_route_health_cache()
    mon = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
    crop = RectPx(200, 150, 600, 400)
    image = Image.new("RGB", (600, 400), (40, 40, 40))
    ctrl = Win32Controller()
    ctrl.screen = MagicMock()
    ctrl.screen.capture_jpeg = None
    ctrl.screen.get_monitor.return_value = mon
    ctrl.screen.capture_rect_rgb.return_value = image
    ctrl.screen.capture_rect_png_bytes.return_value = (_png_bytes((40, 40, 40), image.size), image, 600, 400, 1.0)
    ctrl._get_active_hwnd = MagicMock(return_value=0)
    ctrl._get_window_title = MagicMock(return_value="Fixture")
    ctrl.inspect_ui = MagicMock(return_value={"elements": []})
    ctrl.uia.element_from_point = MagicMock(return_value={"name": "Fixture option"})
    ctrl.independent_pointer_action = MagicMock(return_value={"independent": True, "verified": True})
    ctrl.overlay = MagicMock()
    agent = ComputerUseAgent(ctrl)
    monkeypatch.setattr(agent, "_get_window_rect", lambda _hwnd: crop)
    provider = MagicMock(route_name="generate_cu", api_version="v1")
    provider.start.return_value = ProviderTurn(provider="generate_cu", model="gemini-3.5-flash-lite", opaque_cursor=None,
        status="requires_action", calls=[ProviderCall(ordinal=0, provider_id="c1", name="click", args={"x": 500, "y": 500})])
    provider.advance.return_value = ProviderTurn(provider="generate_cu", model="gemini-3.5-flash-lite", opaque_cursor=None,
        status="completed", public_text="Done", calls=[])
    monkeypatch.setattr("app.computer_use_agent.create_provider", lambda *_a, **_kw: provider)
    agent.run(goal="Click fixture option", api_key="test-fixture-key", capture_scope="window")
    ctrl.screen.capture_rect_rgb.assert_called()
    ctrl.screen.capture_rgb_image.assert_not_called()
    ctrl.uia.element_from_point.assert_called_once_with(500, 350, mon)
    ctrl.independent_pointer_action.assert_called_once_with(mon, 500, 350, operation="click")
