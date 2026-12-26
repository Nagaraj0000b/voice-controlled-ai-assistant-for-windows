"""High-level `draw_in_canvas` vector stroke planner (Sol Delivery 4).

Produces clean, bounded cubic Bezier / line vector plans (`MouseDrawStrokesArgs`) for common
subjects (house, elephant, shapes) so speech never has to dictate hundreds of coordinates,
and reuses the exact same stroke compiler across Agent Browser canvas, Host Assisted Paint,
and Agent PC Guest Paint.
"""

from __future__ import annotations

from collections.abc import Collection
import copy
import json
import logging
from pathlib import Path
import re
import threading
from typing import Any

from .strokes import MAX_TOTAL_SEGMENTS, MouseDrawStrokesArgs

logger = logging.getLogger(__name__)

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "bench" / "fixtures"
MAX_BATCH_STROKES = 24
MIN_SPEED_PX_S = 100
MAX_SPEED_PX_S = 1600
_ELEPHANT_RE = re.compile(r"\belephants?\b", re.IGNORECASE)

_cache_lock = threading.Lock()
_fixture_cache: dict[Path, tuple[int, int, tuple[dict[str, Any], ...]]] = {}
_stats: dict[str, int] = {
    "plans_built": 0,
    "fixture_cache_hits": 0,
    "fixture_cache_misses": 0,
    "fixture_fallbacks": 0,
    "strokes_skipped_done": 0,
    "strokes_truncated": 0,
    "all_done_errors": 0,
}


def debug_snapshot() -> dict[str, Any]:
    """Return a structured diagnostic snapshot for testing-mode inspection."""
    with _cache_lock:
        return {
            "cached_fixtures": len(_fixture_cache),
            "fixtures_dir": str(FIXTURES_DIR),
            "stats": dict(_stats),
        }


def format_debug_report() -> str:
    """Return a compact single-line testing-mode summary."""
    snap = debug_snapshot()
    st = snap["stats"]
    return (
        f"StrokePlanner plans={st['plans_built']} "
        f"cache_hits={st['fixture_cache_hits']} cache_misses={st['fixture_cache_misses']} "
        f"fallbacks={st['fixture_fallbacks']} skipped={st['strokes_skipped_done']} "
        f"truncated={st['strokes_truncated']}"
    )


def clear_fixture_cache() -> None:
    """Clear cached vector fixtures (useful in tests)."""
    with _cache_lock:
        _fixture_cache.clear()


def _load_fixture_strokes(path: Path) -> list[dict[str, Any]] | None:
    """Load and cache fixture strokes keyed by `(mtime_ns, size)`, returning deep copies."""
    try:
        st = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None

    sig = (st.st_mtime_ns, st.st_size)
    with _cache_lock:
        cached = _fixture_cache.get(path)
        if cached is not None and cached[0] == sig[0] and cached[1] == sig[1]:
            _stats["fixture_cache_hits"] += 1
            return [copy.deepcopy(item) for item in cached[2]]
        _stats["fixture_cache_misses"] += 1

    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("stroke_planner: failed to load fixture %s (%s); falling back", path.name, exc)
        return None

    raw = spec.get("strokes") if isinstance(spec, dict) else None
    if not isinstance(raw, list) or not raw:
        logger.warning("stroke_planner: fixture %s has no valid strokes list; falling back", path.name)
        return None

    valid_entries = tuple(
        copy.deepcopy(item)
        for item in raw
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip()
    )
    if not valid_entries:
        return None

    with _cache_lock:
        _fixture_cache[path] = (sig[0], sig[1], valid_entries)
    return [copy.deepcopy(item) for item in valid_entries]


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
    completed_stroke_ids: Collection[str] | None = None,
    speed_px_s: int = 800,
    dry_run: bool = False,
) -> MouseDrawStrokesArgs:
    """Build a bounded `MouseDrawStrokesArgs` plan, skipping any already-verified stroke IDs."""
    goal_text = str(goal or "")
    raw_strokes: list[dict[str, Any]] | None = None
    subject = "house"
    if _ELEPHANT_RE.search(goal_text):
        raw_strokes = _load_fixture_strokes(FIXTURES_DIR / "elephant.json")
        if raw_strokes is not None:
            subject = "elephant"
        else:
            with _cache_lock:
                _stats["fixture_fallbacks"] += 1
    if raw_strokes is None:
        raw_strokes = _house_strokes()

    done = frozenset(completed_stroke_ids) if completed_stroke_ids else frozenset()
    remaining: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    skipped_done = 0
    for s in raw_strokes:
        sid = s.get("id")
        if not isinstance(sid, str) or sid in seen_ids:
            continue
        seen_ids.add(sid)
        if sid in done:
            skipped_done += 1
            continue
        remaining.append(s)

    if not remaining:
        with _cache_lock:
            _stats["all_done_errors"] += 1
            _stats["strokes_skipped_done"] += skipped_done
        raise ValueError("All planned strokes in this drawing are already verified complete.")

    # Bound both stroke count (<= 24) and total segment budget (<= MAX_TOTAL_SEGMENTS)
    batch: list[dict[str, Any]] = []
    seg_total = 0
    for s in remaining:
        if len(batch) >= MAX_BATCH_STROKES:
            break
        segs = s.get("segments")
        seg_count = len(segs) if isinstance(segs, list) else 0
        if batch and seg_total + seg_count > MAX_TOTAL_SEGMENTS:
            break
        batch.append(s)
        seg_total += seg_count

    truncated = len(remaining) - len(batch)
    clamped_speed = max(MIN_SPEED_PX_S, min(MAX_SPEED_PX_S, int(speed_px_s)))

    plan = MouseDrawStrokesArgs.model_validate(
        {
            "frame_id": frame_id,
            "canvas_id": canvas_id,
            "strokes": batch,
            "speed_px_s": clamped_speed,
            "dry_run": bool(dry_run),
        }
    )

    with _cache_lock:
        _stats["plans_built"] += 1
        _stats["strokes_skipped_done"] += skipped_done
        _stats["strokes_truncated"] += max(0, truncated)

    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            "stroke_planner: subject=%s batch=%d segs=%d skipped=%d truncated=%d speed=%d dry_run=%s",
            subject,
            len(batch),
            seg_total,
            skipped_done,
            truncated,
            clamped_speed,
            dry_run,
        )
    return plan
