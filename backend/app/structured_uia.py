"""Pure-Python helpers for structured UIA grounding, semantic diffs, and Set-of-Marks rendering.

Strategy:
- Keep formatting compact and deterministic so `gemini-3.5-flash-lite` receives
  exact normalized control centers and keyboard accelerators without bloating tokens.
- Compute lightweight element-level diffs keyed by `(name, type, automation_id)`
  for fast verification summaries while preserving the full compact element list.
- Render Set-of-Marks bounding-box tags onto a copy of the source RGB image so the
  original capture buffer is never mutated.
"""

from __future__ import annotations

import functools
import logging
import math
import threading
from typing import Any

from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)

_stats_lock = threading.Lock()
_stats: dict[str, int] = {
    "format_calls": 0,
    "diff_calls": 0,
    "som_renders": 0,
    "som_badges_drawn": 0,
    "invalid_entries_skipped": 0,
}


def debug_snapshot() -> dict[str, Any]:
    """Return a structured diagnostic snapshot for testing-mode inspection."""
    with _stats_lock:
        return {
            "stats": dict(_stats),
            "font_cache": _load_som_font.cache_info()._asdict(),
        }


def format_debug_report() -> str:
    """Return a compact single-line testing-mode summary."""
    s = debug_snapshot()["stats"]
    return (
        f"StructuredUIA formats={s['format_calls']} diffs={s['diff_calls']} "
        f"som_renders={s['som_renders']} badges={s['som_badges_drawn']} "
        f"skipped={s['invalid_entries_skipped']}"
    )


def _clean_text(value: Any, max_len: int) -> str:
    """Collapse control chars / newlines into single spaces and bound length."""
    if value is None:
        return ""
    text = " ".join(str(value).split())
    return text[:max_len] if len(text) > max_len else text


