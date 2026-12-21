"""Immutable desktop observation capture with per-consumer baselines & 4K-safe scaling (Phase 3).

Fixes:
- No silent monitor-1 fallback when an invalid/removed `monitor_index` is requested.
- Per-consumer visual-diff baselines (`live_stream`, `computer_use`, `verifier`) so
  consumers never corrupt each other's dedup thumbnails.
- Strict `max_width` enforcement even on 4K displays (never leaves a 3840px image at 1920px
  when `max_width=1280` was requested!).
- Samples foreground `(hwnd, pid)` before and after screen capture to detect mid-capture
  focus swaps.
- Encodes JPEG bytes once directly without round-tripping through base64 until WS boundary.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import io
import threading
import time
import uuid

import mss
from PIL import Image

from .desktop_session import attach_thread_to_input_desktop, ensure_dpi_awareness
from .geometry import PaddingPx, RectPx
from .schemas import MonitorInfo

ensure_dpi_awareness()

user32 = ctypes.WinDLL("user32", use_last_error=True)


@dataclass(frozen=True)
class Observation:
    """Immutable screen + window identity snapshot bound to a single `frame_id`."""

    frame_id: str
    monotonic_ns: int
    desktop_epoch: int
    monitor_index: int
    physical_rect: RectPx
    dpi: int
    source_rect_px: RectPx
    encoded_width: int
    encoded_height: int
    padding: PaddingPx
    hwnd: int
    pid: int
    window_title: str
    jpeg_bytes: bytes
    raw_rgb: Image.Image
    capture_ms: float
    target_changed_during_capture: bool = False


def resize_enforcing_max_width(img: Image.Image, max_width: int, *, high_quality: bool = True) -> Image.Image:
    """Resize `img` so `width <= max_width` strictly (works accurately on 4K / ultrawide monitors)."""
    if img.width <= max_width:
        return img
    new_w = max_width
    new_h = max(1, int(round(img.height * (new_w / float(img.width)))))
    resample = Image.Resampling.LANCZOS if high_quality else Image.Resampling.BILINEAR
    return img.resize((new_w, new_h), resample)


class ObservationService:
    """Captures immutable `Observation` snapshots with isolated per-consumer diff state."""

    def __init__(self) -> None:
        self._local = threading.local()
        self._epoch = 1
        self._epoch_lock = threading.Lock()
        self._consumer_thumbs: dict[tuple[str, int], bytes] = {}
        self._thumb_lock = threading.Lock()

    def invalidate_topology(self) -> int:
        """Bump desktop epoch and reset cached MSS handles after lock/RDP/sleep/display change."""
        with self._epoch_lock:
            self._epoch += 1
            ep = self._epoch
        self._reset_thread_sct()
        with self._thumb_lock:
            self._consumer_thumbs.clear()
        return ep

    def _get_sct(self) -> mss.MSS:
        sct = getattr(self._local, "sct", None)
        if sct is None:
            sct = mss.MSS()
            self._local.sct = sct
        return sct

    def _reset_thread_sct(self) -> None:
        sct = getattr(self._local, "sct", None)
        if sct is not None:
            try:
                sct.close()
            except Exception:
                pass
            self._local.sct = None

    def list_monitors(self) -> list[MonitorInfo]:
        attach_thread_to_input_desktop()
        sct = self._get_sct()
        out: list[MonitorInfo] = []
        for idx, m in enumerate(sct.monitors[1:], start=1):
            out.append(
                MonitorInfo(
                    index=idx,
                    left=int(m["left"]),
                    top=int(m["top"]),
                    width=int(m["width"]),
                    height=int(m["height"]),
                    is_primary=(idx == 1),
                )
            )
        return out

    def require_monitor(self, monitor_index: int) -> MonitorInfo:
        """Resolve exact `monitor_index` strictly — NEVER silently substitutes monitor 1!"""
        monitors = self.list_monitors()
        for m in monitors:
            if m.index == monitor_index:
                return m
        raise ValueError(
            f"Monitor index {monitor_index} does not exist (available: {[m.index for m in monitors]})."
        )

    def _sample_foreground(self) -> tuple[int, int, str]:
        hwnd = int(user32.GetForegroundWindow() or 0)
        pid = ctypes.c_ulong(0)
        if hwnd:
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                return hwnd, int(pid.value), buf.value.strip()
        return hwnd, int(pid.value), ""

    def capture(
        self,
        *,
        monitor_index: int = 1,
        max_width: int = 1280,
        jpeg_quality: int = 80,
        high_quality: bool = True,
        consumer: str = "computer_use",
    ) -> Observation:
        """Capture one immutable observation for `monitor_index`."""
        started = time.perf_counter()
        attach_thread_to_input_desktop()
        mon = self.require_monitor(monitor_index)

        fg_before = self._sample_foreground()
        region = {"left": mon.left, "top": mon.top, "width": mon.width, "height": mon.height}
        try:
            raw = self._get_sct().grab(region)
        except Exception:
            self._reset_thread_sct()
            attach_thread_to_input_desktop()
            raw = self._get_sct().grab(region)
        fg_after = self._sample_foreground()

        native_rgb = Image.frombuffer("RGB", raw.size, raw.bgra, "raw", "BGRX", 0, 1).copy()
        scaled = resize_enforcing_max_width(native_rgb, max_width=max_width, high_quality=high_quality)

        buf = io.BytesIO()
        scaled.save(buf, format="JPEG", quality=jpeg_quality, subsampling=1)
        jpeg_bytes = buf.getvalue()

        # Update isolated per-consumer diff thumbnail
        thumb = scaled.convert("L").resize((64, 36), Image.Resampling.BILINEAR).tobytes()
        with self._thumb_lock:
            self._consumer_thumbs[(consumer, monitor_index)] = thumb

        with self._epoch_lock:
            epoch = self._epoch

        rect = RectPx(mon.left, mon.top, mon.width, mon.height)
        return Observation(
            frame_id=uuid.uuid4().hex[:16],
            monotonic_ns=time.monotonic_ns(),
            desktop_epoch=epoch,
            monitor_index=mon.index,
            physical_rect=rect,
            dpi=96,
            source_rect_px=rect,
            encoded_width=scaled.width,
            encoded_height=scaled.height,
            padding=PaddingPx(),
            hwnd=fg_after[0],
            pid=fg_after[1],
            window_title=fg_after[2],
            jpeg_bytes=jpeg_bytes,
            raw_rgb=native_rgb,
            capture_ms=round((time.perf_counter() - started) * 1000.0, 2),
            target_changed_during_capture=(fg_before[0] != fg_after[0] or fg_before[1] != fg_after[1]),
        )
