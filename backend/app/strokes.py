"""Vector multi-stroke cubic Bezier canvas drawing executor (`mouse_draw_strokes`, Phase 5).

Solves Paint/Figma/canvas drawing accurately and fast:
- Strict discriminated union Pydantic schema (`L` line / `C` cubic Bezier, `0..10000` canvas-local coords).
- Enforces `<= 24` strokes, `<= 256` total segments, `<= 4,096` emitted points, `<= 15 s` execution budget.
- Adaptive cubic Bezier subdivision to `<= 0.75 px` flatness, resampling at bounded spacing.
- Validates EVERY point + brush footprint stays strictly inside `safe_rect` BEFORE issuing any input!
- Renders a crisp dry-run preview PNG when `dry_run=True` (never marks task complete).
- Paced physical cursor motion with `<= 8 ms` cancellation & lease checks, releasing mouse button in `finally`.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import io
import logging
import math
import threading
import time
from typing import Annotated, Any, Callable, Literal, Union

from PIL import Image, ImageDraw
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .canvas import CanvasRegistration
from .geometry import RectPx, canvas_norm_to_pixel

logger = logging.getLogger(__name__)

ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
MAX_TOTAL_SEGMENTS = 256
MAX_EMITTED_POINTS = 4096
MAX_BATCH_DURATION_S = 15.0
FLATNESS_PX = 0.75

_stats_lock = threading.Lock()
_stats: dict[str, int] = {
    "batches_compiled": 0,
    "batches_executed": 0,
    "dry_runs": 0,
    "verified_strokes": 0,
    "uncertain_strokes": 0,
    "cancelled_batches": 0,
    "focus_aborts": 0,
    "verify_errors": 0,
}


def debug_snapshot() -> dict[str, Any]:
    """Return structured stroke-compiler & executor telemetry for testing mode."""
    with _stats_lock:
        return {"stats": dict(_stats)}


def format_debug_report() -> str:
    """Return a compact single-line testing-mode summary."""
    s = debug_snapshot()["stats"]
    return (
        f"StrokeExec compiled={s['batches_compiled']} executed={s['batches_executed']} "
        f"dry_runs={s['dry_runs']} verified={s['verified_strokes']} "
        f"uncertain={s['uncertain_strokes']} cancelled={s['cancelled_batches']} "
        f"focus_aborts={s['focus_aborts']}"
    )


class CanvasPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x: int = Field(ge=0, le=10000)
    y: int = Field(ge=0, le=10000)


class LineSegment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["L"]
    end: CanvasPoint


class CubicSegment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["C"]
    c1: CanvasPoint
    c2: CanvasPoint
    end: CanvasPoint


StrokeSegment = Annotated[Union[LineSegment, CubicSegment], Field(discriminator="kind")]


class VectorStroke(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=ID_PATTERN)
    start: CanvasPoint
    segments: list[StrokeSegment] = Field(min_length=1, max_length=64)


class MouseDrawStrokesArgs(BaseModel):
    """Exact Phase 5 `mouse_draw_strokes` schema with strict limits."""

    model_config = ConfigDict(extra="forbid")

    frame_id: str = Field(pattern=ID_PATTERN)
    canvas_id: str = Field(pattern=ID_PATTERN)
    strokes: list[VectorStroke] = Field(min_length=1, max_length=24)
    speed_px_s: int = Field(default=800, ge=100, le=1600)
    dry_run: bool = Field(default=False)

    @model_validator(mode="after")
    def check_limits(self) -> "MouseDrawStrokesArgs":
        seen_ids: set[str] = set()
        total_segs = 0
        for st in self.strokes:
            if st.id in seen_ids:
                raise ValueError(f"Duplicate stroke id '{st.id}'.")
            seen_ids.add(st.id)
            total_segs += len(st.segments)
        if total_segs > MAX_TOTAL_SEGMENTS:
            raise ValueError(f"Total stroke segments ({total_segs}) exceeds limit ({MAX_TOTAL_SEGMENTS}).")
        return self


@dataclass
class CompiledStroke:
    stroke_id: str
    points_px: list[tuple[int, int]]
    length_px: float


def _point_line_distance(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    denom = math.hypot(dx, dy)
    if denom < 1e-6:
        return math.hypot(p[0] - a[0], p[1] - a[1])
    return abs(dy * p[0] - dx * p[1] + b[0] * a[1] - b[1] * a[0]) / denom


def _subdivide_cubic_into(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    flatness: float,
    depth: int,
    out: list[tuple[float, float]],
) -> None:
    d1 = _point_line_distance(p1, p0, p3)
    d2 = _point_line_distance(p2, p0, p3)
    if (d1 <= flatness and d2 <= flatness) or depth >= 8:
        out.append(p3)
        return
    m01 = ((p0[0] + p1[0]) * 0.5, (p0[1] + p1[1]) * 0.5)
    m12 = ((p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5)
    m23 = ((p2[0] + p3[0]) * 0.5, (p2[1] + p3[1]) * 0.5)
    m012 = ((m01[0] + m12[0]) * 0.5, (m01[1] + m12[1]) * 0.5)
    m123 = ((m12[0] + m23[0]) * 0.5, (m12[1] + m23[1]) * 0.5)
    mid = ((m012[0] + m123[0]) * 0.5, (m012[1] + m123[1]) * 0.5)
    _subdivide_cubic_into(p0, m01, m012, mid, flatness, depth + 1, out)
    _subdivide_cubic_into(mid, m123, m23, p3, flatness, depth + 1, out)


def subdivide_cubic(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    *,
    flatness: float = FLATNESS_PX,
    depth: int = 0,
) -> list[tuple[float, float]]:
    """Adaptive De Casteljau cubic Bezier subdivision achieving `<= flatness` px deviation."""
    safe_flat = max(0.1, float(flatness)) if math.isfinite(flatness) else FLATNESS_PX
    out: list[tuple[float, float]] = []
    _subdivide_cubic_into(p0, p1, p2, p3, safe_flat, max(0, int(depth)), out)
    return out


def resample_polyline(points: list[tuple[float, float]], spacing_px: float = 4.0) -> list[tuple[int, int]]:
    """Resample polyline to bounded spacing (`<= spacing_px`) while preserving exact start & end points."""
    if not points:
        return []
    spacing = max(1.0, float(spacing_px)) if math.isfinite(spacing_px) else 4.0
    out: list[tuple[int, int]] = [(int(round(points[0][0])), int(round(points[0][1])))]
    acc = 0.0
    prev = points[0]
    for cur in points[1:]:
        seg_len = math.hypot(cur[0] - prev[0], cur[1] - prev[1])
        if seg_len < 1e-6:
            continue
        acc += seg_len
        if acc >= spacing:
            steps = max(1, math.ceil(seg_len / spacing))
            inv_steps = 1.0 / float(steps)
            dx = cur[0] - prev[0]
            dy = cur[1] - prev[1]
            for s in range(1, steps + 1):
                t = s * inv_steps
                pt = (int(round(prev[0] + dx * t)), int(round(prev[1] + dy * t)))
                if pt != out[-1]:
                    out.append(pt)
            acc = 0.0
        prev = cur
    end_pt = (int(round(points[-1][0])), int(round(points[-1][1])))
    if end_pt != out[-1]:
        out.append(end_pt)
    return out


def compile_stroke_batch(
    args: MouseDrawStrokesArgs,
    canvas: CanvasRegistration,
    *,
    spacing_px: float = 4.0,
) -> tuple[list[CompiledStroke], int, float]:
    """Compile and strictly validate all strokes inside `canvas.safe_rect` BEFORE any pointer input."""
    brush_radius = max(0, int(canvas.brush_radius_px))
    inner_safe = canvas.safe_rect.inset(brush_radius)
    if inner_safe.width <= 4 or inner_safe.height <= 4:
        raise ValueError("Canvas safe rectangle is too small for the active brush radius.")

    compiled: list[CompiledStroke] = []
    total_points = 0
    total_length = 0.0

    for st in args.strokes:
        sx, sy = canvas_norm_to_pixel(st.start.x, st.start.y, inner_safe)
        raw_pts: list[tuple[float, float]] = [(float(sx), float(sy))]
        cur = raw_pts[0]
        for seg in st.segments:
            if isinstance(seg, LineSegment):
                ex, ey = canvas_norm_to_pixel(seg.end.x, seg.end.y, inner_safe)
                end = (float(ex), float(ey))
                raw_pts.append(end)
                cur = end
            else:
                c1x, c1y = canvas_norm_to_pixel(seg.c1.x, seg.c1.y, inner_safe)
                c2x, c2y = canvas_norm_to_pixel(seg.c2.x, seg.c2.y, inner_safe)
                ex, ey = canvas_norm_to_pixel(seg.end.x, seg.end.y, inner_safe)
                end = (float(ex), float(ey))
                _subdivide_cubic_into(
                    cur, (float(c1x), float(c1y)), (float(c2x), float(c2y)), end, FLATNESS_PX, 0, raw_pts
                )
                cur = end

        pts = resample_polyline(raw_pts, spacing_px=spacing_px)
        # Strict boundary check on EVERY emitted pixel + brush footprint
        for px, py in pts:
            if not inner_safe.contains(px, py):
                raise ValueError(
                    f"Stroke '{st.id}' leaves safe canvas region at ({px},{py}) outside {inner_safe}."
                )

        length = sum(
            math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1])
            for i in range(1, len(pts))
        )
        total_points += len(pts)
        total_length += length
        compiled.append(CompiledStroke(stroke_id=st.id, points_px=pts, length_px=length))

    if total_points > MAX_EMITTED_POINTS:
        raise ValueError(f"Emitted points ({total_points}) exceeds batch limit ({MAX_EMITTED_POINTS}).")

    est_duration_s = total_length / float(args.speed_px_s)
    if est_duration_s > MAX_BATCH_DURATION_S:
        raise ValueError(
            f"Estimated drawing duration ({est_duration_s:.1f}s) exceeds {MAX_BATCH_DURATION_S:.0f}s batch cap; split strokes across batches."
        )
    with _stats_lock:
        _stats["batches_compiled"] += 1
    return compiled, total_points, est_duration_s


def render_dry_run_preview(compiled: list[CompiledStroke], safe_rect: RectPx, brush_radius_px: int = 3) -> str:
    """Render a crisp base64 PNG dry-run preview of the vector stroke batch."""
    img = Image.new("RGB", (max(64, safe_rect.width), max(64, safe_rect.height)), (250, 250, 250))
    draw = ImageDraw.Draw(img)
    width = max(2, max(0, int(brush_radius_px)) * 2)
    for st in compiled:
        rel = [(px - safe_rect.left, py - safe_rect.top) for px, py in st.points_px]
        if len(rel) >= 2:
            draw.line(rel, fill=(24, 24, 27), width=width, joint="curve")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _pace_delay(
    delay: float,
    *,
    sleep_fn: Callable[[float], None],
    cancel_event: threading.Event | None,
    check_focus_fn: Callable[[], bool] | None,
) -> bool:
    """Pace pointer motion for `delay` seconds; returns True if interrupted by cancel/focus loss."""
    if delay <= 0.0:
        return False
    if sleep_fn is time.sleep:
        end_t = time.perf_counter() + delay
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return True
            if check_focus_fn is not None and not check_focus_fn():
                return True
            rem = end_t - time.perf_counter()
            if rem <= 0.0:
                return False
            slice_s = min(0.008, rem) if check_focus_fn is not None else rem
            if cancel_event is not None:
                if cancel_event.wait(timeout=slice_s):
                    return True
            else:
                time.sleep(min(0.008, rem))
    rem = delay
    while rem > 0.0:
        if cancel_event is not None and cancel_event.is_set():
            return True
        if check_focus_fn is not None and not check_focus_fn():
            return True
        chunk = min(0.008, rem)
        sleep_fn(chunk)
        rem -= chunk
    return False


def execute_stroke_batch(
    args: MouseDrawStrokesArgs,
    canvas: CanvasRegistration,
    *,
    move_fn: Callable[[int, int], None],
    down_fn: Callable[[int, int], None],
    up_fn: Callable[[int, int], None],
    cancel_event: threading.Event | None = None,
    check_focus_fn: Callable[[], bool] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    verify_stroke_fn: Callable[[CompiledStroke], bool] | None = None,
) -> dict[str, Any]:
    """Execute compiled vector strokes with instant cancel wakeups and guaranteed button release."""
    if args.frame_id != canvas.frame_id or args.canvas_id != canvas.canvas_id:
        raise ValueError("Canvas registration is stale or mismatched.")
    t0 = time.perf_counter()
    compiled, _total_pts, _est = compile_stroke_batch(args, canvas)

    if args.dry_run:
        with _stats_lock:
            _stats["dry_runs"] += 1
        preview_b64 = render_dry_run_preview(compiled, canvas.safe_rect, canvas.brush_radius_px)
        return {
            "status": "preview",
            "verified_ids": [],
            "uncertain_ids": [],
            "remaining_ids": [c.stroke_id for c in compiled],
            "issued_points": 0,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "evidence_id": None,
            "preview_png_base64": preview_b64,
        }

    with _stats_lock:
        _stats["batches_executed"] += 1

    verified_ids: list[str] = []
    uncertain_ids: list[str] = []
    remaining_ids: list[str] = [c.stroke_id for c in compiled]
    issued_points = 0
    inv_speed = 1.0 / float(args.speed_px_s)

    for st in compiled:
        if cancel_event and cancel_event.is_set():
            with _stats_lock:
                _stats["cancelled_batches"] += 1
            return {
                "status": "cancelled",
                "verified_ids": verified_ids,
                "uncertain_ids": uncertain_ids,
                "remaining_ids": remaining_ids,
                "issued_points": issued_points,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "evidence_id": None,
            }
        if check_focus_fn and not check_focus_fn():
            with _stats_lock:
                _stats["focus_aborts"] += 1
            return {
                "status": "partial" if verified_ids else "failed",
                "verified_ids": verified_ids,
                "uncertain_ids": uncertain_ids,
                "remaining_ids": remaining_ids,
                "issued_points": issued_points,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "evidence_id": None,
                "error": "Canvas focus lost before stroke start.",
            }

        remaining_ids.pop(0)
        pts = st.points_px
        if not pts:
            continue

        button_held = False
        interrupted_mid_stroke = False
        prev = pts[0]
        try:
            move_fn(prev[0], prev[1])
            down_fn(prev[0], prev[1])
            button_held = True
            issued_points += 1

            for pt in pts[1:]:
                if (cancel_event and cancel_event.is_set()) or (check_focus_fn and not check_focus_fn()):
                    interrupted_mid_stroke = True
                    break
                delay = math.hypot(pt[0] - prev[0], pt[1] - prev[1]) * inv_speed
                if _pace_delay(
                    delay,
                    sleep_fn=sleep_fn,
                    cancel_event=cancel_event,
                    check_focus_fn=check_focus_fn,
                ):
                    interrupted_mid_stroke = True
                    break
                move_fn(pt[0], pt[1])
                issued_points += 1
                prev = pt
        finally:
            if button_held:
                up_fn(prev[0], prev[1])

        if interrupted_mid_stroke:
            uncertain_ids.append(st.stroke_id)
            cancelled = bool(cancel_event and cancel_event.is_set())
            with _stats_lock:
                _stats["uncertain_strokes"] += 1
                if cancelled:
                    _stats["cancelled_batches"] += 1
                else:
                    _stats["focus_aborts"] += 1
            return {
                "status": "cancelled" if cancelled else "partial",
                "verified_ids": verified_ids,
                "uncertain_ids": uncertain_ids,
                "remaining_ids": remaining_ids,
                "issued_points": issued_points,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "evidence_id": None,
            }

        verified = False
        if verify_stroke_fn is not None:
            try:
                verified = bool(verify_stroke_fn(st))
            except Exception as exc:
                with _stats_lock:
                    _stats["verify_errors"] += 1
                logger.warning("strokes: verify_stroke_fn failed for '%s' (%s)", st.stroke_id, exc)
                verified = False

        if verified:
            verified_ids.append(st.stroke_id)
            with _stats_lock:
                _stats["verified_strokes"] += 1
        else:
            uncertain_ids.append(st.stroke_id)
            with _stats_lock:
                _stats["uncertain_strokes"] += 1

    return {
        "status": "verified" if not uncertain_ids else "partial",
        "verified_ids": verified_ids,
        "uncertain_ids": uncertain_ids,
        "remaining_ids": [],
        "issued_points": issued_points,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "evidence_id": f"strokes_{len(verified_ids)}" if verified_ids else None,
    }
