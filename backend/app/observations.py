"""Immutable desktop observation capture with per-consumer baselines & 4K-safe scaling (Phase 3).

Fixes:
- No silent monitor-1 fallback when an invalid/removed `monitor_index` is requested.
- Per-consumer visual-diff baselines (`live_stream`, `computer_use`, `verifier`) so
  consumers never corrupt each other's dedup thumbnails.
- Strict `max_width` enforcement even on 4K displays.
- Cross-thread topology invalidation via per-thread `(sct, epoch)` tracking so EVERY
  worker thread resets stale HDCs after display/RDP/sleep transitions.
- Explicit 64-bit safe Win32 ctypes `argtypes`/`restype` for foreground HWND sampling.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import io
import os
import threading
import time
from typing import Any
import uuid

import mss
from PIL import Image

from .desktop_session import attach_thread_to_input_desktop, ensure_dpi_awareness
from .geometry import PaddingPx, RectPx
from .schemas import MonitorInfo

ensure_dpi_awareness()

user32: Any = None
if os.name == "nt":
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

_MAX_CONSUMER_THUMBS = 64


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
    if max_width <= 0 or img.width <= max_width or img.width <= 0 or img.height <= 0:
        return img
    new_w = int(max_width)
    new_h = max(1, int(round(img.height * (new_w / float(img.width)))))
    resample = Image.Resampling.LANCZOS if high_quality else Image.Resampling.BILINEAR
    return img.resize((new_w, new_h), resample)


class ObservationService:
    """Captures immutable `Observation` snapshots with isolated per-consumer diff state."""

    def __init__(self) -> None:
        self._local = threading.local()
        self._handles_lock = threading.Lock()
        self._open_handles: list[Any] = []
        self._epoch = 1
        self._epoch_lock = threading.Lock()
        self._consumer_thumbs: dict[tuple[str, int], bytes] = {}
        self._thumb_lock = threading.Lock()
        self._stats: dict[str, int | float] = {
            "captures": 0,
            "focus_swaps_detected": 0,
            "topology_invalidations": 0,
            "hdc_resets": 0,
            "total_capture_ms": 0.0,
            "max_capture_ms": 0.0,
        }

    def invalidate_topology(self) -> int:
        """Bump desktop epoch so ALL worker threads reset cached MSS handles on next capture."""
        with self._epoch_lock:
            self._epoch += 1
            ep = self._epoch
            self._stats["topology_invalidations"] += 1
        self._reset_thread_sct()
        with self._thumb_lock:
            self._consumer_thumbs.clear()
        return ep

    def _get_sct(self) -> mss.MSS:
        with self._epoch_lock:
            cur_epoch = self._epoch
        sct = getattr(self._local, "sct", None)
        sct_epoch = getattr(self._local, "sct_epoch", 0)
        if sct is not None and sct_epoch != cur_epoch:
            self._reset_thread_sct()
            sct = None
        if sct is None:
            sct = mss.MSS()
            self._local.sct = sct
            self._local.sct_epoch = cur_epoch
            with self._handles_lock:
                self._open_handles.append(sct)
        return sct

    def _reset_thread_sct(self) -> None:
        sct = getattr(self._local, "sct", None)
        if sct is not None:
            try:
                sct.close()
            except Exception:
                pass
            with self._handles_lock:
                try:
                    self._open_handles.remove(sct)
                except ValueError:
                    pass
            self._local.sct = None
            self._local.sct_epoch = 0
            with self._epoch_lock:
                self._stats["hdc_resets"] += 1

    def close(self) -> None:
        """Close all tracked `mss.MSS` handles cleanly."""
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
            self._local.sct_epoch = 0

    def list_monitors(self) -> list[MonitorInfo]:
        attach_thread_to_input_desktop()
        sct = self._get_sct()
        return [
            MonitorInfo(
                index=idx,
                left=int(m["left"]),
                top=int(m["top"]),
                width=int(m["width"]),
                height=int(m["height"]),
                is_primary=(idx == 1),
            )
            for idx, m in enumerate(sct.monitors[1:], start=1)
        ]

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
        if os.name != "nt" or user32 is None:
            return 0, 0, ""
        hwnd = int(user32.GetForegroundWindow() or 0)
        pid = ctypes.c_ulong(0)
        if hwnd:
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            length = int(user32.GetWindowTextLengthW(hwnd) or 0)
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

        quality = max(10, min(95, int(jpeg_quality)))
        buf = io.BytesIO()
        scaled.save(buf, format="JPEG", quality=quality, subsampling=1)
        jpeg_bytes = buf.getvalue()

        thumb = scaled.convert("L").resize((64, 36), Image.Resampling.BILINEAR).tobytes()
        with self._thumb_lock:
            self._consumer_thumbs[(consumer, monitor_index)] = thumb
            while len(self._consumer_thumbs) > _MAX_CONSUMER_THUMBS:
                self._consumer_thumbs.pop(next(iter(self._consumer_thumbs)), None)

        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        focus_changed = fg_before[0] != fg_after[0] or fg_before[1] != fg_after[1]
        with self._epoch_lock:
            epoch = self._epoch
            self._stats["captures"] += 1
            self._stats["total_capture_ms"] += elapsed_ms
            if elapsed_ms > self._stats["max_capture_ms"]:
                self._stats["max_capture_ms"] = elapsed_ms
            if focus_changed:
                self._stats["focus_swaps_detected"] += 1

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
            capture_ms=elapsed_ms,
            target_changed_during_capture=focus_changed,
        )

    def debug_snapshot(self) -> dict[str, Any]:
        with self._epoch_lock:
            caps = int(self._stats["captures"])
            total_ms = float(self._stats["total_capture_ms"])
            snap: dict[str, Any] = {
                "desktop_epoch": self._epoch,
                "avg_capture_ms": round(total_ms / caps, 2) if caps else 0.0,
                "stats": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in self._stats.items()},
            }
        with self._thumb_lock:
            snap["consumer_thumbs"] = len(self._consumer_thumbs)
        with self._handles_lock:
            snap["open_handles"] = len(self._open_handles)
        return snap

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"[ObservationService] epoch={snap['desktop_epoch']} handles={snap['open_handles']} "
            f"thumbs={snap['consumer_thumbs']} captures={s['captures']} focus_swaps={s['focus_swaps_detected']} "
            f"resets={s['hdc_resets']} avg={snap['avg_capture_ms']}ms max={s['max_capture_ms']}ms"
        )