def _finite_number(value: Any) -> float | None:
    """Return `float(value)` if it is a finite real number (excluding `bool`)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def _normalize_patterns(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, (list, tuple, set, frozenset)):
        return tuple(str(p) for p in raw)
    return ()


def _element_key(entry: dict[str, Any]) -> tuple[str, str, str]:
    """Build a stable semantic identity key for diffing two UIA snapshots."""
    name = _clean_text(entry.get("name"), 128).lower()
    ctrl_type = (_clean_text(entry.get("type"), 64) or "control").lower()
    auto_id = _clean_text(entry.get("automation_id"), 128).lower()
    return (name, ctrl_type, auto_id)


def _format_label(entry: dict[str, Any]) -> str:
    """Return a short human-readable element label for diff summaries."""
    name = _clean_text(entry.get("name"), 48) or "(unnamed)"
    ctrl_type = _clean_text(entry.get("type"), 32) or "control"
    return f"{name} [{ctrl_type}]"


def format_uia_context_lines(
    elements: list[dict[str, Any]],
    *,
    max_items: int = 20,
) -> tuple[str, str]:
    """Format UIA elements into compact control and keyboard-shortcut context lines.

    Args:
        elements: UIA control dictionaries (as returned by `UIAutomationEngine.inspect_hwnds`).
        max_items: Maximum number of controls to include in the controls summary line.

    Returns:
        Tuple `(controls_line, shortcuts_line)`. Either string may be empty when no
        matching entries are present.
    """
    with _stats_lock:
        _stats["format_calls"] += 1

    if not elements:
        return "", ""

    cap = max(1, int(max_items))
    controls: list[str] = []
    shortcuts: list[str] = []
    seen_shortcuts: set[str] = set()
    skipped = 0

    for idx, el in enumerate(elements, start=1):
        if not isinstance(el, dict):
            skipped += 1
            continue
        short_name = _clean_text(el.get("name"), 44)
        if not short_name:
            continue
        ctrl_type = _clean_text(el.get("type"), 32) or "control"
        accel = _clean_text(el.get("accelerator_key"), 24)

        if len(controls) < cap:
            x = _finite_number(el.get("x"))
            y = _finite_number(el.get("y"))
            meta_parts: list[str] = [ctrl_type]
            if x is not None and y is not None:
                meta_parts.append(f"@({int(round(x))},{int(round(y))})")
            if accel:
                meta_parts.append(accel)
            controls.append(f"#{idx} {short_name} [{' '.join(meta_parts)}]")

        if accel and len(shortcuts) < 12:
            sc_key = f"{short_name.lower()}={accel.lower()}"
            if sc_key not in seen_shortcuts:
                seen_shortcuts.add(sc_key)
                shortcuts.append(f"{short_name}={accel}")

        if len(controls) >= cap and len(shortcuts) >= 12:
            break

    if skipped:
        with _stats_lock:
            _stats["invalid_entries_skipped"] += skipped

    controls_line = f"Visible UIA controls: {', '.join(controls)}" if controls else ""
    shortcuts_line = f"Shortcuts: {', '.join(shortcuts)}" if shortcuts else ""
    return controls_line, shortcuts_line


def compute_uia_diff(
    before_elements: list[dict[str, Any]],
    after_elements: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute a compact semantic diff between two UIA control snapshots.

    Elements are matched by `(name.lower(), type, automation_id, occurrence)`.
    Position shifts greater than 8 normalized units or pattern/value changes are
    reported under `changed`.
    """
    with _stats_lock:
        _stats["diff_calls"] += 1

    before_map: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    after_map: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    before_occ: dict[tuple[str, str, str], int] = {}
    after_occ: dict[tuple[str, str, str], int] = {}
    skipped = 0

    for el in before_elements or ():
        if not isinstance(el, dict):
            skipped += 1
            continue
        base = _element_key(el)
        occ = before_occ.get(base, 0)
        before_occ[base] = occ + 1
        before_map[(*base, occ)] = el

    for el in after_elements or ():
        if not isinstance(el, dict):
            skipped += 1
            continue
        base = _element_key(el)
        occ = after_occ.get(base, 0)
        after_occ[base] = occ + 1
        after_map[(*base, occ)] = el

    if skipped:
        with _stats_lock:
            _stats["invalid_entries_skipped"] += skipped

    added: list[str] = []
    removed: list[str] = []
    changed: list[str] = []

    for key, el in after_map.items():
        prev = before_map.get(key)
        if prev is None:
            added.append(_format_label(el))
            continue
        bx = _finite_number(prev.get("x"))
        by = _finite_number(prev.get("y"))
        ax = _finite_number(el.get("x"))
        ay = _finite_number(el.get("y"))
        moved = (
            bx is not None
            and by is not None
            and ax is not None
            and ay is not None
            and (abs(ax - bx) > 8.0 or abs(ay - by) > 8.0)
        )
        pats_changed = _normalize_patterns(prev.get("patterns")) != _normalize_patterns(el.get("patterns"))
        val_changed = prev.get("value") != el.get("value")
        if moved or pats_changed or val_changed:
            changed.append(_format_label(el))

    for key, el in before_map.items():
        if key not in after_map:
            removed.append(_format_label(el))

    changed_count = len(added) + len(removed) + len(changed)
    if changed_count == 0:
        summary = "No UIA changes."
    else:
        parts: list[str] = []
        if added:
            sample = ", ".join(added[:3])
            parts.append(f"+{len(added)} ({sample})")
        if removed:
            sample = ", ".join(removed[:3])
            parts.append(f"-{len(removed)} ({sample})")
        if changed:
            sample = ", ".join(changed[:3])
            parts.append(f"~{len(changed)} ({sample})")
        summary = "; ".join(parts)[:240]

    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "changed_count": changed_count,
        "summary": summary,
    }


