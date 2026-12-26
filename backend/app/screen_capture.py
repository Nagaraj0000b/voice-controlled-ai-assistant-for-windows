"""High-speed Windows screen capture service powered by persistent `mss` and `Pillow`.

Optimizations over naive capture loops:
- Persistent thread-local `mss.MSS()` handle (no per-frame GDI context teardown) with explicit `close()`.
- Startup `libjpeg` warm-up eliminating the ~60 ms first-frame encode stall.
- Zero-copy `Image.frombuffer("RGB", ..., "raw", "BGRX", 0, 1)` + C-SIMD `reduce(k)` + exact cap.
- Fast perceptual diff-hash (`skip_if_unchanged=True`) so static desktop frames
  never waste Gemini Live WebSocket bandwidth or video context tokens.
- Atomic `(frame_seq, captured_mono_us)` fence returned directly with each capture so
  `wait_for_fresh_frame_after` never encodes discarded PNGs or suffers split-lock races.
"""

from __future__ import annotations

import base64
import io
import logging
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import mss
from PIL import Image, ImageChops, ImageStat

from .desktop_session import attach_thread_to_input_desktop, ensure_dpi_awareness
from .geometry import RectPx
from .schemas import MonitorInfo

if TYPE_CHECKING:
    from .privacy_shield import PrivacyShield

logger = logging.getLogger(__name__)


class CaptureFenceError(RuntimeError):
    """Raised when screen capture fails repeatedly so callers fail closed instead of acting on stale frames."""


@dataclass(frozen=True)
class CapturedFrame:
    """Encoded JPEG desktop frame with capture telemetry."""

    base64_jpeg: str
    width: int
    height: int
    monitor_index: int
    capture_ms: float
    byte_length: int
    unchanged: bool = False
    redacted_regions: int = 0
    frame_seq: int = 0
    captured_mono_us: int = 0


def _downscale_box(
    img: Image.Image,
    max_width: int,
    max_height: int | None,
    resample: Image.Resampling,
) -> Image.Image:
    """Proportionally downscale `img` to fit inside `(max_width, max_height)` if larger.

    Preserves aspect ratio and never upscales smaller images.
    """
    orig_w, orig_h = img.size
    if orig_w <= 0 or orig_h <= 0 or max_width <= 0:
        return img
    scale_w = max_width / float(orig_w) if orig_w > max_width else 1.0
    scale_h = max_height / float(orig_h) if (max_height is not None and max_height > 0 and orig_h > max_height) else 1.0
    scale = min(scale_w, scale_h)
    if scale >= 1.0:
        return img
    target_w = max(1, int(round(orig_w * scale)))
    target_h = max(1, int(round(orig_h * scale)))
    return img.resize((target_w, target_h), resample=resample)


def _resize_stream_width(img: Image.Image, max_width: int, *, high_quality: bool) -> Image.Image:
    """Fast SIMD integer reduction followed by exact aspect-preserving resize down to `<= max_width`.

    Fixes the 4K/ultrawide bug where `reduce(2)` alone left a 3840px display at 1920px
    instead of scaling all the way down to `max_width` (e.g. 960px).
    """
    if max_width <= 0:
        return img
    orig_w, orig_h = img.size
    if orig_w <= max_width or orig_w <= 0 or orig_h <= 0:
        return img
    if not high_quality:
        factor = orig_w // max_width
        if factor >= 2:
            img = img.reduce(factor)
        if img.width <= max_width:
            return img
    cur_w, cur_h = img.size
    target_h = max(1, int(round(cur_h * (max_width / float(cur_w)))))
    resample = Image.Resampling.BILINEAR if high_quality else Image.Resampling.NEAREST
    return img.resize((max_width, target_h), resample=resample)


def _monitor_info_from_mss(index: int, mon_raw: dict[str, Any]) -> MonitorInfo:
    return MonitorInfo(
        index=index,
        left=int(mon_raw["left"]),
        top=int(mon_raw["top"]),
        width=int(mon_raw["width"]),
        height=int(mon_raw["height"]),
        is_primary=(mon_raw["left"] == 0 and mon_raw["top"] == 0) or index == 1,
    )


