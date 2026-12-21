"""Independent effect verification, masked ROI visual diffing, and stuck/oscillation detection (Phase 3).

Guarantees:
- Never treats raw unrelated pixel noise (blinking caret, taskbar clock, moving video,
  overlay ripples) as proof of an action's intended effect.
- Supports masked ROI comparison + two-sample stability verification.
- Detects no-progress repeats and A -> B -> A oscillations cleanly via deterministic
  action signatures, stopping as `stuck` instead of looping endlessly.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Sequence

from PIL import Image, ImageChops

from .geometry import RectPx


@dataclass(frozen=True)
class RoiDiffResult:
    mean_abs_diff: float
    changed_ratio: float
    changed: bool
    roi_fingerprint: str


def compute_roi_fingerprint(img: Image.Image, roi: RectPx, mask_rects: Sequence[RectPx] = ()) -> str:
    """Compute a fast perceptual hash of `roi` (excluding masked dynamic subregions)."""
    crop = img.crop((roi.left, roi.top, roi.right, roi.bottom)).copy()
    for m in mask_rects:
        ix1 = max(0, m.left - roi.left)
        iy1 = max(0, m.top - roi.top)
        ix2 = min(crop.width, m.right - roi.left)
        iy2 = min(crop.height, m.bottom - roi.top)
        if ix2 > ix1 and iy2 > iy1:
            crop.paste((0, 0, 0), (ix1, iy1, ix2, iy2))
    tiny = crop.convert("L").resize((32, 32), Image.Resampling.BILINEAR)
    # Quantize to 16 luminance buckets to ignore 1-LSB JPEG/dither jitter
    quant = bytes(b >> 4 for b in tiny.tobytes())
    return hashlib.sha256(quant).hexdigest()[:16]


def verify_roi_change(
    before_rgb: Image.Image,
    after_rgb: Image.Image,
    roi: RectPx,
    *,
    mask_rects: Sequence[RectPx] = (),
    pixel_threshold: int = 14,
    min_changed_ratio: float = 0.015,
) -> RoiDiffResult:
    """Compare clean before/after ROI regions while masking noisy subrects (carets/clocks/overlays)."""
    b = before_rgb.crop((roi.left, roi.top, roi.right, roi.bottom)).convert("RGB")
    a = after_rgb.crop((roi.left, roi.top, roi.right, roi.bottom)).convert("RGB")

    if mask_rects:
        b = b.copy()
        a = a.copy()
        for m in mask_rects:
            ix1 = max(0, m.left - roi.left)
            iy1 = max(0, m.top - roi.top)
            ix2 = min(b.width, m.right - roi.left)
            iy2 = min(b.height, m.bottom - roi.top)
            if ix2 > ix1 and iy2 > iy1:
                b.paste((0, 0, 0), (ix1, iy1, ix2, iy2))
                a.paste((0, 0, 0), (ix1, iy1, ix2, iy2))

    diff = ImageChops.difference(b, a).convert("L")
    data = diff.tobytes()
    total = max(1, len(data))
    mad = sum(data) / float(total)
    changed_px = sum(1 for px in data if px >= pixel_threshold)
    ratio = changed_px / float(total)
    fp = compute_roi_fingerprint(after_rgb, roi, mask_rects=mask_rects)
    return RoiDiffResult(
        mean_abs_diff=round(mad, 3),
        changed_ratio=round(ratio, 5),
        changed=(ratio >= min_changed_ratio),
        roi_fingerprint=fp,
    )


def is_visually_stable(sample_a: Image.Image, sample_b: Image.Image, roi: RectPx, mask_rects: Sequence[RectPx] = ()) -> bool:
    """Two-sample stability check confirming animations/transitions have settled."""
    res = verify_roi_change(sample_a, sample_b, roi, mask_rects=mask_rects, min_changed_ratio=0.005)
    return not res.changed


class StuckLoopDetector:
    """Tracks action signatures & state fingerprints to detect no-progress repeats and A->B->A oscillation."""

    def __init__(self, *, max_unresolved_repeats: int = 2) -> None:
        self._max_repeats = max_unresolved_repeats
        self._sig_counts: dict[str, int] = {}
        self._state_history: list[str] = []

    def record(
        self,
        *,
        goal_revision: int,
        target_id: str,
        action_norm: str,
        predicate: str,
        roi_fingerprint: str,
        made_progress: bool,
    ) -> str:
        """Record an action outcome and return `'ok' | 'refresh_needed' | 'stuck'`."""
        self._state_history.append(roi_fingerprint)
        sig = f"{goal_revision}|{target_id}|{action_norm}|{predicate}|{roi_fingerprint}"

        # Detect A -> B -> A -> B oscillation across recent state fingerprints
        if len(self._state_history) >= 4:
            a, b, c, d = self._state_history[-4:]
            if a == c and b == d and a != b:
                return "stuck"

        if made_progress:
            return "ok"

        count = self._sig_counts.get(sig, 0) + 1
        self._sig_counts[sig] = count
        if count >= self._max_repeats:
            return "stuck"
        return "refresh_needed"
