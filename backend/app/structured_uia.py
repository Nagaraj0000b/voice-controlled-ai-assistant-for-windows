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

from typing import Any

from PIL import Image, ImageDraw, ImageFont


def _element_key(entry: dict[str, Any]) -> tuple[str, str, str]:
    """Build a stable semantic identity key for diffing two UIA snapshots."""
    name = str(entry.get("name") or "").strip().lower()
    ctrl_type = str(entry.get("type") or "control").strip().lower()
    auto_id = str(entry.get("automation_id") or "").strip().lower()
    return (name, ctrl_type, auto_id)


def _format_label(entry: dict[str, Any]) -> str:
    """Return a short human-readable element label for diff summaries."""
    name = str(entry.get("name") or "(unnamed)").strip()[:48]
    ctrl_type = str(entry.get("type") or "control").strip()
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
    if not elements:
        return "", ""

    cap = max(1, int(max_items))
    controls: list[str] = []
    shortcuts: list[str] = []
    seen_shortcuts: set[str] = set()

    for idx, el in enumerate(elements, start=1):
        raw_name = str(el.get("name") or "").strip()
        if not raw_name:
            continue
        short_name = raw_name[:44]
        ctrl_type = str(el.get("type") or "control").strip()
        accel = str(el.get("accelerator_key") or "").strip()

        if len(controls) < cap:
            x = el.get("x")
            y = el.get("y")
            meta_parts: list[str] = [ctrl_type]
            if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                meta_parts.append(f"@({int(round(x))},{int(round(y))})")
            if accel:
                meta_parts.append(accel[:24])
            controls.append(f"#{idx} {short_name} [{' '.join(meta_parts)}]")

        if accel and len(shortcuts) < 12:
            sc_key = f"{short_name.lower()}={accel.lower()}"
            if sc_key not in seen_shortcuts:
                seen_shortcuts.add(sc_key)
                shortcuts.append(f"{short_name}={accel[:24]}")

    controls_line = f"Visible UIA controls: {', '.join(controls)}" if controls else ""
    shortcuts_line = f"Shortcuts: {', '.join(shortcuts)}" if shortcuts else ""
    return controls_line, shortcuts_line


def compute_uia_diff(
    before_elements: list[dict[str, Any]],
    after_elements: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute a compact semantic diff between two UIA control snapshots.

    Elements are matched by `(name.lower(), type, automation_id)`. Position shifts
    greater than 8 normalized units or pattern/value changes are reported under
    `changed`.

    Args:
        before_elements: UIA snapshot captured prior to an action.
        after_elements: UIA snapshot captured after an action.

    Returns:
        Dictionary with keys `added`, `removed`, `changed`, `changed_count`, and
        a concise single-line `summary` (max 240 chars).
    """
    before_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    after_map: dict[tuple[str, str, str], dict[str, Any]] = {}

    for el in before_elements:
        key = _element_key(el)
        if key not in before_map:
            before_map[key] = el
    for el in after_elements:
        key = _element_key(el)
        if key not in after_map:
            after_map[key] = el

    added: list[str] = []
    removed: list[str] = []
    changed: list[str] = []

    for key, el in after_map.items():
        if key not in before_map:
            added.append(_format_label(el))
            continue
        prev = before_map[key]
        bx, by = prev.get("x"), prev.get("y")
        ax, ay = el.get("x"), el.get("y")
        moved = (
            isinstance(bx, (int, float))
            and isinstance(by, (int, float))
            and isinstance(ax, (int, float))
            and isinstance(ay, (int, float))
            and (abs(ax - bx) > 8 or abs(ay - by) > 8)
        )
        pats_changed = list(prev.get("patterns") or []) != list(el.get("patterns") or [])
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


def _load_som_font(size: int = 12) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a compact readable font for Set-of-Marks badges."""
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
    canvas = rgb_image.convert("RGB").copy()
    if not elements:
        return canvas

    draw = ImageDraw.Draw(canvas)
    font = _load_som_font(12)
    img_w, img_h = canvas.size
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
    for idx, el in enumerate(elements, start=1):
        if drawn >= limit:
            break
        box: tuple[int, int, int, int] | None = None
        x = el.get("x")
        y = el.get("y")
        w = el.get("w")
        h = el.get("h")
        if (
            isinstance(x, (int, float))
            and isinstance(y, (int, float))
            and isinstance(w, (int, float))
            and isinstance(h, (int, float))
            and w > 0
            and h > 0
        ):
            cx = (float(x) / 1000.0) * img_w
            cy = (float(y) / 1000.0) * img_h
            bw = max(8.0, (float(w) / 1000.0) * img_w)
            bh = max(8.0, (float(h) / 1000.0) * img_h)
            x1 = max(0, min(img_w - 2, int(round(cx - bw / 2.0))))
            y1 = max(0, min(img_h - 2, int(round(cy - bh / 2.0))))
            x2 = max(x1 + 2, min(img_w - 1, int(round(cx + bw / 2.0))))
            y2 = max(y1 + 2, min(img_h - 1, int(round(cy + bh / 2.0))))
            box = (x1, y1, x2, y2)
        else:
            pb = el.get("pixel_bounds")
            if isinstance(pb, (list, tuple)) and len(pb) == 4:
                try:
                    x1 = max(0, min(img_w - 2, int(pb[0])))
                    y1 = max(0, min(img_h - 2, int(pb[1])))
                    x2 = max(x1 + 2, min(img_w - 1, int(pb[2])))
                    y2 = max(y1 + 2, min(img_h - 1, int(pb[3])))
                    box = (x1, y1, x2, y2)
                except (TypeError, ValueError):
                    box = None

        if box is None:
            continue

        color = palette[(idx - 1) % len(palette)]
        x1, y1, x2, y2 = box
        draw.rectangle([x1, y1, x2, y2], outline=color, width=2)

        tag = str(idx)
        bb = draw.textbbox((0, 0), tag, font=font)
        tw = max(8, bb[2] - bb[0])
        th = max(10, bb[3] - bb[1])
        bx1 = max(0, min(img_w - tw - 6, x1))
        by1 = max(0, y1 - th - 4)
        bx2 = bx1 + tw + 6
        by2 = by1 + th + 4
        draw.rectangle([bx1, by1, bx2, by2], fill=color)
        draw.text((bx1 + 3 - bb[0], by1 + 2 - bb[1]), tag, fill=(255, 255, 255), font=font)
        drawn += 1

    return canvas