class ScreenCaptureService:
    """Thread-safe high-speed Windows screen capture engine."""

    def __init__(self, *, privacy_shield: PrivacyShield | None = None) -> None:
        """Enable Per-Monitor V2 DPI awareness first, then warm up Pillow's JPEG encoder."""
        ensure_dpi_awareness()
        self._local = threading.local()
        self._handles_lock = threading.Lock()
        self._open_handles: list[Any] = []
        self._last_thumb: dict[int, bytes] = {}
        self._privacy_shield = privacy_shield
        self._seq_lock = threading.Lock()
        self._frame_seq = 0
        self._last_frame_mono_us = 0
        self._consecutive_failures = 0
        self._max_consecutive_failures = 3
        self._stats: dict[str, int | float] = {
            "captures_jpeg": 0,
            "captures_png": 0,
            "captures_rgb": 0,
            "captures_rect": 0,
            "frames_skipped_unchanged": 0,
            "hdc_resets": 0,
            "capture_failures": 0,
            "fence_trips": 0,
            "redacted_frames": 0,
            "total_capture_ms": 0.0,
            "max_capture_ms": 0.0,
        }
        self._warmup_jpeg_codec()

    @property
    def last_frame_seq(self) -> int:
        """Return the latest successful capture sequence number."""
        with self._seq_lock:
            return self._frame_seq

    @property
    def last_frame_mono_us(self) -> int:
        """Return the monotonic microsecond timestamp of the latest successful capture."""
        with self._seq_lock:
            return self._last_frame_mono_us

    def _record_capture_success(self) -> tuple[int, int]:
        """Advance the monotonic frame fence and clear any consecutive-failure streak."""
        now_us = time.monotonic_ns() // 1000
        with self._seq_lock:
            self._frame_seq += 1
            self._last_frame_mono_us = now_us
            self._consecutive_failures = 0
            return self._frame_seq, now_us

    def _record_capture_failure(self, exc: Exception) -> None:
        """Track capture errors and raise `CaptureFenceError` after repeated failures."""
        with self._seq_lock:
            self._consecutive_failures += 1
            self._stats["capture_failures"] += 1
            count = self._consecutive_failures
            limit = self._max_consecutive_failures
            if count >= limit:
                self._stats["fence_trips"] += 1
        logger.warning("screen_capture.failed streak=%d/%d error=%s", count, limit, exc)
        if count >= limit:
            raise CaptureFenceError("Screen capture failed repeatedly; refusing stale input.") from exc

    def _record_timing(self, kind_stat: str, elapsed_ms: float, *, redacted_count: int = 0) -> None:
        with self._seq_lock:
            self._stats[kind_stat] += 1
            self._stats["total_capture_ms"] += elapsed_ms
            if elapsed_ms > self._stats["max_capture_ms"]:
                self._stats["max_capture_ms"] = elapsed_ms
            if redacted_count > 0:
                self._stats["redacted_frames"] += 1

    def set_privacy_shield(self, privacy_shield: PrivacyShield | None) -> None:
        """Attach or replace the `PrivacyShield` applied to every captured frame before encoding."""
        with self._seq_lock:
            self._privacy_shield = privacy_shield
            self._last_thumb.clear()

    def _get_sct(self, force_reset: bool = False) -> mss.MSS:
        """Return a persistent thread-local `mss.MSS` handle attached to input desktop."""
        if force_reset:
            old = getattr(self._local, "sct", None)
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
                with self._handles_lock:
                    try:
                        self._open_handles.remove(old)
                    except ValueError:
                        pass
                self._local.sct = None
            with self._seq_lock:
                self._stats["hdc_resets"] += 1
        sct = getattr(self._local, "sct", None)
        if sct is None:
            attach_thread_to_input_desktop()
            sct = mss.MSS()
            self._local.sct = sct
            with self._handles_lock:
                self._open_handles.append(sct)
        return sct

    def close(self) -> None:
        """Release all tracked `mss.MSS` GDI device contexts cleanly."""
        with self._handles_lock:
            handles = list(self._open_handles)
            self._open_handles.clear()
        for h in handles:
            try:
                h.close()
            except Exception:
                pass
        if hasattr(self._local, "sct"):
            self._local.sct = None

    def _warmup_jpeg_codec(self) -> None:
        """Force Pillow to lazily load `libjpeg` once at boot rather than on first live request."""
        try:
            tiny = Image.new("RGB", (16, 16), (0, 0, 0))
            buf = io.BytesIO()
            tiny.save(buf, format="JPEG", quality=60, subsampling=2)
        except Exception:
            pass

    def _grab_monitor_raw(self, monitor_index: int, *, clamp_to_primary: bool) -> tuple[Any, int, MonitorInfo]:
        """Grab raw BGRA pixels for a monitor with one automatic HDC reset retry."""
        def _attempt(force_reset: bool) -> tuple[Any, int, MonitorInfo]:
            sct = self._get_sct(force_reset=force_reset)
            available_count = len(sct.monitors) - 1
            if available_count < 1:
                raise RuntimeError("No monitors available for capture.")
            if clamp_to_primary:
                safe_index = monitor_index if 1 <= monitor_index <= available_count else 1
            else:
                if not (1 <= monitor_index <= available_count):
                    raise ValueError(f"Monitor {monitor_index} is out of range (available: 1..{available_count}).")
                safe_index = monitor_index
            mon_raw = sct.monitors[safe_index]
            raw = sct.grab(mon_raw)
            return raw, safe_index, _monitor_info_from_mss(safe_index, mon_raw)

        try:
            return _attempt(False)
        except ValueError:
            raise
        except Exception:
            try:
                return _attempt(True)
            except ValueError:
                raise
            except Exception as exc:
                self._record_capture_failure(exc)
                raise

    def _grab_region_raw(self, region: dict[str, int]) -> Any:
        try:
            return self._get_sct(force_reset=False).grab(region)
        except Exception:
            try:
                return self._get_sct(force_reset=True).grab(region)
            except Exception as exc:
                self._record_capture_failure(exc)
                raise

    def _apply_privacy(self, img: Image.Image, mon_info: MonitorInfo) -> int:
        with self._seq_lock:
            shield = self._privacy_shield
        if shield is None:
            return 0
        return int(shield.redact_image(img, mon_info).redacted_count)

    def list_monitors(self) -> list[MonitorInfo]:
        """Enumerate all connected physical Windows monitors."""
        sct = self._get_sct()
        return [_monitor_info_from_mss(idx, mon) for idx, mon in enumerate(sct.monitors[1:], start=1)]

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
        """Return raw 64x36 grayscale pixel bytes for sub-millisecond change detection."""
        return img.resize((64, 36), resample=Image.Resampling.NEAREST).convert("L").tobytes()

    @staticmethod
    def _is_visually_unchanged(
        prev: bytes | Image.Image | None,
        curr: bytes | Image.Image,
        threshold: float = 1.2,
    ) -> bool:
        """Return True if mean absolute luminance delta is below `threshold` (0..255)."""
        if prev is None:
            return False
        if isinstance(prev, bytes) and isinstance(curr, bytes):
            if len(prev) != len(curr):
                return False
            if prev == curr:
                return True
            size = (64, 36) if len(curr) == 64 * 36 else (len(curr), 1)
            img_a = Image.frombytes("L", size, prev)
            img_b = Image.frombytes("L", size, curr)
        elif isinstance(prev, Image.Image) and isinstance(curr, Image.Image):
            if prev.size != curr.size:
                return False
            img_a = prev.convert("L") if prev.mode != "L" else prev
            img_b = curr.convert("L") if curr.mode != "L" else curr
        else:
            return False
        diff = ImageChops.difference(img_a, img_b)
        mean_delta = float(ImageStat.Stat(diff).mean[0])
        return mean_delta < threshold

    def capture_jpeg(
        self,
        monitor_index: int = 1,
        max_width: int = 960,
        jpeg_quality: int = 62,
        high_quality_resize: bool = False,
        skip_if_unchanged: bool = False,
    ) -> CapturedFrame:
        """Capture a monitor and return a base64-encoded JPEG frame in ~25-35 ms."""
        started = time.perf_counter()
        raw, safe_index, mon_info = self._grab_monitor_raw(monitor_index, clamp_to_primary=True)
        frame_seq, captured_mono_us = self._record_capture_success()

        img = Image.frombuffer("RGB", raw.size, raw.bgra, "raw", "BGRX", 0, 1)
        redacted_count = self._apply_privacy(img, mon_info)
        img = _resize_stream_width(img, max_width, high_quality=high_quality_resize)

        thumb = self._frame_thumb(img)
        with self._seq_lock:
            prev_thumb = self._last_thumb.get(safe_index)
            is_same = skip_if_unchanged and self._is_visually_unchanged(prev_thumb, thumb)
            if not is_same:
                self._last_thumb[safe_index] = thumb
            else:
                self._stats["frames_skipped_unchanged"] += 1

        if is_same:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            self._record_timing("captures_jpeg", elapsed_ms, redacted_count=redacted_count)
            return CapturedFrame(
                base64_jpeg="",
                width=img.width,
                height=img.height,
                monitor_index=safe_index,
                capture_ms=elapsed_ms,
                byte_length=0,
                unchanged=True,
                redacted_regions=redacted_count,
                frame_seq=frame_seq,
                captured_mono_us=captured_mono_us,
            )

        quality = max(10, min(95, int(jpeg_quality)))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, subsampling=2, optimize=False)
        jpeg_bytes = buf.getvalue()
        encoded = base64.b64encode(jpeg_bytes).decode("ascii")
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        self._record_timing("captures_jpeg", elapsed_ms, redacted_count=redacted_count)

        return CapturedFrame(
            base64_jpeg=encoded,
            width=img.width,
            height=img.height,
            monitor_index=safe_index,
            capture_ms=elapsed_ms,
            byte_length=len(jpeg_bytes),
            unchanged=False,
            redacted_regions=redacted_count,
            frame_seq=frame_seq,
            captured_mono_us=captured_mono_us,
        )

    def _capture_rgb_with_fence(
        self,
        *,
        monitor_index: int = 1,
        max_width: int = 1280,
        max_height: int | None = 720,
    ) -> tuple[Image.Image, int, int, int]:
        raw, _safe_index, mon_info = self._grab_monitor_raw(monitor_index, clamp_to_primary=False)
        frame_seq, captured_mono_us = self._record_capture_success()
        img = Image.frombuffer("RGB", raw.size, raw.bgra, "raw", "BGRX", 0, 1)
        redacted_count = self._apply_privacy(img, mon_info)
        img = _downscale_box(img, max_width, max_height, resample=Image.Resampling.BILINEAR)
        return img, redacted_count, frame_seq, captured_mono_us

    def _capture_rect_rgb_with_fence(
        self,
        rect: RectPx,
        *,
        monitor: MonitorInfo | None = None,
        max_width: int = 1280,
        max_height: int | None = 720,
    ) -> tuple[Image.Image, int, int, int]:
        if rect.width <= 0 or rect.height <= 0:
            raise ValueError("Capture rect must have positive width and height.")
        region = {"left": int(rect.left), "top": int(rect.top), "width": int(rect.width), "height": int(rect.height)}
        raw = self._grab_region_raw(region)
        frame_seq, captured_mono_us = self._record_capture_success()
        img = Image.frombuffer("RGB", raw.size, raw.bgra, "raw", "BGRX", 0, 1)
        crop_mon = MonitorInfo(
            index=monitor.index if monitor else 1,
            left=int(rect.left),
            top=int(rect.top),
            width=int(rect.width),
            height=int(rect.height),
            is_primary=monitor.is_primary if monitor else True,
        )
        redacted_count = self._apply_privacy(img, crop_mon)
        img = _downscale_box(img, max_width, max_height, resample=Image.Resampling.BILINEAR)
        return img, redacted_count, frame_seq, captured_mono_us

    def capture_rgb_image(
        self,
        *,
        monitor_index: int = 1,
        max_width: int = 1280,
        max_height: int | None = 720,
    ) -> Image.Image:
        """Grab a fresh screen image without encoding, for fast change detection."""
        started = time.perf_counter()
        img, redacted_count, _seq, _ts = self._capture_rgb_with_fence(
            monitor_index=monitor_index,
            max_width=max_width,
            max_height=max_height,
        )
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        self._record_timing("captures_rgb", elapsed_ms, redacted_count=redacted_count)
        return img

    def capture_png_bytes(
        self,
        *,
        monitor_index: int = 1,
        max_width: int = 1280,
        max_height: int | None = 720,
        compress_level: int = 1,
    ) -> tuple[bytes, Image.Image, int, int, float]:
        """Capture a crisp lossless PNG frame directly for Gemini Computer Use (`mime_type="image/png"`)."""
        started = time.perf_counter()
        img = self.capture_rgb_image(
            monitor_index=monitor_index,
            max_width=max_width,
            max_height=max_height,
        )
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=max(0, min(9, int(compress_level))))
        png_bytes = buf.getvalue()
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        self._record_timing("captures_png", elapsed_ms)
        return png_bytes, img, img.width, img.height, elapsed_ms

    def capture_rect_rgb(
        self,
        rect: RectPx,
        *,
        monitor: MonitorInfo | None = None,
        max_width: int = 1280,
        max_height: int | None = 720,
    ) -> Image.Image:
        """Capture a physical `RectPx` region (active window or 2x click-zoom crop) with Privacy Shield."""
        started = time.perf_counter()
        img, redacted_count, _seq, _ts = self._capture_rect_rgb_with_fence(
            rect,
            monitor=monitor,
            max_width=max_width,
            max_height=max_height,
        )
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        self._record_timing("captures_rect", elapsed_ms, redacted_count=redacted_count)
        return img

    def capture_rect_png_bytes(
        self,
        rect: RectPx,
        *,
        monitor: MonitorInfo | None = None,
        max_width: int = 1280,
        max_height: int | None = 720,
        compress_level: int = 1,
    ) -> tuple[bytes, Image.Image, int, int, float]:
        """Capture a lossless PNG frame of a physical `RectPx` for cropped/zoomed Computer Use."""
        started = time.perf_counter()
        img = self.capture_rect_rgb(
            rect,
            monitor=monitor,
            max_width=max_width,
            max_height=max_height,
        )
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=max(0, min(9, int(compress_level))))
        png_bytes = buf.getvalue()
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        self._record_timing("captures_png", elapsed_ms)
        return png_bytes, img, img.width, img.height, elapsed_ms

    def wait_for_fresh_frame_after(
        self,
        min_mono_us: int,
        *,
        monitor_index: int = 1,
        max_width: int = 1280,
        max_height: int | None = 720,
        crop_rect: RectPx | None = None,
        monitor: MonitorInfo | None = None,
        compress_level: int = 1,
        timeout_s: float = 0.5,
    ) -> tuple[bytes, Image.Image, int, int, float, int, int]:
        """Capture a PNG frame strictly newer than `min_mono_us` (Skydive DisplayFrameFence).

        Checks freshness BEFORE PNG encoding so discarded frames never waste encode CPU,
        and returns the exact atomic `(frame_seq, captured_mono_us)` paired with `png_bytes`.
        """
        started = time.perf_counter()
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        is_subrect = (
            crop_rect is not None
            and monitor is not None
            and (
                crop_rect.left != monitor.left
                or crop_rect.top != monitor.top
                or crop_rect.width != monitor.width
                or crop_rect.height != monitor.height
            )
        )
        while True:
            if is_subrect and crop_rect is not None:
                img, redacted_count, seq, ts_us = self._capture_rect_rgb_with_fence(
                    crop_rect,
                    monitor=monitor,
                    max_width=max_width,
                    max_height=max_height,
                )
            else:
                img, redacted_count, seq, ts_us = self._capture_rgb_with_fence(
                    monitor_index=monitor_index,
                    max_width=max_width,
                    max_height=max_height,
                )
            if ts_us > min_mono_us or time.monotonic() >= deadline:
                buf = io.BytesIO()
                img.save(buf, format="PNG", compress_level=max(0, min(9, int(compress_level))))
                png_bytes = buf.getvalue()
                elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
                self._record_timing("captures_png", elapsed_ms, redacted_count=redacted_count)
                return png_bytes, img, img.width, img.height, elapsed_ms, seq, ts_us
            time.sleep(0.01)

    def debug_snapshot(self) -> dict[str, Any]:
        """Return thread-safe capture fence, handle, and timing telemetry."""
        with self._seq_lock:
            total_caps = int(self._stats["captures_jpeg"]) + int(self._stats["captures_png"]) + int(self._stats["captures_rgb"]) + int(self._stats["captures_rect"])
            total_ms = float(self._stats["total_capture_ms"])
            snap: dict[str, Any] = {
                "frame_seq": self._frame_seq,
                "last_frame_mono_us": self._last_frame_mono_us,
                "consecutive_failures": self._consecutive_failures,
                "cached_thumbs": len(self._last_thumb),
                "privacy_shield_attached": self._privacy_shield is not None,
                "avg_capture_ms": round(total_ms / total_caps, 2) if total_caps else 0.0,
                "stats": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in self._stats.items()},
            }
        with self._handles_lock:
            snap["open_mss_handles"] = len(self._open_handles)
        return snap

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"[ScreenCapture] seq={snap['frame_seq']} handles={snap['open_mss_handles']} "
            f"jpeg={s['captures_jpeg']} png={s['captures_png']} rgb={s['captures_rgb']} rect={s['captures_rect']} "
            f"skipped={s['frames_skipped_unchanged']} resets={s['hdc_resets']} "
            f"fails={s['capture_failures']} fence_trips={s['fence_trips']} "
            f"avg={snap['avg_capture_ms']}ms max={s['max_capture_ms']}ms"
        )
