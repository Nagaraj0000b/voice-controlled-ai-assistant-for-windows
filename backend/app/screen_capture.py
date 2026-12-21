"""High-speed Windows screen capture service powered by persistent `mss` and `Pillow`.

Optimizations over naive capture loops:
- Persistent thread-local `mss.MSS()` handle (no per-frame GDI context teardown).
- Startup `libjpeg` warm-up eliminating the ~60 ms first-frame encode stall.
- Zero-copy `Image.frombuffer("RGB", ..., "raw", "BGRX", 0, 1)` + C-SIMD `reduce(2)`.
- Fast perceptual diff-hash (`skip_if_unchanged=True`) so static desktop frames
  never waste Gemini Live WebSocket bandwidth or video context tokens.
"""

from __future__ import annotations

import base64
import io
import threading
import time
from dataclasses import dataclass

from typing import TYPE_CHECKING

import mss
from PIL import Image

from .desktop_session import attach_thread_to_input_desktop, ensure_dpi_awareness
from .geometry import RectPx
from .schemas import MonitorInfo

if TYPE_CHECKING:
    from .privacy_shield import PrivacyShield


@dataclass(frozen=True)
class CapturedFrame:
    """Encoded JPEG desktop frame with capture telemetry.

    Attributes:
        base64_jpeg: Base64-encoded JPEG image payload ready for Gemini Live.
        width: Encoded image width in pixels.
        height: Encoded image height in pixels.
        monitor_index: 1-based monitor index captured.
        capture_ms: Total capture + resize + JPEG encode wall time in milliseconds.
        byte_length: Raw JPEG byte size before base64 encoding.
        unchanged: True if frame matches the previous frame's perceptual hash.
    """

    base64_jpeg: str
    width: int
    height: int
    monitor_index: int
    capture_ms: float
    byte_length: int
    unchanged: bool = False
    redacted_regions: int = 0


