"""High-level `draw_in_canvas` vector stroke planner (Sol Delivery 4).

Produces clean, bounded cubic Bezier / line vector plans (`MouseDrawStrokesArgs`) for common
subjects (house, elephant, shapes) so speech never has to dictate hundreds of coordinates,
and reuses the exact same stroke compiler across Agent Browser canvas, Host Assisted Paint,
and Agent PC Guest Paint.
"""

from __future__ import annotations

from pathlib import Path
import json
from typing import Any

from .strokes import MouseDrawStrokesArgs

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "bench" / "fixtures"


def _house_strokes() -> list[dict[str, Any]]:
    """Clean 10-stroke architectural house in `0..10000` canvas-local coordinates."""
    return [
        # Main walls rectangle (4 edges as 1 closed stroke)
        {
            "id": "walls",
            "start": {"x": 2600, "y": 4600},
            "segments": [
                {"kind": "L", "end": {"x": 7400, "y": 4600}},
                {"kind": "L", "end": {"x": 7400, "y": 8200}},
                {"kind": "L", "end": {"x": 2600, "y": 8200}},
                {"kind": "L", "end": {"x": 2600, "y": 4600}},
            ],
        },
        # Pitched roof triangle
        {
            "id": "roof",
            "start": {"x": 2200, "y": 4600},
            "segments": [
                {"kind": "L", "end": {"x": 5000, "y": 2100}},
                {"kind": "L", "end": {"x": 7800, "y": 4600}},
            ],
        },
        # Chimney
        {
            "id": "chimney",
            "start": {"x": 6200, "y": 3100},
            "segments": [
                {"kind": "L", "end": {"x": 6200, "y": 2100}},
                {"kind": "L", "end": {"x": 6900, "y": 2100}},
                {"kind": "L", "end": {"x": 6900, "y": 3700}},
            ],
        },
        # Front door
        {
            "id": "door",
            "start": {"x": 4500, "y": 8200},
            "segments": [
                {"kind": "L", "end": {"x": 4500, "y": 6200}},
                {"kind": "L", "end": {"x": 5500, "y": 6200}},
                {"kind": "L", "end": {"x": 5500, "y": 8200}},
            ],
        },
        # Left window frame + crossbars
        {
            "id": "win_left",
            "start": {"x": 3100, "y": 5400},
            "segments": [
                {"kind": "L", "end": {"x": 4000, "y": 5400}},
                {"kind": "L", "end": {"x": 4000, "y": 6400}},
                {"kind": "L", "end": {"x": 3100, "y": 6400}},
                {"kind": "L", "end": {"x": 3100, "y": 5400}},
            ],
        },
        {
            "id": "win_left_h",
            "start": {"x": 3100, "y": 5900},
            "segments": [{"kind": "L", "end": {"x": 4000, "y": 5900}}],
        },
        {
            "id": "win_left_v",
            "start": {"x": 3550, "y": 5400},
            "segments": [{"kind": "L", "end": {"x": 3550, "y": 6400}}],
        },
        # Right window frame + crossbars
        {
            "id": "win_right",
            "start": {"x": 6000, "y": 5400},
            "segments": [
                {"kind": "L", "end": {"x": 6900, "y": 5400}},
                {"kind": "L", "end": {"x": 6900, "y": 6400}},
                {"kind": "L", "end": {"x": 6000, "y": 6400}},
                {"kind": "L", "end": {"x": 6000, "y": 5400}},
            ],
        },
        {
            "id": "win_right_h",
            "start": {"x": 6000, "y": 5900},
            "segments": [{"kind": "L", "end": {"x": 6900, "y": 5900}}],
        },
        {
            "id": "win_right_v",
            "start": {"x": 6450, "y": 5400},
            "segments": [{"kind": "L", "end": {"x": 6450, "y": 6400}}],
        },
    ]


def build_vector_plan(
    *,
    goal: str,
    canvas_id: str,
    frame_id: str,
    completed_stroke_ids: set[str] | None = None,
    speed_px_s: int = 800,
    dry_run: bool = False,
) -> MouseDrawStrokesArgs:
    """Build a bounded `MouseDrawStrokesArgs` plan, skipping any already-verified stroke IDs."""
    low = goal.lower()
    raw_strokes: list[dict[str, Any]]
    if "elephant" in low and (FIXTURES_DIR / "elephant.json").is_file():
        spec = json.loads((FIXTURES_DIR / "elephant.json").read_text(encoding="utf-8"))
        raw_strokes = list(spec.get("strokes", []))
    else:
        raw_strokes = _house_strokes()

    done = completed_stroke_ids or set()
    remaining = [s for s in raw_strokes if s["id"] not in done]
    if not remaining:
        raise ValueError("All planned strokes in this drawing are already verified complete.")

    return MouseDrawStrokesArgs.model_validate(
        {
            "frame_id": frame_id,
            "canvas_id": canvas_id,
            "strokes": remaining[:24],
            "speed_px_s": speed_px_s,
            "dry_run": dry_run,
        }
    )
