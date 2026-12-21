"""Benchmark statistics: p50/p95 percentiles and 95% Wilson confidence intervals (Phase 6)."""

from __future__ import annotations

import math
from typing import Sequence


def percentile(values: Sequence[float], pct: float) -> float:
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