class ScreenCaptureService:
    """Thread-safe high-speed Windows screen capture engine."""

    def __init__(self, *, privacy_shield: PrivacyShield | None = None) -> None:
        """Enable Per-Monitor V2 DPI awareness first, then warm up Pillow's JPEG encoder."""
        ensure_dpi_awareness()
        self._local = threading.local()
        self._last_thumb: dict[int, bytes] = {}
        self._privacy_shield = privacy_shield
        self._warmup_jpeg_codec()

    def set_privacy_shield(self, privacy_shield: PrivacyShield | None) -> None:
        """Attach or replace the `PrivacyShield` applied to every captured frame before encoding."""
        self._privacy_shield = privacy_shield

    def _get_sct(self, force_reset: bool = False) -> mss.MSS:
        """Return a persistent thread-local `mss.MSS` handle attached to input desktop."""
        if force_reset:
            old = getattr(self._local, "sct", None)
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
                self._local.sct = None
        sct = getattr(self._local, "sct", None)
        if sct is None:
            attach_thread_to_input_desktop()
            sct = mss.MSS()
            self._local.sct = sct
        return sct

    def _warmup_jpeg_codec(self) -> None:
        """Force Pillow to lazily load `libjpeg` once at boot rather than on first live request."""
        try:
            tiny = Image.new("RGB", (16, 16), (0, 0, 0))
            buf = io.BytesIO()
            tiny.save(buf, format="JPEG", quality=60, subsampling=2)
        except Exception:
            pass

    def list_monitors(self) -> list[MonitorInfo]:
        """Enumerate all connected physical Windows monitors."""
        monitors: list[MonitorInfo] = []
        sct = self._get_sct()
        for idx, mon in enumerate(sct.monitors[1:], start=1):
            monitors.append(
                MonitorInfo(
                    index=idx,
                    left=int(mon["left"]),
                    top=int(mon["top"]),
                    width=int(mon["width"]),
                    height=int(mon["height"]),
                    is_primary=(mon["left"] == 0 and mon["top"] == 0) or idx == 1,
                )
            )
        return monitors

    def get_monitor(self, monitor_index: int) -> MonitorInfo:
        """Return geometry for the requested 1-based monitor, falling back to primary."""
        monitors = self.list_monitors()
        if not monitors:
            raise RuntimeError("No display monitors detected.")
        for mon in monitors:
            if mon.index == monitor_index:
                return mon
        return monitors[0]

    def _frame_thumb(self, img: Image.Image) -> bytes:
        """Return raw 64×36 grayscale pixel bytes for sub-millisecond change detection."""
        return img.resize((64, 36), resample=Image.Resampling.NEAREST).convert("L").tobytes()

    @staticmethod
    def _is_visually_unchanged(prev: bytes | None, curr: bytes, threshold: float = 1.2) -> bool:
        """Return True if mean absolute luminance delta is below `threshold` (0..255)."""
        if prev is None or len(prev) != len(curr):
            return False
        total = 0
        for a, b in zip(prev, curr):
            total += abs(a - b)
        return (total / len(curr)) < threshold

    def capture_jpeg(
        self,
        monitor_index: int = 1,
        max_width: int = 960,
        jpeg_quality: int = 62,
        high_quality_resize: bool = False,
        skip_if_unchanged: bool = False,
    ) -> CapturedFrame:
        """Capture a monitor and return a base64-encoded JPEG frame in ~25–35 ms.

        Args:
            monitor_index: 1-based monitor index to capture.
            max_width: Maximum output image width in pixels (aspect ratio preserved).
            jpeg_quality: JPEG compression quality (40..90).
            high_quality_resize: Use Bilinear+reducing_gap (HD) vs SIMD `reduce(2)` (stream).
            skip_if_unchanged: When True, skip JPEG encoding if desktop image is identical
                to the last sent frame on this monitor.

        Returns:
            `CapturedFrame` containing base64 JPEG data (or empty string if `unchanged=True`).
        """
        started = time.perf_counter()
        try:
            sct = self._get_sct()
            available_count = len(sct.monitors) - 1
            if available_count < 1:
                raise RuntimeError("No monitors available for capture.")
            safe_index = monitor_index if 1 <= monitor_index <= available_count else 1
            raw = sct.grab(sct.monitors[safe_index])
        except Exception:
            # Recover automatically from stale HDC (sleep/wake, UAC, desktop switch)
            sct = self._get_sct(force_reset=True)
            available_count = len(sct.monitors) - 1
            if available_count < 1:
                raise RuntimeError("No monitors available for capture.")
            safe_index = monitor_index if 1 <= monitor_index <= available_count else 1
            raw = sct.grab(sct.monitors[safe_index])

        # Zero-copy BGRA -> RGB view
        img = Image.frombuffer("RGB", raw.size, raw.bgra, "raw", "BGRX", 0, 1)
        redacted_count = 0
        if self._privacy_shield is not None:
            mon_raw = sct.monitors[safe_index]
            mon_info = MonitorInfo(
                index=safe_index,
                left=int(mon_raw["left"]),
                top=int(mon_raw["top"]),
                width=int(mon_raw["width"]),
                height=int(mon_raw["height"]),
                is_primary=(mon_raw["left"] == 0 and mon_raw["top"] == 0) or safe_index == 1,
            )
            redacted_count = self._privacy_shield.redact_image(img, mon_info).redacted_count
        orig_w, orig_h = img.size

        # Fast SIMD 2x downsample before checking diff or final resize
        if not high_quality_resize and orig_w >= max_width * 2:
            img = img.reduce(2)
        elif orig_w > max_width:
            scale = max_width / float(orig_w)
            target_h = max(1, int(round(orig_h * scale)))
            if high_quality_resize:
                img = img.resize((max_width, target_h), resample=Image.Resampling.BILINEAR)
            else:
                img = img.resize((max_width, target_h), resample=Image.Resampling.NEAREST)

        if skip_if_unchanged:
            thumb = self._frame_thumb(img)
            if self._is_visually_unchanged(self._last_thumb.get(safe_index), thumb):
                elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
                return CapturedFrame(
                    base64_jpeg="",
                    width=img.width,
                    height=img.height,
                    monitor_index=safe_index,
                    capture_ms=elapsed_ms,
                    byte_length=0,
                    unchanged=True,
                    redacted_regions=redacted_count,
                )
            self._last_thumb[safe_index] = thumb
        else:
            self._last_thumb[safe_index] = self._frame_thumb(img)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=jpeg_quality, subsampling=2, optimize=False)
        jpeg_bytes = buf.getvalue()
        encoded = base64.b64encode(jpeg_bytes).decode("ascii")
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)

        return CapturedFrame(
            base64_jpeg=encoded,
            width=img.width,
            height=img.height,
            monitor_index=safe_index,
            capture_ms=elapsed_ms,
            byte_length=len(jpeg_bytes),
            unchanged=False,
            redacted_regions=redacted_count,
        )

    def capture_png_bytes(
        self,
        *,
        monitor_index: int = 1,
        max_width: int = 1280,
        compress_level: int = 1,
    ) -> tuple[bytes, Image.Image, int, int, float]:
        """Capture a crisp lossless PNG frame directly for Gemini Computer Use (no base64 round-trip).

        Gemini's Computer Use API strictly requires `mime_type="image/png"` inside
        `FunctionResponsePart.inline_data`. Using `compress_level=1` encodes 1280px
        UI frames in ~25-45 ms with zero JPEG text artifacts.
        """
        started = time.perf_counter()
        img = self.capture_rgb_image(monitor_index=monitor_index, max_width=max_width)
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=compress_level)
        png_bytes = buf.getvalue()
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return png_bytes, img, img.width, img.height, elapsed_ms

    def capture_rgb_image(self, *, monitor_index: int = 1, max_width: int = 1280) -> Image.Image:
        """Grab a fresh screen image without encoding, for fast change detection."""
        try:
            sct = self._get_sct()
            available_count = len(sct.monitors) - 1
            if available_count < 1:
                raise RuntimeError("No monitors available for capture.")
            if not (1 <= monitor_index <= available_count):
                raise ValueError(f"Monitor {monitor_index} is out of range (available: 1..{available_count}).")
            raw = sct.grab(sct.monitors[monitor_index])
        except ValueError:
            raise
        except Exception:
            sct = self._get_sct(force_reset=True)
            available_count = len(sct.monitors) - 1
            if available_count < 1:
                raise RuntimeError("No monitors available for capture.")
            if not (1 <= monitor_index <= available_count):
                raise ValueError(f"Monitor {monitor_index} is out of range (available: 1..{available_count}).")
            raw = sct.grab(sct.monitors[monitor_index])

        img = Image.frombuffer("RGB", raw.size, raw.bgra, "raw", "BGRX", 0, 1)
        if self._privacy_shield is not None:
            mon_raw = sct.monitors[monitor_index]
            mon_info = MonitorInfo(
                index=monitor_index,
                left=int(mon_raw["left"]),
                top=int(mon_raw["top"]),
                width=int(mon_raw["width"]),
                height=int(mon_raw["height"]),
                is_primary=(mon_raw["left"] == 0 and mon_raw["top"] == 0) or monitor_index == 1,
            )
            self._privacy_shield.redact_image(img, mon_info)
        orig_w, orig_h = img.size
        if orig_w > max_width:
            scale = max_width / float(orig_w)
            target_h = max(1, int(round(orig_h * scale)))
            img = img.resize((max_width, target_h), resample=Image.Resampling.BILINEAR)

        return img

    def capture_rect_rgb(
        self,
        rect: RectPx,
        *,
        monitor: MonitorInfo | None = None,
        max_width: int = 1280,
    ) -> Image.Image:
        """Capture a physical `RectPx` region (active window or 2x click-zoom crop) with Privacy Shield.

        Preserves exact negative-origin multi-monitor coordinates and applies active
        `PrivacyShield` masking onto the cropped region before downscaling.
        """
        if rect.width <= 0 or rect.height <= 0:
            raise ValueError("Capture rect must have positive width and height.")
        region = {"left": int(rect.left), "top": int(rect.top), "width": int(rect.width), "height": int(rect.height)}
        try:
            sct = self._get_sct()
            raw = sct.grab(region)
        except Exception:
            sct = self._get_sct(force_reset=True)
            raw = sct.grab(region)

        img = Image.frombuffer("RGB", raw.size, raw.bgra, "raw", "BGRX", 0, 1)
        if self._privacy_shield is not None:
            crop_mon = MonitorInfo(
                index=monitor.index if monitor else 1,
                left=int(rect.left),
                top=int(rect.top),
                width=int(rect.width),
                height=int(rect.height),
                is_primary=monitor.is_primary if monitor else True,
            )
            self._privacy_shield.redact_image(img, crop_mon)

        orig_w, orig_h = img.size
        if orig_w > max_width:
            scale = max_width / float(orig_w)
            target_h = max(1, int(round(orig_h * scale)))
            img = img.resize((max_width, target_h), resample=Image.Resampling.BILINEAR)
        return img

    def capture_rect_png_bytes(
        self,
        rect: RectPx,
        *,
        monitor: MonitorInfo | None = None,
        max_width: int = 1280,
        compress_level: int = 1,
    ) -> tuple[bytes, Image.Image, int, int, float]:
        """Capture a lossless PNG frame of a physical `RectPx` for cropped/zoomed Computer Use."""
        started = time.perf_counter()
        img = self.capture_rect_rgb(rect, monitor=monitor, max_width=max_width)
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=compress_level)
        png_bytes = buf.getvalue()
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return png_bytes, img, img.width, img.height, elapsed_ms
