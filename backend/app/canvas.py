"""Canvas registration and rasterized ink-coverage / stray-ink verifier (Phase 5)."""

from __future__ import annotations

from dataclasses import dataclass
import functools
import logging
import math
import threading
from typing import Any, Sequence

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from .geometry import RectPx

logger = logging.getLogger(__name__)

_stats_lock = threading.Lock()
_stats: dict[str, int] = {
    "scores_computed": 0,
    "scores_passed": 0,
    "scores_failed": 0,
    "outside_canvas_failures": 0,
}


def debug_snapshot() -> dict[str, Any]:
    """Return structured ink-verification counters for testing-mode diagnostics."""
    with _stats_lock:
        return {"stats": dict(_stats)}


def format_debug_report() -> str:
    """Return a compact single-line testing-mode summary."""
    s = debug_snapshot()["stats"]
    return (
        f"CanvasVerify computed={s['scores_computed']} passed={s['scores_passed']} "
        f"failed={s['scores_failed']} outside_fail={s['outside_canvas_failures']}"
    )


@functools.lru_cache(maxsize=32)
def _threshold_lut(threshold: int) -> tuple[int, ...]:
    t = max(1, min(255, int(threshold)))
    return (0,) * t + (255,) * (256 - t)


@dataclass(frozen=True)
class CanvasRegistration:
    """Registered editable canvas safe rectangle excluding rulers, chrome, and toolbars."""

    canvas_id: str
    frame_id: str
    hwnd: int
    safe_rect: RectPx
    zoom_percent: float = 100.0
    brush_radius_px: int = 3


@dataclass(frozen=True)
class InkScore:
    """Objective rasterized verification metrics comparing actual new ink against reference paths."""

    coverage: float  # 0.0 .. 1.0 (reference centerline points covered by observed ink)
    stray_ratio: float  # 0.0 .. 1.0 (observed ink outside dilated reference corridor)
    new_ink_pixels: int
    reference_points: int
    outside_canvas_pixels: int
    passed: bool


def score_drawn_ink(
    before_rgb: Image.Image,
    after_rgb: Image.Image,
    reference_polylines_px: Sequence[Sequence[tuple[int, int]]],
    *,
    safe_rect: RectPx,
    origin_offset: tuple[int, int] = (0, 0),
    brush_radius_px: int = 3,
    ink_diff_threshold: int = 24,
    min_coverage: float = 0.98,
    max_stray_ratio: float = 0.02,
) -> InkScore:
    """Score observed new ink against rasterized reference polylines with brush-aware tolerance.

    Coverage = reference centerline points within `(brush_radius + 2 px)` of observed new ink / all reference points.
    Stray    = new ink pixels outside dilated reference corridor / all new ink pixels.
    """
    if before_rgb.size != after_rgb.size:
        raise ValueError(
            f"before_rgb ({before_rgb.size}) and after_rgb ({after_rgb.size}) must have identical dimensions."
        )
    w, h = before_rgb.size
    if w <= 0 or h <= 0:
        raise ValueError(f"Canvas capture must have positive dimensions, got {w}x{h}.")

    ox, oy = int(origin_offset[0]), int(origin_offset[1])
    radius = max(0, int(brush_radius_px))
    before_conv = before_rgb if before_rgb.mode == "RGB" else before_rgb.convert("RGB")
    after_conv = after_rgb if after_rgb.mode == "RGB" else after_rgb.convert("RGB")

    diff_gray = ImageChops.difference(before_conv, after_conv).convert("L")
    ink_mask = diff_gray.point(_threshold_lut(ink_diff_threshold))

    # Dilate observed ink by (brush_radius + 2 px) using fast chained MaxFilter passes
    tol = max(2, radius + 2)
    dilated_ink = ink_mask
    rem = min(7, tol)
    while rem > 0:
        step = min(3, rem)
        dilated_ink = dilated_ink.filter(ImageFilter.MaxFilter(size=step * 2 + 1))
        rem -= step
    dilated_ink_px = dilated_ink.load()

    # Build reference mask & collect all dense centerline sample points
    ref_mask = Image.new("L", (w, h), 0)
    ref_draw = ImageDraw.Draw(ref_mask)
    corridor_width = max(5, (radius + 3) * 2)
    ref_samples: list[tuple[int, int]] = []

    for poly in reference_polylines_px:
        if not poly:
            continue
        local_pts = [(int(px - ox), int(py - oy)) for px, py in poly]
        if len(local_pts) >= 2:
            ref_draw.line(local_pts, fill=255, width=corridor_width, joint="curve")
        elif len(local_pts) == 1:
            lx0, ly0 = local_pts[0]
            r_half = corridor_width // 2
            ref_draw.ellipse((lx0 - r_half, ly0 - r_half, lx0 + r_half, ly0 + r_half), fill=255)
        for idx, (lx, ly) in enumerate(local_pts):
            if 0 <= lx < w and 0 <= ly < h:
                ref_samples.append((lx, ly))
            if idx + 1 < len(local_pts):
                nx, ny = local_pts[idx + 1]
                steps = max(1, int(max(abs(nx - lx), abs(ny - ly)) // 2))
                for s in range(1, steps):
                    sx = int(round(lx + (nx - lx) * (s / steps)))
                    sy = int(round(ly + (ny - ly) * (s / steps)))
                    if 0 <= sx < w and 0 <= sy < h:
                        ref_samples.append((sx, sy))

    covered = sum(1 for (lx, ly) in ref_samples if dilated_ink_px[lx, ly] > 0)
    total_ref = len(ref_samples)
    coverage = (covered / float(total_ref)) if total_ref > 0 else 0.0

    # Measure new ink inside/outside corridor and outside safe_rect via C-level ImageChops histograms (<1ms!)
    new_ink_total = int(ink_mask.histogram()[255])
    stray_mask = ImageChops.subtract(ink_mask, ref_mask)
    stray_pixels = int(stray_mask.histogram()[255])

    sx1 = max(0, safe_rect.left - ox)
    sy1 = max(0, safe_rect.top - oy)
    sx2 = min(w, safe_rect.right - ox)
    sy2 = min(h, safe_rect.bottom - oy)
    if sx2 > sx1 and sy2 > sy1:
        inside_safe = int(ink_mask.crop((sx1, sy1, sx2, sy2)).histogram()[255])
    else:
        inside_safe = 0
    outside_canvas = max(0, new_ink_total - inside_safe)

    stray_ratio = (stray_pixels / float(new_ink_total)) if new_ink_total > 0 else 1.0
    min_cov = float(min_coverage) if math.isfinite(min_coverage) else 0.98
    max_stray = float(max_stray_ratio) if math.isfinite(max_stray_ratio) else 0.02
    passed = (
        coverage >= min_cov
        and stray_ratio <= max_stray
        and outside_canvas == 0
        and new_ink_total > 0
    )

    with _stats_lock:
        _stats["scores_computed"] += 1
        if passed:
            _stats["scores_passed"] += 1
        else:
            _stats["scores_failed"] += 1
            if outside_canvas > 0:
                _stats["outside_canvas_failures"] += 1

    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            "canvas.score_drawn_ink: passed=%s coverage=%.4f stray=%.4f new_ink=%d outside=%d",
            passed,
            coverage,
            stray_ratio,
            new_ink_total,
            outside_canvas,
        )

    return InkScore(
        coverage=round(coverage, 4),
        stray_ratio=round(stray_ratio, 4),
        new_ink_pixels=new_ink_total,
        reference_points=total_ref,
        outside_canvas_pixels=outside_canvas,
        passed=passed,
    )
