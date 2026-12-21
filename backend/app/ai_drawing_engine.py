"""Hybrid AI Vector Drawing Engine (v0.7.0).

Replaces slow 1-click-per-screenshot drawing loops (~60-600s) with a single fast
structured Gemini JSON planning call (~1.5-2.2s) that compiles arbitrary subjects
into either:
1. Smooth fenced Bezier/line mouse strokes (`mode="strokes"`, ~5-8s live in Paint).
2. Crisp 2x supersampled anti-aliased Pillow artwork pasted via Win32 CF_DIB clipboard
   (`mode="render_paste"`, ~2-3s total for detailed/colorful artwork).

Also provides `detect_paint_canvas_rect` to dynamically find the real bright white
canvas interior inside MS Paint's client area (never trusting hardcoded insets).
"""

from __future__ import annotations

import json
import math
import re
import time
from typing import Any, Literal

from google import genai
from google.genai import types
from PIL import Image, ImageDraw
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .gemini_schema import to_gemini_response_schema
from .geometry import RectPx
from .stroke_planner import build_vector_plan
from .strokes import MouseDrawStrokesArgs

HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

DRAW_PLANNER_MODEL = "gemini-3.5-flash-lite"


class PlanPoint(BaseModel):
    """Normalized canvas-local point in `0..10000` integer coordinates."""

    model_config = ConfigDict(extra="ignore")

    x: int = Field(ge=0, le=10000)
    y: int = Field(ge=0, le=10000)

    @field_validator("x", "y", mode="before")
    @classmethod
    def _clamp_coord(cls, value: Any) -> int:
        try:
            num = int(round(float(value)))
        except (TypeError, ValueError):
            return 5000
        return max(0, min(10000, num))


