"""Tests for the Hybrid AI Vector Drawing Engine (v0.7.0)."""

from __future__ import annotations

import json
from types import SimpleNamespace

from PIL import Image, ImageDraw
import pytest

from app.ai_drawing_engine import (
    DrawingPlan,
    PlanPoint,
    VectorShape,
    build_fallback_plan,
    compile_plan_to_strokes,
    detect_paint_canvas_rect,
    generate_drawing_plan,
    render_plan_to_image,
)
from app.geometry import RectPx


def test_drawing_plan_validates_and_normalizes_colors() -> None:
    plan = DrawingPlan(
        subject="custom robot",
        background_color="invalid",
        shapes=[
            VectorShape(
                id="head",
                kind="rectangle",
                points=[PlanPoint(x=3000, y=2000), PlanPoint(x=7000, y=5000)],
                stroke_color="#38bdf8",
                fill_color="bad-fill",
                stroke_width=4,
            )
        ],
    )
    assert plan.background_color == "#FFFFFF"
    assert plan.shapes[0].stroke_color == "#38BDF8"
    assert plan.shapes[0].fill_color is None


def test_generate_drawing_plan_uses_gemini_json_once() -> None:
    fake_json = json.dumps(
        {
            "subject": "rocket",
            "background_color": "#0F172A",
            "shapes": [
                {
                    "id": "body",
                    "kind": "rectangle",
                    "points": [{"x": 4200, "y": 2500}, {"x": 5800, "y": 7200}],
                    "stroke_color": "#F8FAFC",
                    "fill_color": "#E2E8F0",
                    "stroke_width": 4,
                    "closed": False,
                },
                {
                    "id": "nose",
                    "kind": "polygon",
                    "points": [{"x": 4200, "y": 2500}, {"x": 5000, "y": 1200}, {"x": 5800, "y": 2500}],
                    "stroke_color": "#991B1B",
                    "fill_color": "#EF4444",
                    "stroke_width": 4,
                    "closed": True,
                },
            ],
        }
    )

    class _FakeModels:
        def generate_content(self, **_kwargs):
            return SimpleNamespace(
                text=fake_json,
                usage_metadata=SimpleNamespace(
                    prompt_token_count=220,
                    cached_content_token_count=100,
                    candidates_token_count=140,
                    thoughts_token_count=12,
                ),
            )

    fake_client = SimpleNamespace(models=_FakeModels(), close=lambda: None)
    plan, tele = generate_drawing_plan("rocket", client=fake_client)  # type: ignore[arg-type]
    assert plan.subject == "rocket"
    assert len(plan.shapes) == 2
    assert tele["source"] == "gemini_json"
    assert tele["input_tokens"] == 220
    assert tele["cached_tokens"] == 100


def test_generate_drawing_plan_offline_fallback() -> None:
    plan, tele = generate_drawing_plan("a colorful house")
    assert tele["source"] == "fallback_local"
    assert len(plan.shapes) >= 8


def test_render_plan_to_image_produces_crisp_artwork() -> None:
    plan = build_fallback_plan("a house")
    img = render_plan_to_image(plan, width_px=640, height_px=480)
    assert img.size == (640, 480)
    assert img.mode == "RGB"
    # Image must have rich non-uniform colors (sky, grass, red roof, cream walls)
    colors = img.getcolors(maxcolors=50000)
    assert colors is None or len(colors) >= 12


def test_compile_plan_to_strokes_bounds_and_primitives() -> None:
    plan = build_fallback_plan("a car")
    batch = compile_plan_to_strokes(plan, canvas_id="c1", frame_id="f1", speed_px_s=1200)
    assert 1 <= len(batch.strokes) <= 24
    assert batch.canvas_id == "c1"
    assert batch.speed_px_s == 1200


def test_detect_paint_canvas_rect_finds_white_sheet() -> None:
    # Build synthetic 1280x800 Paint window with gray ribbon and pure white canvas interior
    img = Image.new("RGB", (1280, 800), (225, 229, 234))
    draw = ImageDraw.Draw(img)
    draw.rectangle((140, 190, 1120, 720), fill=(255, 255, 255))
    rect = detect_paint_canvas_rect(RectPx(0, 0, 1280, 800), img, 0, 0, safe_margin_px=12)
    assert rect.left >= 140
    assert rect.top >= 190
    assert rect.right <= 1120
    assert rect.bottom <= 720
    assert rect.width > 800
    assert rect.height > 400


def test_generate_drawing_plan_rejects_empty_subject() -> None:
    with pytest.raises(ValueError):
        generate_drawing_plan("   ")


def test_gemini_response_schema_strips_additional_properties_and_refs() -> None:
    """Ensure Pydantic extra='forbid' schemas sanitize cleanly for Gemini v1 REST response_schema."""
    from app.browser_agent import BrowserTurnPlan
    from app.gemini_schema import to_gemini_response_schema

    for model_cls in (DrawingPlan, BrowserTurnPlan):
        schema = to_gemini_response_schema(model_cls)
        blob = json.dumps(schema)
        assert "additionalProperties" not in blob
        assert "additional_properties" not in blob
        assert "$ref" not in blob
        assert "$defs" not in blob
        assert "maxItems" not in blob
        assert "minItems" not in blob


def test_drawing_plan_clamps_out_of_range_stroke_width_coords_and_points() -> None:
    """Gemini output with stroke_width=24, out-of-range coords, or >24 points must clamp cleanly."""
    plan = DrawingPlan.model_validate(
        {
            "subject": "simple house",
            "background_color": "#E0F2FE",
            "extra_llm_note": "ignored cleanly",
            "shapes": [
                {
                    "id": "walls",
                    "kind": "polyline",
                    "points": [{"x": -50, "y": 10200}] + [{"x": i * 300, "y": 5000} for i in range(30)],
                    "stroke_color": "#1E293B",
                    "fill_color": "#FEF3C7",
                    "stroke_width": 24,
                    "closed": True,
                }
            ],
        }
    )
    assert plan.shapes[0].stroke_width == 14
    assert len(plan.shapes[0].points) == 24
    assert plan.shapes[0].points[0].x == 0
    assert plan.shapes[0].points[0].y == 10000
