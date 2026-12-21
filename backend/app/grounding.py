"""Precision native-crop & Set-of-Mark (SoM) grounding pass for small/ambiguous targets (Phase 3).

When a target is smaller than 24 physical px, sits near a boundary, or has multiple
overlapping candidates, extracts a native 256..384 px crop with context, renders
non-overlapping numbered marks strictly on an in-memory copy, and validates target ID
membership + interior hit-testing before allowing input.
"""

from __future__ import annotations

from dataclasses import dataclass
import io
from typing import Sequence

from PIL import Image, ImageDraw, ImageFont

from .geometry import RectPx


@dataclass(frozen=True)
class GroundedCandidate:
    target_id: str
    label: str
    role: str
    bounds: RectPx

    @property
    def center(self) -> tuple[int, int]:
        return (self.bounds.left + self.bounds.width // 2, self.bounds.top + self.bounds.height // 2)

    @property
    def is_small(self) -> bool:
        return self.bounds.width < 24 or self.bounds.height < 24


@dataclass(frozen=True)
class PrecisionCropPacket:
    frame_id: str
    crop_rect_px: RectPx
    candidate_ids: tuple[str, ...]
    marked_png_bytes: bytes
    clean_png_bytes: bytes


def needs_precision_pass(
    target_px: tuple[int, int],
    candidates: Sequence[GroundedCandidate],
    *,
    small_threshold_px: int = 24,
) -> bool:
    """Return True if a candidate is tiny (<24px), overlapping, or close to a control boundary."""
    tx, ty = target_px
    hits = [c for c in candidates if c.bounds.contains(tx, ty)]
    if len(hits) > 1:
        return True
    if len(hits) == 1:
        b = hits[0].bounds
        if b.width < small_threshold_px or b.height < small_threshold_px:
            return True
        edge_dist = min(tx - b.left, b.right - 1 - tx, ty - b.top, b.bottom - 1 - ty)
        if edge_dist <= 3:
            return True
    return False


def build_precision_crop(
    *,
    frame_id: str,
    full_rgb: Image.Image,
    monitor_rect: RectPx,
    focus_px: tuple[int, int],
    candidates: Sequence[GroundedCandidate],
    crop_size: int = 320,
) -> PrecisionCropPacket:
    """Create a native-resolution `256..384 px` crop + in-memory numbered SoM overlay copy."""
    size = max(256, min(384, int(crop_size)))
    half = size // 2
    rel_fx = focus_px[0] - monitor_rect.left
    rel_fy = focus_px[1] - monitor_rect.top

    x1 = max(0, min(full_rgb.width - size, rel_fx - half))
    y1 = max(0, min(full_rgb.height - size, rel_fy - half))
    x2 = min(full_rgb.width, x1 + size)
    y2 = min(full_rgb.height, y1 + size)

    clean_crop = full_rgb.crop((x1, y1, x2, y2))
    marked_crop = clean_crop.copy()
    draw = ImageDraw.Draw(marked_crop)
    font = ImageFont.load_default()

    crop_phys = RectPx(monitor_rect.left + x1, monitor_rect.top + y1, x2 - x1, y2 - y1)
    in_crop_ids: list[str] = []
    occupied_badges: list[tuple[int, int, int, int]] = []

    for idx, cand in enumerate(candidates, start=1):
        # Include candidates whose center falls inside the crop
        cx, cy = cand.center
        if not crop_phys.contains(cx, cy):
            continue
        in_crop_ids.append(cand.target_id)
        bx1 = max(0, cand.bounds.left - crop_phys.left)
        by1 = max(0, cand.bounds.top - crop_phys.top)
        bx2 = min(crop_phys.width - 1, cand.bounds.right - crop_phys.left)
        by2 = min(crop_phys.height - 1, cand.bounds.bottom - crop_phys.top)
        draw.rectangle([bx1, by1, bx2, by2], outline=(34, 211, 238), width=2)

        tag = str(idx)
        badge = (bx1, max(0, by1 - 14), bx1 + 18, max(14, by1))
        # Shift vertically if overlapping an existing badge
        while any(not (badge[2] <= o[0] or badge[0] >= o[2] or badge[3] <= o[1] or badge[1] >= o[3]) for o in occupied_badges):
            badge = (badge[0], min(crop_phys.height - 14, badge[1] + 15), badge[2], min(crop_phys.height, badge[3] + 15))
        occupied_badges.append(badge)
        draw.rectangle(list(badge), fill=(17, 17, 19), outline=(250, 204, 21), width=1)
        draw.text((badge[0] + 4, badge[1] + 2), tag, fill=(250, 204, 21), font=font)

    clean_buf = io.BytesIO()
    clean_crop.save(clean_buf, format="PNG")
    marked_buf = io.BytesIO()
    marked_crop.save(marked_buf, format="PNG")

    return PrecisionCropPacket(
        frame_id=frame_id,
        crop_rect_px=crop_phys,
        candidate_ids=tuple(in_crop_ids),
        marked_png_bytes=marked_buf.getvalue(),
        clean_png_bytes=clean_buf.getvalue(),
    )


def resolve_candidate_interior(
    target_id: str,
    packet: PrecisionCropPacket,
    candidates: Sequence[GroundedCandidate],
) -> tuple[int, int]:
    """Validate frame-bound target membership and return verified interior pixel coordinates."""
    if target_id not in packet.candidate_ids:
        raise ValueError(f"Target ID '{target_id}' is not a member of precision crop '{packet.frame_id}'.")
    for c in candidates:
        if c.target_id == target_id:
            cx, cy = c.center
            if not c.bounds.contains(cx, cy):
                raise ValueError(f"Candidate '{target_id}' has degenerate bounds.")
            return cx, cy
    raise ValueError(f"Candidate '{target_id}' no longer exists.")
