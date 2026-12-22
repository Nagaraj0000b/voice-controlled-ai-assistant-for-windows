"""Unit tests for the v1.6.0 real 10-task everyday Windows benchmark suite (`real10`)."""

from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
BENCH_DIR = ROOT / "bench"
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

from real_tasks import load_real10_tasks, run_real10_suite
from report import compare_with_baseline, format_real10_markdown
from run import default_real10_baseline_path


def test_real10_catalog_and_shop_fixture() -> None:
    tasks = load_real10_tasks()
    assert len(tasks) == 10
    ids = [t["id"] for t in tasks]
    assert len(set(ids)) == 10
    for idx, t in enumerate(tasks, start=1):
        assert t["id"].startswith(f"T{idx:02d}_")
        assert t["prompt"].strip()
        assert t["category"].strip()
        assert t["success_criteria"].strip()

    shop_html = (BENCH_DIR / "fixtures" / "shop_filter.html").read_text(encoding="utf-8")
    assert "window.__SHOP_STATE" in shop_html
    assert "LitePad 13" in shop_html
    assert "AeroBook 14" in shop_html


def test_real10_offline_suite_passes_all_10_and_filters() -> None:
    rows = run_real10_suite(desktop=False, live=False)
    assert len(rows) == 10
    failed = [r for r in rows if r["passed"] != r["total"]]
    assert not failed, f"Offline real10 failures: {failed}"
    for r in rows:
        assert r["route"] == "offline_harness"
        assert float(r["p50_ms"]) >= 0.0

    filtered = run_real10_suite(desktop=False, live=False, task_filter="T01")
    assert len(filtered) == 1 and filtered[0]["task_id"] == "T01_notepad_poem"


def test_baseline_comparison_and_markdown_table() -> None:
    baseline = [
        {"task_id": "T01_notepad_poem", "passed": 1, "total": 1, "p50_ms": 100.0},
        {"task_id": "T02_calculator_math", "passed": 1, "total": 1, "p50_ms": 80.0},
    ]
    current = [
        {"task_id": "T01_notepad_poem", "category": "native_editor", "route": "offline_harness", "passed": 1, "total": 1, "calls": 0, "p50_ms": 75.0, "notes": "ok"},
        {"task_id": "T02_calculator_math", "category": "native_app", "route": "offline_harness", "passed": 0, "total": 1, "calls": 0, "p50_ms": 95.0, "notes": "boom"},
    ]
    annotated = compare_with_baseline(current, baseline)
    assert annotated[0]["baseline_delta_ms"] == -25.0
    assert annotated[0]["regression"] is False
    assert annotated[1]["baseline_label"] == "REGRESSION"
    assert annotated[1]["regression"] is True

    md = format_real10_markdown(current, baseline)
    assert "**Score:** 1/2 passed" in md
    assert "**Regressions:** 1" in md


def test_default_real10_baseline_path_per_mode() -> None:
    assert default_real10_baseline_path("offline").name == "real10_baseline.json"
    assert default_real10_baseline_path("desktop").name == "real10_desktop_baseline.json"
    assert default_real10_baseline_path("live").name == "real10_live_baseline.json"
