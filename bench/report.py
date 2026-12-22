"""Benchmark statistics: p50/p95 percentiles, Wilson CIs, and baseline regression diffs."""

from __future__ import annotations

import math
from typing import Sequence


def percentile(values: Sequence[float], pct: float) -> float:
    """Compute a linearly interpolated percentile rounded to 2 decimal places."""
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (pct / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return round(float(ordered[lo]), 2)
    frac = idx - lo
    return round(float(ordered[lo] + (ordered[hi] - ordered[lo]) * frac), 2)


def wilson_95(successes: int, total: int) -> tuple[float, float]:
    """Return 95% Wilson score confidence interval `(low, high)` in `[0.0, 1.0]`."""
    if total <= 0:
        return (0.0, 0.0)
    z = 1.959963984540054
    p = successes / float(total)
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    margin = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * total)) / total)) / denom
    return (round(max(0.0, center - margin), 4), round(min(1.0, center + margin), 4))


def format_markdown_summary(rows: list[dict[str, object]]) -> str:
    """Format suite-level replay/browser benchmark rows as a Markdown table."""
    lines = [
        "| Suite | Route | Passed | Wilson 95% CI | p50 (ms) | p95 (ms) | Notes |",
        "|---|---|---:|---|---:|---:|---|",
    ]
    for r in rows:
        lo, hi = wilson_95(int(r["passed"]), int(r["total"]))
        lines.append(
            f"| {r['suite']} | {r['route']} | {r['passed']}/{r['total']} | [{lo:.3f}, {hi:.3f}] | {r['p50_ms']} | {r['p95_ms']} | {r.get('notes', '')} |"
        )
    return "\n".join(lines)


def compare_with_baseline(
    rows: list[dict[str, object]],
    baseline_rows: list[dict[str, object]] | None,
) -> list[dict[str, object]]:
    """Annotate `real10` rows with pass/fail regression flags and latency deltas vs baseline.

    Args:
        rows: Current benchmark run rows.
        baseline_rows: Previously saved baseline rows (or `None` when none exists).

    Returns:
        New list of row dictionaries containing `baseline_delta_ms`, `baseline_label`,
        and `regression` fields.
    """
    base_map: dict[str, dict[str, object]] = {}
    if baseline_rows:
        for b in baseline_rows:
            tid = str(b.get("task_id") or b.get("suite") or "")
            if tid:
                base_map[tid] = b

    out: list[dict[str, object]] = []
    for row in rows:
        copy = dict(row)
        tid = str(copy.get("task_id") or copy.get("suite") or "")
        cur_ok = int(copy.get("passed", 0)) >= int(copy.get("total", 1))
        cur_ms = float(copy.get("p50_ms", 0.0) or 0.0)
        base = base_map.get(tid)
        if base is None:
            copy["baseline_delta_ms"] = None
            copy["baseline_label"] = "new"
            copy["regression"] = not cur_ok
        else:
            base_ok = int(base.get("passed", 0)) >= int(base.get("total", 1))
            base_ms = float(base.get("p50_ms", 0.0) or 0.0)
            delta = round(cur_ms - base_ms, 2)
            copy["baseline_delta_ms"] = delta
            if base_ok and not cur_ok:
                copy["baseline_label"] = "REGRESSION"
                copy["regression"] = True
            elif not base_ok and cur_ok:
                copy["baseline_label"] = "FIXED"
                copy["regression"] = False
            elif not cur_ok:
                copy["baseline_label"] = "STILL FAIL"
                copy["regression"] = True
            else:
                sign = "+" if delta > 0 else ""
                copy["baseline_label"] = f"{sign}{delta:.1f} ms"
                copy["regression"] = False
        out.append(copy)
    return out


def format_real10_markdown(
    rows: list[dict[str, object]],
    baseline_rows: list[dict[str, object]] | None = None,
) -> str:
    """Format the 10-task real Windows benchmark results as a readable Markdown table."""
    annotated = compare_with_baseline(rows, baseline_rows)
    lines = [
        "| Task | Category | Route | Result | Calls | Time (ms) | vs Baseline | Notes |",
        "|---|---|---|---|---:|---:|---|---|",
    ]
    total_passed = 0
    total_tasks = len(annotated)
    total_ms = 0.0
    regressions = 0
    for r in annotated:
        ok = int(r.get("passed", 0)) >= int(r.get("total", 1))
        total_passed += int(ok)
        ms = float(r.get("p50_ms", 0.0) or 0.0)
        total_ms += ms
        if r.get("regression"):
            regressions += 1
        status = "PASS" if ok else "FAIL"
        lines.append(
            f"| {r.get('task_id', r.get('suite'))} | {r.get('category', '')} | {r.get('route', '')} "
            f"| {status} | {r.get('calls', 0)} | {ms:.1f} | {r.get('baseline_label', 'n/a')} | {r.get('notes', '')} |"
        )
    lines.append("")
    lines.append(
        f"**Score:** {total_passed}/{total_tasks} passed | **Total:** {total_ms:.1f} ms | **Regressions:** {regressions}"
    )
    return "\n".join(lines)
