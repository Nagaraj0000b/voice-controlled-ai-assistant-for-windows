"""Independent effect verification, masked ROI visual diffing, and stuck/oscillation detection (Phase 3).

Guarantees:
- Never treats raw unrelated pixel noise (blinking caret, taskbar clock, moving video,
  overlay ripples) as proof of an action's intended effect.
- Supports masked ROI comparison + two-sample stability verification.
- Detects no-progress repeats and A -> B -> A oscillations cleanly via deterministic
  action signatures, stopping as `stuck` instead of looping endlessly.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import logging
import math
from typing import Any, Sequence

from PIL import Image, ImageChops

from .geometry import RectPx

logger = logging.getLogger(__name__)

_DEFAULT_MAX_HISTORY = 64
_DEFAULT_MAX_SIGNATURES = 512


@dataclass(frozen=True)
class RoiDiffResult:
    mean_abs_diff: float
    changed_ratio: float
    changed: bool
    roi_fingerprint: str


def _validate_roi(roi: RectPx) -> None:
    if roi.width <= 0 or roi.height <= 0:
        raise ValueError(f"ROI must have positive dimensions, got {roi.width}x{roi.height}")


def _crop_and_mask(
    img: Image.Image,
    roi: RectPx,
    mask_rects: Sequence[RectPx] = (),
    *,
    convert_rgb: bool = False,
) -> Image.Image:
    _validate_roi(roi)
    crop = img.crop((roi.left, roi.top, roi.right, roi.bottom))
    if convert_rgb and crop.mode != "RGB":
        crop = crop.convert("RGB")
    if mask_rects:
        crop = crop.copy()
        fill: Any = (0, 0, 0) if crop.mode != "L" else 0
        for m in mask_rects:
            ix1 = max(0, m.left - roi.left)
            iy1 = max(0, m.top - roi.top)
            ix2 = min(crop.width, m.right - roi.left)
            iy2 = min(crop.height, m.bottom - roi.top)
            if ix2 > ix1 and iy2 > iy1:
                crop.paste(fill, (ix1, iy1, ix2, iy2))
    return crop


def _fingerprint_from_masked_crop(masked_crop: Image.Image) -> str:
    tiny = masked_crop.convert("L").resize((32, 32), Image.Resampling.BILINEAR)
    # Quantize to 16 luminance buckets to ignore 1-LSB JPEG/dither jitter
    quant = bytes(b >> 4 for b in tiny.tobytes())
    return hashlib.sha256(quant).hexdigest()[:16]


def compute_roi_fingerprint(img: Image.Image, roi: RectPx, mask_rects: Sequence[RectPx] = ()) -> str:
    """Compute a fast perceptual hash of `roi` (excluding masked dynamic subregions)."""
    crop = _crop_and_mask(img, roi, mask_rects=mask_rects, convert_rgb=False)
    return _fingerprint_from_masked_crop(crop)


def _diff_stats_l(diff_l: Image.Image, pixel_threshold: int) -> tuple[float, float]:
    """Compute `(mean_abs_diff, changed_ratio)` in O(256) via Pillow's C histogram."""
    hist = diff_l.histogram() if hasattr(diff_l, "histogram") else None
    if isinstance(hist, list) and len(hist) == 256:
        total = sum(hist)
        if total <= 0:
            return 0.0, 0.0
        weighted = sum(val * count for val, count in enumerate(hist) if count)
        mad = weighted / float(total)
        if pixel_threshold <= 0:
            changed_px = total
        elif pixel_threshold > 255:
            changed_px = 0
        else:
            changed_px = sum(hist[pixel_threshold:])
        return mad, changed_px / float(total)

    data = diff_l.tobytes()
    total = max(1, len(data))
    mad = sum(data) / float(total)
    changed_px = sum(1 for px in data if px >= pixel_threshold)
    return mad, changed_px / float(total)


def _verify_roi_internal(
    before_rgb: Image.Image,
    after_rgb: Image.Image,
    roi: RectPx,
    *,
    mask_rects: Sequence[RectPx] = (),
    pixel_threshold: int = 14,
    min_changed_ratio: float = 0.015,
    compute_fingerprint: bool = True,
) -> RoiDiffResult:
    b = _crop_and_mask(before_rgb, roi, mask_rects=mask_rects, convert_rgb=True)
    a = _crop_and_mask(after_rgb, roi, mask_rects=mask_rects, convert_rgb=True)
    if b.size != a.size:
        a = a.resize(b.size, Image.Resampling.BILINEAR)

    threshold = int(pixel_threshold)
    min_ratio = float(min_changed_ratio)
    if not math.isfinite(min_ratio) or min_ratio < 0.0:
        min_ratio = 0.0

    diff = ImageChops.difference(b, a).convert("L")
    mad, ratio = _diff_stats_l(diff, threshold)
    fp = _fingerprint_from_masked_crop(a) if compute_fingerprint else ""
    return RoiDiffResult(
        mean_abs_diff=round(mad, 3),
        changed_ratio=round(ratio, 5),
        changed=(ratio >= min_ratio),
        roi_fingerprint=fp,
    )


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
    return _verify_roi_internal(
        before_rgb,
        after_rgb,
        roi,
        mask_rects=mask_rects,
        pixel_threshold=pixel_threshold,
        min_changed_ratio=min_changed_ratio,
        compute_fingerprint=True,
    )


