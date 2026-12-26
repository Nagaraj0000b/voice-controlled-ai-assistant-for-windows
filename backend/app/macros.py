"""Bounded deterministic macros and stop-on-change batch execution (Phase 5).

Executes validated `act_batch` (1..4 actions, `stop_on_change=True`) sequentially,
re-resolving each target before dispatch and halting immediately on layout/focus change,
modal popup, policy confirmation, cancellation, driver exception, or failed predicate.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from .browser_targets import ActBatchArgs, StructuredAction

logger = logging.getLogger(__name__)

_OK_STEP_STATUSES: frozenset[str] = frozenset({"verified", "already_satisfied"})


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
    """Execute 1..4 structured actions with mandatory `stop_on_change` and fault-preserving step logs."""
    started = time.perf_counter()
    actions = list(getattr(batch, "actions", ()) or ())
    total = len(actions)
    if total == 0:
        return MacroResult("failed", 0, 0, [], "empty_batch")

    steps_out: list[dict[str, Any]] = []
    try:
        initial_ctx = context_fingerprint()
    except Exception as exc:
        logger.warning("macros.initial_context_fingerprint_failed error=%s", exc)
        return MacroResult("failed", 0, total, [], f"context_fingerprint_error: {exc}")

    stop_on_change = bool(getattr(batch, "stop_on_change", True))

    for idx, act in enumerate(actions):
        if cancel_event is not None and cancel_event.is_set():
            return MacroResult("cancelled", len(steps_out), total, steps_out, "cancelled")

        # Re-check context before subsequent batch items
        if idx > 0 and stop_on_change:
            try:
                cur_ctx = context_fingerprint()
            except Exception as exc:
                logger.warning("macros.context_fingerprint_failed step=%d error=%s", idx, exc)
                return MacroResult("stopped_on_change", len(steps_out), total, steps_out, "context_fingerprint_error")
            if cur_ctx != initial_ctx:
                return MacroResult("stopped_on_change", len(steps_out), total, steps_out, "context_changed_mid_batch")
            if cancel_event is not None and cancel_event.is_set():
                return MacroResult("cancelled", len(steps_out), total, steps_out, "cancelled")

        try:
            res = run_one(act)
        except Exception as exc:
            logger.exception("macros.step_exception step=%d op=%s", idx, getattr(act, "op", "?"))
            steps_out.append(
                {
                    "index": idx,
                    "op": getattr(act, "op", ""),
                    "target_id": getattr(act, "target_id", None),
                    "status": "error",
                    "error": str(exc),
                }
            )
            return MacroResult("partial" if idx > 0 else "failed", idx, total, steps_out, str(exc))

        if not isinstance(res, dict):
            err = f"Step {idx} returned non-dict result ({type(res).__name__})."
            steps_out.append(
                {
                    "index": idx,
                    "op": getattr(act, "op", ""),
                    "target_id": getattr(act, "target_id", None),
                    "status": "error",
                    "error": err,
                }
            )
            return MacroResult("partial" if idx > 0 else "failed", idx, total, steps_out, err)

        steps_out.append({"index": idx, "op": act.op, "target_id": act.target_id, **res})
        if res.get("status") not in _OK_STEP_STATUSES:
            return MacroResult(
                "partial" if idx > 0 else "failed",
                idx,
                total,
                steps_out,
                str(res.get("error") or res.get("status") or "step_failed"),
            )

    if logger.isEnabledFor(logging.DEBUG):
        logger.debug("macros.batch_verified steps=%d elapsed_ms=%.2f", total, (time.perf_counter() - started) * 1000.0)
    return MacroResult("verified", len(steps_out), total, steps_out)
