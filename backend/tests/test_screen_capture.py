"""Unit tests for ScreenCaptureService 4K resize fix, atomic frame fence, HDC reset, close(), and telemetry."""

from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import MagicMock

import pytest

from app.geometry import RectPx
from app.screen_capture import CaptureFenceError, ScreenCaptureService, _resize_stream_width


class _FakeImage:
    """Minimal Pillow-compatible image stub for offline capture logic verification."""

    def __init__(self, width: int, height: int, data: bytes = b"") -> None:
        self.width = width
        self.height = height
        self.size = (width, height)
        self.mode = "RGB"
        self._data = data or bytes([width % 251]) * (64 * 36)
        self.save_calls: list[str] = []

    def reduce(self, factor: int) -> "_FakeImage":
        return _FakeImage(max(1, self.width // factor), max(1, self.height // factor), self._data)

    def resize(self, size: tuple[int, int], resample=None) -> "_FakeImage":
        return _FakeImage(size[0], size[1], self._data)

    def convert(self, mode: str) -> "_FakeImage":
        return self

    def tobytes(self) -> bytes:
        return self._data

    def save(self, buf, format: str = "PNG", **_kwargs) -> None:
        self.save_calls.append(format)
        buf.write(b"\x89PNG\r\n\x1a\nfake" if format == "PNG" else b"\xff\xd8\xff\xd9")


def test_resize_stream_width_scales_4k_down_to_max_width() -> None:
    # 4K (3840x2160) with max_width=960 previously stopped at 1920x1080 after reduce(2)!
    img_4k = _FakeImage(3840, 2160)
    out = _resize_stream_width(img_4k, max_width=960, high_quality=False)  # type: ignore[arg-type]
    assert out.width == 960 and out.height == 540

    # Non-multiple ultrawide (3440x1440) with max_width=960 -> reduce(3) then resize to 960
    img_uw = _FakeImage(3440, 1440)
    out_uw = _resize_stream_width(img_uw, max_width=960, high_quality=False)  # type: ignore[arg-type]
    assert out_uw.width == 960 and out_uw.height <= 405

    # Smaller image is never upscaled
    small = _FakeImage(640, 360)
    assert _resize_stream_width(small, max_width=960, high_quality=False).width == 640  # type: ignore[arg-type]


def test_capture_fence_close_and_debug_telemetry() -> None:
    svc = ScreenCaptureService()
    fake_sct = MagicMock()
    svc._open_handles.append(fake_sct)
    svc._local.sct = fake_sct

    s1, t1 = svc._record_capture_success()
    s2, t2 = svc._record_capture_success()
    assert s2 == s1 + 1 and t2 >= t1

    svc._record_capture_failure(RuntimeError("e1"))
    svc._record_capture_failure(RuntimeError("e2"))
    with pytest.raises(CaptureFenceError):
        svc._record_capture_failure(RuntimeError("e3"))

    snap = svc.debug_snapshot()
    assert snap["stats"]["capture_failures"] == 3
    assert snap["stats"]["fence_trips"] == 1
    assert snap["open_mss_handles"] >= 1
    assert "[ScreenCapture]" in svc.format_debug_report()

    svc.close()
    fake_sct.close.assert_called_once()
    assert svc.debug_snapshot()["open_mss_handles"] == 0


def test_wait_for_fresh_frame_after_encodes_png_only_once_after_freshness() -> None:
    svc = ScreenCaptureService()
    imgs_created: list[_FakeImage] = []
    timestamps = iter([100, 100, 250])

    def _fake_grab_with_fence(**_kwargs):
        ts = next(timestamps)
        im = _FakeImage(1280, 720)
        imgs_created.append(im)
        return im, 0, ts, ts

    svc._capture_rgb_with_fence = _fake_grab_with_fence  # type: ignore[method-assign]
    png_bytes, img, w, h, _ms, seq, ts_us = svc.wait_for_fresh_frame_after(
        min_mono_us=200,
        timeout_s=0.5,
    )
    assert png_bytes.startswith(b"\x89PNG")
    assert (w, h) == (1280, 720)
    assert seq == 250 and ts_us == 250
    # First 2 stale frames MUST NOT have paid PNG encode cost!
    assert imgs_created[0].save_calls == []
    assert imgs_created[1].save_calls == []
    assert imgs_created[2].save_calls == ["PNG"]
    assert img is imgs_created[2]


def test_capture_rect_rejects_non_positive_rect() -> None:
    svc = ScreenCaptureService()
    with pytest.raises(ValueError, match="positive"):
        svc.capture_rect_rgb(RectPx(0, 0, 0, 100))
