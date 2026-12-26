"""Exact multi-DPI, negative-origin, padded-crop, and canvas coordinate transforms (Phase 3).

Contracts:
- Native Desktop CU coordinates: strict integers `0..999` (rejects bools, floats, strings,
  out-of-range values). Mapping: `px = left + (x * w) // 1000`, `py = top + (y * h) // 1000`.
  On 1920x1080 at (0,0): (500,500) -> (960,540), (999,999) -> (1918,1078).
- Padded crops: maps into encoded continuous coordinates, subtracts non-negative padding,
  rejects points outside visible image, scales by `source / visible`, and floors once.
- Canvas strokes: strict integers `0..10000` mapped to `origin + round(u * (extent - 1) / 10000)`.
- Direct-tool legacy `0..1000` coordinates remain explicitly separate from Desktop `0..999`.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any


@dataclass(frozen=True)
class RectPx:
    """Physical screen rectangle preserving signed negative virtual desktop origins."""

    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    def contains(self, px: int, py: int) -> bool:
        return self.left <= px < self.right and self.top <= py < self.bottom

    def clamp_point(self, px: int, py: int) -> tuple[int, int]:
        """Clamp `(px, py)` strictly inside `[left, right-1] x [top, bottom-1]`."""
        if self.width <= 0 or self.height <= 0:
            raise ValueError("Cannot clamp point into non-positive rectangle.")
        cx = max(self.left, min(self.right - 1, int(px)))
        cy = max(self.top, min(self.bottom - 1, int(py)))
        return cx, cy

    def inset(self, margin: int) -> "RectPx":
        m = max(0, int(margin))
        nw = max(0, self.width - 2 * m)
        nh = max(0, self.height - 2 * m)
        return RectPx(self.left + m, self.top + m, nw, nh)


@dataclass(frozen=True)
class PaddingPx:
    left: int = 0
    top: int = 0
    right: int = 0
    bottom: int = 0

    def __post_init__(self) -> None:
        for field_name in ("left", "top", "right", "bottom"):
            v = getattr(self, field_name)
            if type(v) is not int or v < 0:
                raise ValueError(f"PaddingPx.{field_name} must be a non-negative integer, got {v!r}.")


def require_strict_int(value: Any, name: str, *, lo: int, hi: int) -> int:
    """Strictly require a Python `int` (never `bool`, `float`, or `str`) within `[lo, hi]`."""
    if type(value) is not int:
        raise ValueError(f"Coordinate '{name}' must be an integer in {lo}..{hi}, got {type(value).__name__}.")
    if value < lo or value > hi:
        raise ValueError(f"Coordinate '{name}'={value} is out of bounds ({lo}..{hi}).")
    return value


def require_strict_bool(value: Any, name: str) -> bool:
    """Strictly require a Python `bool` (never a string like 'false')."""
    if type(value) is not bool:
        raise ValueError(f"Field '{name}' must be a boolean, got {type(value).__name__}.")
    return value


def cu_desktop_to_pixel(x: Any, y: Any, source_rect: RectPx) -> tuple[int, int]:
    """Map strict Desktop CU integers `(0..999, 0..999)` onto physical pixels with floor semantics."""
    if source_rect.width <= 0 or source_rect.height <= 0:
        raise ValueError("Source rectangle must have positive width and height.")
    ix = require_strict_int(x, "x", lo=0, hi=999)
    iy = require_strict_int(y, "y", lo=0, hi=999)
    px = source_rect.left + (ix * source_rect.width) // 1000
    py = source_rect.top + (iy * source_rect.height) // 1000
    return px, py


def padded_crop_to_pixel(
    x: Any,
    y: Any,
    *,
    source_rect: RectPx,
    encoded_width: int,
    encoded_height: int,
    padding: PaddingPx = PaddingPx(),
) -> tuple[int, int]:
    """Map Desktop CU `(0..999)` inside a padded encoded image back to physical desktop pixels."""
    if source_rect.width <= 0 or source_rect.height <= 0:
        raise ValueError("Source rectangle must have positive dimensions.")
    if type(encoded_width) is not int or encoded_width <= 0 or type(encoded_height) is not int or encoded_height <= 0:
        raise ValueError("Encoded image dimensions must be positive integers.")
    vis_w = encoded_width - padding.left - padding.right
    vis_h = encoded_height - padding.top - padding.bottom
    if vis_w <= 0 or vis_h <= 0:
        raise ValueError("Encoded image has no positive visible region after padding.")

    ix = require_strict_int(x, "x", lo=0, hi=999)
    iy = require_strict_int(y, "y", lo=0, hi=999)

    enc_x = (ix / 1000.0) * encoded_width
    enc_y = (iy / 1000.0) * encoded_height

    rel_x = enc_x - padding.left
    rel_y = enc_y - padding.top
    if rel_x < 0.0 or rel_x >= vis_w or rel_y < 0.0 or rel_y >= vis_h:
        raise ValueError(f"Point ({ix},{iy}) falls inside image padding, outside visible region.")

    px = source_rect.left + math.floor(rel_x * (source_rect.width / float(vis_w)))
    py = source_rect.top + math.floor(rel_y * (source_rect.height / float(vis_h)))
    # Clamp single-pixel float edge strictly within [left, right-1]
    return source_rect.clamp_point(px, py)


def canvas_norm_to_pixel(u: Any, v: Any, safe_rect: RectPx) -> tuple[int, int]:
    """Map strict canvas-local coordinates `(0..10000)` into `safe_rect` physical pixels."""
    if safe_rect.width <= 0 or safe_rect.height <= 0:
        raise ValueError("Canvas safe rectangle must have positive dimensions.")
    iu = require_strict_int(u, "x", lo=0, hi=10000)
    iv = require_strict_int(v, "y", lo=0, hi=10000)
    px = safe_rect.left + int(round((iu * max(0, safe_rect.width - 1)) / 10000.0))
    py = safe_rect.top + int(round((iv * max(0, safe_rect.height - 1)) / 10000.0))
    return px, py


def _dpi_scale(dpi: int) -> float:
    if type(dpi) is bool or not isinstance(dpi, (int, float)) or not math.isfinite(dpi) or dpi <= 0:
        raise ValueError(f"dpi must be a finite positive number, got {dpi!r}.")
    return max(0.5, float(dpi) / 96.0)


def dip_to_physical(val: float, dpi: int) -> int:
    """Convert Electron DIP coordinate/size at `dpi` (e.g. 96/120/144/192) to physical pixels."""
    if type(val) is bool or not isinstance(val, (int, float)) or not math.isfinite(val):
        raise ValueError(f"val must be a finite number, got {val!r}.")
    return int(round(val * _dpi_scale(dpi)))


def physical_to_dip(val: int, dpi: int) -> float:
    """Convert physical pixels at `dpi` back to Electron DIPs."""
    if type(val) is bool or not isinstance(val, (int, float)) or not math.isfinite(val):
        raise ValueError(f"val must be a finite number, got {val!r}.")
    return val / _dpi_scale(dpi)