@functools.lru_cache(maxsize=8)
def _load_som_font(size: int = 12) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load and cache a compact readable font for Set-of-Marks badges."""
    for fname in ("segoeuib.ttf", "arialbd.ttf", "segoeui.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(fname, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def render_set_of_marks(
    rgb_image: Image.Image,
    elements: list[dict[str, Any]],
    *,
    max_marks: int = 40,
) -> Image.Image:
    """Overlay numbered bounding-box tags onto a copy of `rgb_image` for hybrid grounding.

    Supports elements carrying either normalized `0..1000` `(x, y, w, h)` center/size
    fields or explicit `pixel_bounds` `[left, top, right, bottom]` coordinates.

    Args:
        rgb_image: Source Pillow image (never mutated in-place).
        elements: UIA control dictionaries to mark with 1-based numeric tags.
        max_marks: Maximum number of badges to draw (clamped to `>= 1`).

    Returns:
        New RGB `Image.Image` annotated with numbered bounding boxes and badges.
    """
    canvas = rgb_image.copy() if rgb_image.mode == "RGB" else rgb_image.convert("RGB")
    with _stats_lock:
        _stats["som_renders"] += 1

    img_w, img_h = canvas.size
    if not elements or img_w < 3 or img_h < 3:
        return canvas

    draw = ImageDraw.Draw(canvas)
    font = _load_som_font(12)
    limit = max(1, int(max_marks))

    palette = (
        (239, 68, 68),
        (34, 197, 94),
        (59, 130, 246),
        (245, 158, 11),
        (168, 85, 247),
        (6, 182, 212),
    )

    drawn = 0
    skipped = 0
    for idx, el in enumerate(elements, start=1):
        if drawn >= limit:
            break
        if not isinstance(el, dict):
            skipped += 1
            continue
        box: tuple[int, int, int, int] | None = None
        x = _finite_number(el.get("x"))
        y = _finite_number(el.get("y"))
        w = _finite_number(el.get("w"))
        h = _finite_number(el.get("h"))
        if x is not None and y is not None and w is not None and h is not None and w > 0.0 and h > 0.0:
            cx = (x / 1000.0) * img_w
            cy = (y / 1000.0) * img_h
            bw = max(8.0, (w / 1000.0) * img_w)
            bh = max(8.0, (h / 1000.0) * img_h)
            x1 = max(0, min(img_w - 2, int(round(cx - bw / 2.0))))
            y1 = max(0, min(img_h - 2, int(round(cy - bh / 2.0))))
            x2 = max(x1 + 1, min(img_w - 1, int(round(cx + bw / 2.0))))
            y2 = max(y1 + 1, min(img_h - 1, int(round(cy + bh / 2.0))))
            box = (x1, y1, x2, y2)
        else:
            pb = el.get("pixel_bounds")
            if isinstance(pb, (list, tuple)) and len(pb) == 4:
                nums = [_finite_number(v) for v in pb]
                if all(n is not None for n in nums):
                    p0, p1, p2, p3 = nums[0], nums[1], nums[2], nums[3]
                    assert p0 is not None and p1 is not None and p2 is not None and p3 is not None
                    x1 = max(0, min(img_w - 2, int(round(p0))))
                    y1 = max(0, min(img_h - 2, int(round(p1))))
                    x2 = max(x1 + 1, min(img_w - 1, int(round(p2))))
                    y2 = max(y1 + 1, min(img_h - 1, int(round(p3))))
                    box = (x1, y1, x2, y2)

        if box is None:
            skipped += 1
            continue

        color = palette[(idx - 1) % len(palette)]
        x1, y1, x2, y2 = box
        draw.rectangle([x1, y1, x2, y2], outline=color, width=2)

        tag = str(idx)
        bb = draw.textbbox((0, 0), tag, font=font)
        tw = max(8, bb[2] - bb[0])
        th = max(10, bb[3] - bb[1])
        bx1 = max(0, min(img_w - 1, min(img_w - tw - 6, x1)))
        by1 = max(0, min(img_h - 1, y1 - th - 4))
        bx2 = max(bx1, min(img_w - 1, bx1 + tw + 6))
        by2 = max(by1, min(img_h - 1, by1 + th + 4))
        draw.rectangle([bx1, by1, bx2, by2], fill=color)
        draw.text((bx1 + 3 - bb[0], by1 + 2 - bb[1]), tag, fill=(255, 255, 255), font=font)
        drawn += 1

    with _stats_lock:
        _stats["som_badges_drawn"] += drawn
        _stats["invalid_entries_skipped"] += skipped

    return canvas