def is_visually_stable(sample_a: Image.Image, sample_b: Image.Image, roi: RectPx, mask_rects: Sequence[RectPx] = ()) -> bool:
    """Two-sample stability check confirming animations/transitions have settled."""
    res = _verify_roi_internal(
        sample_a,
        sample_b,
        roi,
        mask_rects=mask_rects,
        min_changed_ratio=0.005,
        compute_fingerprint=False,
    )
    return not res.changed


class StuckLoopDetector:
    """Tracks action signatures & state fingerprints to detect no-progress repeats and A->B->A oscillation."""

    def __init__(
        self,
        *,
        max_unresolved_repeats: int = 2,
        max_history: int = _DEFAULT_MAX_HISTORY,
        max_signatures: int = _DEFAULT_MAX_SIGNATURES,
    ) -> None:
        self._max_repeats = max(1, int(max_unresolved_repeats))
        self._max_signatures = max(16, int(max_signatures))
        self._sig_counts: dict[tuple[int, str, str, str, str], int] = {}
        self._state_history: deque[tuple[int, str]] = deque(maxlen=max(4, int(max_history)))
        self._total_records = 0
        self._ok_count = 0
        self._refresh_count = 0
        self._stuck_repeat_count = 0
        self._stuck_oscillation_count = 0

    def reset(self) -> None:
        """Clear accumulated signatures and state history for a fresh run."""
        self._sig_counts.clear()
        self._state_history.clear()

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
        self._total_records += 1
        rev = int(goal_revision)
        self._state_history.append((rev, roi_fingerprint))
        sig = (rev, target_id, action_norm, predicate, roi_fingerprint)

        # Detect A -> B -> A -> B oscillation within the same goal_revision
        if len(self._state_history) >= 4:
            r0, fp0 = self._state_history[-4]
            r1, fp1 = self._state_history[-3]
            r2, fp2 = self._state_history[-2]
            r3, fp3 = self._state_history[-1]
            if r0 == r1 == r2 == r3 and fp0 == fp2 and fp1 == fp3 and fp0 != fp1:
                self._stuck_oscillation_count += 1
                if logger.isEnabledFor(logging.DEBUG):
                    logger.debug(
                        "stuck_detector: oscillation detected rev=%d fp0=%s fp1=%s",
                        rev,
                        fp0,
                        fp1,
                    )
                return "stuck"

        if made_progress:
            self._ok_count += 1
            return "ok"

        count = self._sig_counts.get(sig, 0) + 1
        self._sig_counts[sig] = count
        if len(self._sig_counts) > self._max_signatures:
            oldest = next(iter(self._sig_counts))
            if oldest != sig:
                del self._sig_counts[oldest]

        if count >= self._max_repeats:
            self._stuck_repeat_count += 1
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "stuck_detector: unresolved repeat stuck rev=%d target=%s count=%d/%d",
                    rev,
                    target_id,
                    count,
                    self._max_repeats,
                )
            return "stuck"

        self._refresh_count += 1
        return "refresh_needed"

    def debug_snapshot(self) -> dict[str, Any]:
        """Return a structured diagnostic snapshot for testing-mode inspection."""
        return {
            "max_repeats": self._max_repeats,
            "tracked_signatures": len(self._sig_counts),
            "history_len": len(self._state_history),
            "total_records": self._total_records,
            "ok_count": self._ok_count,
            "refresh_count": self._refresh_count,
            "stuck_repeat_count": self._stuck_repeat_count,
            "stuck_oscillation_count": self._stuck_oscillation_count,
        }

    def format_debug_report(self) -> str:
        """Return a compact single-line testing-mode summary."""
        s = self.debug_snapshot()
        return (
            f"StuckLoopDetector records={s['total_records']} ok={s['ok_count']} "
            f"refresh={s['refresh_count']} stuck_repeat={s['stuck_repeat_count']} "
            f"stuck_osc={s['stuck_oscillation_count']} sigs={s['tracked_signatures']}"
        )