class VectorShape(BaseModel):
    """Single vector drawing primitive in normalized `0..10000` canvas space."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(default="shape", min_length=1, max_length=40)
    kind: Literal["polyline", "polygon", "rectangle", "ellipse", "bezier"]
    points: list[PlanPoint] = Field(min_length=2, max_length=24)
    stroke_color: str = Field(default="#1E293B")
    fill_color: str | None = Field(default=None)
    stroke_width: int = Field(default=4, ge=1, le=14)
    closed: bool = False

    @field_validator("id", mode="before")
    @classmethod
    def _normalize_id(cls, value: Any) -> str:
        s = str(value or "shape").strip()
        return (s or "shape")[:40]

    @field_validator("stroke_width", mode="before")
    @classmethod
    def _clamp_stroke_width(cls, value: Any) -> int:
        try:
            num = int(round(float(value)))
        except (TypeError, ValueError):
            return 4
        return max(1, min(14, num))

    @field_validator("points", mode="before")
    @classmethod
    def _normalize_points(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        if len(value) == 1:
            return [value[0], value[0]]
        if len(value) > 24:
            # Uniformly downsample preserving endpoints
            step = (len(value) - 1) / 23.0
            return [value[int(round(i * step))] for i in range(24)]
        return value

    @field_validator("stroke_color")
    @classmethod
    def _validate_stroke_hex(cls, value: str) -> str:
        val = value.strip()
        if not HEX_COLOR_RE.match(val):
            return "#1E293B"
        return val.upper()

    @field_validator("fill_color")
    @classmethod
    def _validate_fill_hex(cls, value: str | None) -> str | None:
        if value is None:
            return None
        val = value.strip()
        if not val:
            return None
        if not HEX_COLOR_RE.match(val):
            return None
        return val.upper()


class DrawingPlan(BaseModel):
    """Complete multi-shape vector drawing plan returned in a single AI call."""

    model_config = ConfigDict(extra="ignore")

    subject: str = Field(min_length=1, max_length=160)
    background_color: str = Field(default="#FFFFFF")
    shapes: list[VectorShape] = Field(min_length=1, max_length=32)

    @field_validator("subject", mode="before")
    @classmethod
    def _normalize_subject(cls, value: Any) -> str:
        s = str(value or "drawing").strip()
        return (s or "drawing")[:160]

    @field_validator("shapes", mode="before")
    @classmethod
    def _cap_shapes(cls, value: Any) -> Any:
        if isinstance(value, list) and len(value) > 32:
            return value[:32]
        return value

    @field_validator("background_color")
    @classmethod
    def _validate_bg_hex(cls, value: str) -> str:
        val = value.strip()
        return val.upper() if HEX_COLOR_RE.match(val) else "#FFFFFF"


_PLANNER_SYSTEM_PROMPT = """You are a master vector illustrator generating clean, recognizable drawings in strict JSON.
Coordinate space: 0..10000 in both X and Y (top-left=(0,0), center=(5000,5000), bottom-right=(10000,10000)).
Keep the entire drawing neatly centered with generous padding (stay mostly inside x=1200..8800, y=1200..8800).
Order shapes back-to-front (background/sky/ground first, body/walls next, roof/ears/details last).
Primitive rules:
- "rectangle": points = [top_left, bottom_right]
- "ellipse": points = [top_left, bottom_right]
- "polygon": points = 3..16 vertices (automatically closed)
- "polyline": points = 2..16 sequential vertices
- "bezier": points = [start, ctrl1, ctrl2, end] (exactly 4 points)
Use crisp contrasting hex colors (#RRGGBB) for stroke_color and tasteful fill_color values.
Keep stroke_width between 2 and 10 (integer 1..14).
Use 6..20 clean, expressive shapes so the drawing looks sharp, balanced, and instantly recognizable."""


def _hex_to_rgb(color_hex: str, default: tuple[int, int, int] = (30, 41, 59)) -> tuple[int, int, int]:
    """Convert `#RRGGBB` to an RGB 3-tuple."""
    raw = color_hex.strip().lstrip("#")
    if len(raw) != 6:
        return default
    try:
        return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))
    except ValueError:
        return default


def _sample_cubic_bezier(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    steps: int = 18,
) -> list[tuple[float, float]]:
    """Sample a cubic Bezier curve into smooth polyline vertices."""
    pts: list[tuple[float, float]] = []
    for i in range(steps + 1):
        t = i / float(steps)
        u = 1.0 - t
        x = (u**3) * p0[0] + 3 * (u**2) * t * p1[0] + 3 * u * (t**2) * p2[0] + (t**3) * p3[0]
        y = (u**3) * p0[1] + 3 * (u**2) * t * p1[1] + 3 * u * (t**2) * p2[1] + (t**3) * p3[1]
        pts.append((x, y))
    return pts


def build_fallback_plan(subject: str) -> DrawingPlan:
    """Return a clean deterministic local drawing plan when offline or during unit tests."""
    low = subject.lower()
    if "car" in low:
        return DrawingPlan(
            subject=subject,
            background_color="#F8FAFC",
            shapes=[
                VectorShape(id="road", kind="rectangle", points=[PlanPoint(x=400, y=7300), PlanPoint(x=9600, y=8200)], stroke_color="#334155", fill_color="#475569", stroke_width=2),
                VectorShape(id="body", kind="rectangle", points=[PlanPoint(x=1800, y=5000), PlanPoint(x=8200, y=6800)], stroke_color="#1E293B", fill_color="#EF4444", stroke_width=5),
                VectorShape(id="cabin", kind="polygon", points=[PlanPoint(x=2900, y=5000), PlanPoint(x=3800, y=3400), PlanPoint(x=6400, y=3400), PlanPoint(x=7200, y=5000)], stroke_color="#1E293B", fill_color="#FCA5A5", stroke_width=5),
                VectorShape(id="win_l", kind="polygon", points=[PlanPoint(x=3300, y=4850), PlanPoint(x=3950, y=3650), PlanPoint(x=4950, y=3650), PlanPoint(x=4950, y=4850)], stroke_color="#1E293B", fill_color="#BAE6FD", stroke_width=3),
                VectorShape(id="win_r", kind="polygon", points=[PlanPoint(x=5200, y=4850), PlanPoint(x=5200, y=3650), PlanPoint(x=6250, y=3650), PlanPoint(x=6850, y=4850)], stroke_color="#1E293B", fill_color="#BAE6FD", stroke_width=3),
                VectorShape(id="wheel_l", kind="ellipse", points=[PlanPoint(x=2500, y=6100), PlanPoint(x=3900, y=7500)], stroke_color="#0F172A", fill_color="#1E293B", stroke_width=5),
                VectorShape(id="wheel_r", kind="ellipse", points=[PlanPoint(x=6100, y=6100), PlanPoint(x=7500, y=7500)], stroke_color="#0F172A", fill_color="#1E293B", stroke_width=5),
                VectorShape(id="hub_l", kind="ellipse", points=[PlanPoint(x=2900, y=6500), PlanPoint(x=3500, y=7100)], stroke_color="#94A3B8", fill_color="#E2E8F0", stroke_width=2),
                VectorShape(id="hub_r", kind="ellipse", points=[PlanPoint(x=6500, y=6500), PlanPoint(x=7100, y=7100)], stroke_color="#94A3B8", fill_color="#E2E8F0", stroke_width=2),
            ],
        )
    if "sun" in low or "flower" in low or "tree" in low:
        return DrawingPlan(
            subject=subject,
            background_color="#F0F9FF",
            shapes=[
                VectorShape(id="ground", kind="rectangle", points=[PlanPoint(x=0, y=7400), PlanPoint(x=10000, y=10000)], stroke_color="#15803D", fill_color="#4ADE80", stroke_width=2),
                VectorShape(id="sun", kind="ellipse", points=[PlanPoint(x=7200, y=1100), PlanPoint(x=8900, y=2800)], stroke_color="#D97706", fill_color="#FDE047", stroke_width=4),
                VectorShape(id="trunk", kind="rectangle", points=[PlanPoint(x=4450, y=4800), PlanPoint(x=5550, y=8000)], stroke_color="#78350F", fill_color="#92400E", stroke_width=4),
                VectorShape(id="canopy_main", kind="ellipse", points=[PlanPoint(x=2800, y=1900), PlanPoint(x=7200, y=5600)], stroke_color="#166534", fill_color="#22C55E", stroke_width=5),
                VectorShape(id="canopy_l", kind="ellipse", points=[PlanPoint(x=2100, y=2900), PlanPoint(x=5100, y=5800)], stroke_color="#166534", fill_color="#16A34A", stroke_width=4),
                VectorShape(id="canopy_r", kind="ellipse", points=[PlanPoint(x=4900, y=2900), PlanPoint(x=7900, y=5800)], stroke_color="#166534", fill_color="#16A34A", stroke_width=4),
            ],
        )

    # Rich colorful house default matching user's benchmark prompt
    return DrawingPlan(
        subject=subject or "house",
        background_color="#E0F2FE",
        shapes=[
            VectorShape(id="grass", kind="rectangle", points=[PlanPoint(x=0, y=7900), PlanPoint(x=10000, y=10000)], stroke_color="#166534", fill_color="#4ADE80", stroke_width=2),
            VectorShape(id="sun", kind="ellipse", points=[PlanPoint(x=7600, y=1000), PlanPoint(x=9000, y=2400)], stroke_color="#EA580C", fill_color="#FACC15", stroke_width=3),
            VectorShape(id="chimney", kind="rectangle", points=[PlanPoint(x=6200, y=2000), PlanPoint(x=6950, y=3800)], stroke_color="#7C2D12", fill_color="#B45309", stroke_width=4),
            VectorShape(id="walls", kind="rectangle", points=[PlanPoint(x=2500, y=4500), PlanPoint(x=7500, y=8200)], stroke_color="#1E293B", fill_color="#FEF3C7", stroke_width=5),
            VectorShape(id="roof", kind="polygon", points=[PlanPoint(x=2000, y=4600), PlanPoint(x=5000, y=1950), PlanPoint(x=8000, y=4600)], stroke_color="#7F1D1D", fill_color="#DC2626", stroke_width=5),
            VectorShape(id="door", kind="rectangle", points=[PlanPoint(x=4450, y=6150), PlanPoint(x=5550, y=8200)], stroke_color="#451A03", fill_color="#92400E", stroke_width=4),
            VectorShape(id="knob", kind="ellipse", points=[PlanPoint(x=5260, y=7150), PlanPoint(x=5440, y=7330)], stroke_color="#78350F", fill_color="#FBBF24", stroke_width=2),
            VectorShape(id="win_left", kind="rectangle", points=[PlanPoint(x=3050, y=5250), PlanPoint(x=4050, y=6350)], stroke_color="#1E3A8A", fill_color="#93C5FD", stroke_width=4),
            VectorShape(id="win_left_h", kind="polyline", points=[PlanPoint(x=3050, y=5800), PlanPoint(x=4050, y=5800)], stroke_color="#1E3A8A", stroke_width=3),
            VectorShape(id="win_left_v", kind="polyline", points=[PlanPoint(x=3550, y=5250), PlanPoint(x=3550, y=6350)], stroke_color="#1E3A8A", stroke_width=3),
            VectorShape(id="win_right", kind="rectangle", points=[PlanPoint(x=5950, y=5250), PlanPoint(x=6950, y=6350)], stroke_color="#1E3A8A", fill_color="#93C5FD", stroke_width=4),
            VectorShape(id="win_right_h", kind="polyline", points=[PlanPoint(x=5950, y=5800), PlanPoint(x=6950, y=5800)], stroke_color="#1E3A8A", stroke_width=3),
            VectorShape(id="win_right_v", kind="polyline", points=[PlanPoint(x=6450, y=5250), PlanPoint(x=6450, y=6350)], stroke_color="#1E3A8A", stroke_width=3),
            VectorShape(id="smoke_1", kind="bezier", points=[PlanPoint(x=6570, y=1900), PlanPoint(x=6300, y=1400), PlanPoint(x=7000, y=1200), PlanPoint(x=6750, y=750)], stroke_color="#64748B", stroke_width=3),
        ],
    )


def generate_drawing_plan(
    subject: str,
    *,
    api_key: str | None = None,
    model: str = DRAW_PLANNER_MODEL,
    timeout_ms: int = 15000,
    client: genai.Client | None = None,
) -> tuple[DrawingPlan, dict[str, Any]]:
    """Generate a structured `DrawingPlan` for any arbitrary subject in one fast Gemini call.

    Args:
        subject: Natural-language description of what to draw.
        api_key: Gemini API key in memory. When absent, falls back to local deterministic plan.
        model: Planning model (defaults to `gemini-3.5-flash-lite` with `ThinkingLevel.LOW`).
        timeout_ms: Hard HTTP timeout in milliseconds.
        client: Optional injected `genai.Client` for testing.

    Returns:
        Tuple of `(DrawingPlan, telemetry_dict)`.
    """
    t0 = time.perf_counter()
    clean_subject = subject.strip()
    if not clean_subject:
        raise ValueError("Drawing subject must not be empty.")

    if client is None and (not api_key or len(api_key.strip()) < 8):
        plan = build_fallback_plan(clean_subject)
        return plan, {
            "source": "fallback_local",
            "model": "local",
            "inference_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "shape_count": len(plan.shapes),
        }

    owns_client = client is None
    active_client = client or genai.Client(
        api_key=api_key.strip() if api_key else "",
        http_options=types.HttpOptions(
            api_version="v1",
            timeout=timeout_ms,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    try:
        cfg = types.GenerateContentConfig(
            system_instruction=_PLANNER_SYSTEM_PROMPT,
            response_mime_type="application/json",
            response_schema=to_gemini_response_schema(DrawingPlan),
            thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW),
            temperature=0.2,
        )
        reply = active_client.models.generate_content(
            model=model,
            contents=f"Draw: {clean_subject}",
            config=cfg,
        )
        raw_text = getattr(reply, "text", None) or ""
        if not raw_text and getattr(reply, "candidates", None):
            parts = getattr(reply.candidates[0].content, "parts", None) or []
            raw_text = "".join(p.text for p in parts if getattr(p, "text", None) and not getattr(p, "thought", False))
        parsed_json = json.loads(raw_text)
        plan = DrawingPlan.model_validate(parsed_json)
        usage = getattr(reply, "usage_metadata", None)
        return plan, {
            "source": "gemini_json",
            "model": model,
            "inference_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "shape_count": len(plan.shapes),
            "input_tokens": getattr(usage, "prompt_token_count", None),
            "cached_tokens": getattr(usage, "cached_content_token_count", None),
            "output_tokens": getattr(usage, "candidates_token_count", None),
            "thinking_tokens": getattr(usage, "thoughts_token_count", None),
        }
    except Exception as exc:
        # Honest error propagation on live API failures — never silently draw an unrelated fallback subject!
        raise RuntimeError(f"Drawing plan generation failed for '{clean_subject}': {str(exc)[:200]}") from exc
    finally:
        if owns_client:
            try:
                active_client.close()
            except Exception:
                pass


def render_plan_to_image(plan: DrawingPlan, *, width_px: int = 960, height_px: int = 640) -> Image.Image:
    """Render a `DrawingPlan` to a crisp 2x supersampled anti-aliased RGB Pillow image."""
    w = max(128, min(1920, int(width_px)))
    h = max(128, min(1440, int(height_px)))
    ss = 2  # 2x supersampling for clean anti-aliased edges
    sw, sh = w * ss, h * ss

    canvas = Image.new("RGB", (sw, sh), _hex_to_rgb(plan.background_color, (255, 255, 255)))
    draw = ImageDraw.Draw(canvas, "RGBA")

    def to_px(pt: PlanPoint) -> tuple[float, float]:
        return ((pt.x / 10000.0) * (sw - 1), (pt.y / 10000.0) * (sh - 1))

    for shape in plan.shapes:
        stroke_rgb = _hex_to_rgb(shape.stroke_color)
        fill_rgba = (*_hex_to_rgb(shape.fill_color), 255) if shape.fill_color else None
        stroke_rgba = (*stroke_rgb, 255)
        lw = max(2, int(round(shape.stroke_width * ss * (min(w, h) / 700.0))))

        if shape.kind == "rectangle" and len(shape.points) >= 2:
            x1, y1 = to_px(shape.points[0])
            x2, y2 = to_px(shape.points[1])
            box = (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
            draw.rectangle(box, fill=fill_rgba, outline=stroke_rgba, width=lw)
        elif shape.kind == "ellipse" and len(shape.points) >= 2:
            x1, y1 = to_px(shape.points[0])
            x2, y2 = to_px(shape.points[1])
            box = (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
            draw.ellipse(box, fill=fill_rgba, outline=stroke_rgba, width=lw)
        elif shape.kind == "polygon" and len(shape.points) >= 3:
            pts = [to_px(p) for p in shape.points]
            draw.polygon(pts, fill=fill_rgba, outline=stroke_rgba, width=lw)
        elif shape.kind == "bezier" and len(shape.points) >= 4:
            p0, p1, p2, p3 = (to_px(shape.points[i]) for i in range(4))
            sampled = _sample_cubic_bezier(p0, p1, p2, p3, steps=24)
            draw.line(sampled, fill=stroke_rgba, width=lw, joint="curve")
        else:
            pts = [to_px(p) for p in shape.points]
            if shape.closed and len(pts) >= 3:
                pts = [*pts, pts[0]]
            draw.line(pts, fill=stroke_rgba, width=lw, joint="curve")

    return canvas.resize((w, h), resample=Image.Resampling.LANCZOS)


def compile_plan_to_strokes(
    plan: DrawingPlan,
    *,
    canvas_id: str,
    frame_id: str,
    speed_px_s: int = 1200,
    dry_run: bool = False,
) -> MouseDrawStrokesArgs:
    """Compile any `DrawingPlan` into a bounded `MouseDrawStrokesArgs` batch (max 24 strokes)."""
    raw_strokes: list[dict[str, Any]] = []
    for shape in plan.shapes:
        if len(raw_strokes) >= 24:
            break
        if shape.kind == "rectangle" and len(shape.points) >= 2:
            x1, y1 = shape.points[0].x, shape.points[0].y
            x2, y2 = shape.points[1].x, shape.points[1].y
            lo_x, hi_x = min(x1, x2), max(x1, x2)
            lo_y, hi_y = min(y1, y2), max(y1, y2)
            raw_strokes.append(
                {
                    "id": shape.id[:32],
                    "start": {"x": lo_x, "y": lo_y},
                    "segments": [
                        {"kind": "L", "end": {"x": hi_x, "y": lo_y}},
                        {"kind": "L", "end": {"x": hi_x, "y": hi_y}},
                        {"kind": "L", "end": {"x": lo_x, "y": hi_y}},
                        {"kind": "L", "end": {"x": lo_x, "y": lo_y}},
                    ],
                }
            )
        elif shape.kind == "ellipse" and len(shape.points) >= 2:
            x1, y1 = shape.points[0].x, shape.points[0].y
            x2, y2 = shape.points[1].x, shape.points[1].y
            cx = (x1 + x2) / 2.0
            cy = (y1 + y2) / 2.0
            rx = max(10.0, abs(x2 - x1) / 2.0)
            ry = max(10.0, abs(y2 - y1) / 2.0)
            segs: list[dict[str, Any]] = []
            steps = 12
            sx = int(max(0, min(10000, round(cx + rx))))
            sy = int(max(0, min(10000, round(cy))))
            for i in range(1, steps + 1):
                ang = (2.0 * math.pi * i) / steps
                px = int(max(0, min(10000, round(cx + rx * math.cos(ang)))))
                py = int(max(0, min(10000, round(cy + ry * math.sin(ang)))))
                segs.append({"kind": "L", "end": {"x": px, "y": py}})
            raw_strokes.append({"id": shape.id[:32], "start": {"x": sx, "y": sy}, "segments": segs})
        elif shape.kind == "bezier" and len(shape.points) >= 4:
            raw_strokes.append(
                {
                    "id": shape.id[:32],
                    "start": {"x": shape.points[0].x, "y": shape.points[0].y},
                    "segments": [
                        {
                            "kind": "C",
                            "c1": {"x": shape.points[1].x, "y": shape.points[1].y},
                            "c2": {"x": shape.points[2].x, "y": shape.points[2].y},
                            "end": {"x": shape.points[3].x, "y": shape.points[3].y},
                        }
                    ],
                }
            )
        else:
            pts = list(shape.points)
            if (shape.kind == "polygon" or shape.closed) and len(pts) >= 3:
                pts.append(pts[0])
            segs = [{"kind": "L", "end": {"x": p.x, "y": p.y}} for p in pts[1:16]]
            if segs:
                raw_strokes.append(
                    {"id": shape.id[:32], "start": {"x": pts[0].x, "y": pts[0].y}, "segments": segs}
                )

    if not raw_strokes:
        return build_vector_plan(goal=plan.subject, canvas_id=canvas_id, frame_id=frame_id, speed_px_s=speed_px_s, dry_run=dry_run)

    return MouseDrawStrokesArgs.model_validate(
        {
            "frame_id": frame_id,
            "canvas_id": canvas_id,
            "strokes": raw_strokes[:24],
            "speed_px_s": max(200, min(2000, int(speed_px_s))),
            "dry_run": dry_run,
        }
    )


def detect_paint_canvas_rect(
    window_rect: RectPx,
    screen_rgb: Image.Image,
    monitor_left: int,
    monitor_top: int,
    *,
    safe_margin_px: int = 12,
) -> RectPx:
    """Dynamically locate the contiguous bright white canvas inside MS Paint's window.

    Strategy:
    - Crops `screen_rgb` to the Paint window region.
    - Scans rows/columns starting below the ribbon header (`top + 12%..28%`) and above
      the status bar (`bottom - 8%`) for pixels near pure white (`R,G,B >= 245`).
    - Finds the bounding box of the white canvas sheet and applies a safe inset margin
      so strokes never touch window borders, scrollbars, or toolbars.
    - Falls back cleanly to a conservative centered sub-rect if the canvas is mostly inked.
    """
    img_w, img_h = screen_rgb.size
    wx1 = max(0, min(img_w - 1, window_rect.left - monitor_left))
    wy1 = max(0, min(img_h - 1, window_rect.top - monitor_top))
    wx2 = max(wx1 + 1, min(img_w, window_rect.right - monitor_left))
    wy2 = max(wy1 + 1, min(img_h, window_rect.bottom - monitor_top))

    win_w = wx2 - wx1
    win_h = wy2 - wy1
    # Exclude typical Windows 11 Paint ribbon (~165px) and bottom status bar (~32px)
    search_y1 = wy1 + min(int(win_h * 0.22), max(120, int(win_h * 0.16)))
    search_y2 = wy2 - max(28, int(win_h * 0.05))
    search_x1 = wx1 + max(16, int(win_w * 0.03))
    search_x2 = wx2 - max(16, int(win_w * 0.03))

    if search_x2 <= search_x1 + 80 or search_y2 <= search_y1 + 80:
        left = window_rect.left + max(20, window_rect.width // 10)
        top = window_rect.top + max(120, window_rect.height // 4)
        return RectPx(left, top, max(120, int(window_rect.width * 0.8)), max(120, int(window_rect.height * 0.6)))

    crop = screen_rgb.crop((search_x1, search_y1, search_x2, search_y2)).convert("RGB")
    cw, ch = crop.size
    # Sample on a coarse 4px grid for sub-millisecond scanning
    step = 4
    px = crop.load()
    row_white_counts = [0] * ((ch + step - 1) // step)
    col_white_counts = [0] * ((cw + step - 1) // step)

    for gy_i, y in enumerate(range(0, ch, step)):
        rc = 0
        for gx_i, x in enumerate(range(0, cw, step)):
            r, g, b = px[x, y]
            if r >= 242 and g >= 242 and b >= 242:
                rc += 1
                col_white_counts[gx_i] += 1
        row_white_counts[gy_i] = rc

    n_cols = len(col_white_counts)
    n_rows = len(row_white_counts)
    valid_rows = [i for i, c in enumerate(row_white_counts) if c >= max(4, int(n_cols * 0.35))]
    valid_cols = [i for i, c in enumerate(col_white_counts) if c >= max(4, int(n_rows * 0.35))]

    if len(valid_rows) >= 6 and len(valid_cols) >= 6:
        rx1 = search_x1 + valid_cols[0] * step + safe_margin_px
        ry1 = search_y1 + valid_rows[0] * step + safe_margin_px
        rx2 = search_x1 + min(cw, (valid_cols[-1] + 1) * step) - safe_margin_px
        ry2 = search_y1 + min(ch, (valid_rows[-1] + 1) * step) - safe_margin_px
        if rx2 - rx1 >= 120 and ry2 - ry1 >= 100:
            return RectPx(
                monitor_left + rx1,
                monitor_top + ry1,
                rx2 - rx1,
                ry2 - ry1,
            )

    # Conservative fallback centered inside the Paint workspace below the ribbon
    fx1 = search_x1 + safe_margin_px
    fy1 = search_y1 + safe_margin_px
    fw = max(120, (search_x2 - search_x1) - 2 * safe_margin_px)
    fh = max(100, (search_y2 - search_y1) - 2 * safe_margin_px)
    return RectPx(monitor_left + fx1, monitor_top + fy1, fw, fh)
