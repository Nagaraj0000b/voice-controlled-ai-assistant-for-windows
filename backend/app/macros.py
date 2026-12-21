"""Bounded deterministic macros and stop-on-change batch execution (Phase 5).

Executes validated `act_batch` (1..4 actions, `stop_on_change=True`) sequentially,
re-resolving each target before dispatch and halting immediately on layout/focus change,
modal popup, policy confirmation, cancellation, or failed verification predicate.
"""

from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Any, Callable

from .browser_targets import ActBatchArgs, StructuredAction


@dataclass(frozen=True)
class MacroResult:
    status: str  # "verified" | "partial" | "stopped_on_change" | "cancelled" | "failed"
    completed_count: int
    total_count: int
    steps: list[dict[str, Any]]
    stop_reason: str | None = None


def execute_act_batch(
    batch: ActBatchArgs,
    *,
    run_one: Callable[[StructuredAction], dict[str, Any]],
    context_fingerprint: Callable[[], str],
    cancel_event: threading.Event | None = None,
) -> MacroResult:
    """Execute 1..4 structured actions with mandatory `stop_on_change` guarding."""
    steps_out: list[dict[str, Any]] = []
    initial_ctx = context_fingerprint()

    for idx, act in enumerate(batch.actions):
        if cancel_event and cancel_event.is_set():
            return MacroResult("cancelled", len(steps_out), len(batch.actions), steps_out, "cancelled")

        # Re-check context before subsequent batch items
        if idx > 0 and batch.stop_on_change:
            cur_ctx = context_fingerprint()
            if cur_ctx != initial_ctx:
                return MacroResult(
                    "stopped_on_change",
                    len(steps_out),
                    len(batch.actions),
                    steps_out,
                    "context_changed_mid_batch",
                )

        res = run_one(act)
        steps_out.append({"index": idx, "op": act.op, "target_id": act.target_id, **res})
        if res.get("status") not in ("verified", "already_satisfied"):
            return MacroResult(
                "partial" if idx > 0 else "failed",
                idx,
                len(batch.actions),
                steps_out,
                str(res.get("error") or res.get("status") or "step_failed"),
            )

    return MacroResult("verified", len(steps_out), len(batch.actions), steps_out)
