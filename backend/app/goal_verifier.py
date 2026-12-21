"""Explicit goal-level predicate verification (Sol Delivery 2).

Separates intermediate action receipts from final goal completion:
- One prior verified click, a wait, a screenshot, pointer motion, an unrelated pixel delta,
  or a model saying "Done." NEVER constitutes goal completion on its own.
- Read-only goals can succeed with zero mutations when their predicate is directly observed.
- Every verification returns a typed `GoalVerdict` linking explicit evidence IDs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from .surfaces.base import Evidence, EvidenceOutcome

GoalOutcomeState = Literal["succeeded", "partial", "needs_user", "failed"]


@dataclass(frozen=True)
class GoalSpec:
    """Explicit goal specification created BEFORE execution starts."""

    goal_text: str
    read_only: bool = False
    required_predicates: tuple[str, ...] = ()
    forbid_submission: bool = False


@dataclass(frozen=True)
class GoalVerdict:
    """Objective verdict computed strictly from independent evidence (never model assertion alone)."""

    satisfied: bool
    state: GoalOutcomeState
    stopped_reason: str | None
    summary: str
    evidence_ids: tuple[str, ...] = ()
    missing_predicates: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)


def infer_goal_spec(goal_text: str) -> GoalSpec:
    """Derive a structured `GoalSpec` from the user's goal before any action is dispatched."""
    low = goal_text.lower()
    read_only = any(
        k in low
        for k in (
            "what is on",
            "read the",
            "check if",
            "is there",
            "tell me what",
            "show me what",
            "inspect",
        )
    ) and not any(k in low for k in ("click", "open", "draw", "type", "send", "select", "search", "fill"))
    forbid_submit = (not read_only) and any(
        k in low for k in ("without sending", "do not send", "don't send", "no send", "before sending", "open review", "review")
    )
    preds: list[str] = []
    if "review" in low:
        preds.append("review_visible")
    if "draw" in low or "sketch" in low or "paint" in low:
        preds.append("ink_verified")
    if "select" in low or "choose" in low:
        preds.append("target_selected")
    if forbid_submit:
        preds.append("no_submission")
    return GoalSpec(
        goal_text=goal_text,
        read_only=read_only,
        required_predicates=tuple(preds),
        forbid_submission=forbid_submit,
    )


def evaluate_goal_evidence(
    spec: GoalSpec,
    evidences: list[Evidence],
    *,
    issued_mutations: int,
    uncertain_actions: int = 0,
    public_text: str = "",
) -> GoalVerdict:
    """Evaluate whether collected independent `Evidence` satisfies `GoalSpec`."""
    verified_kinds: set[str] = set()
    contradicted_kinds: set[str] = set()
    ev_ids: list[str] = []

    for ev in evidences:
        outcome: EvidenceOutcome = ev.outcome
        if outcome in ("verified", "already_satisfied"):
            verified_kinds.add(ev.predicate.kind)
            ev_ids.append(ev.evidence_id)
        elif outcome == "contradicted":
            contradicted_kinds.add(ev.predicate.kind)

    if contradicted_kinds:
        return GoalVerdict(
            satisfied=False,
            state="failed" if issued_mutations == 0 else "partial",
            stopped_reason="predicate_contradicted",
            summary=f"Observed state contradicted expected goal predicate(s): {', '.join(sorted(contradicted_kinds))}.",
            evidence_ids=tuple(ev_ids),
            missing_predicates=tuple(sorted(contradicted_kinds)),
        )

    if uncertain_actions > 0:
        return GoalVerdict(
            satisfied=False,
            state="partial",
            stopped_reason="uncertain_effect",
            summary="Stopped with uncertain action effects; verify state before continuing.",
            evidence_ids=tuple(ev_ids),
        )

    if spec.required_predicates:
        missing = [p for p in spec.required_predicates if p not in verified_kinds]
        if missing:
            return GoalVerdict(
                satisfied=False,
                state="partial" if issued_mutations > 0 else "needs_user",
                stopped_reason="missing_goal_evidence",
                summary=public_text or f"Goal not confirmed complete; missing verified evidence for: {', '.join(missing)}.",
                evidence_ids=tuple(ev_ids),
                missing_predicates=tuple(missing),
            )
        return GoalVerdict(
            satisfied=True,
            state="succeeded",
            stopped_reason=None,
            summary=public_text or f"Verified goal predicates: {', '.join(spec.required_predicates)}.",
            evidence_ids=tuple(ev_ids),
        )

    # Read-only goal with direct observed evidence
    if spec.read_only and verified_kinds:
        return GoalVerdict(
            satisfied=True,
            state="succeeded",
            stopped_reason=None,
            summary=public_text or "Observed requested state without mutating the desktop.",
            evidence_ids=tuple(ev_ids),
        )

    # Without explicit positive evidence, NEVER claim completion from model text alone
    if not ev_ids:
        return GoalVerdict(
            satisfied=False,
            state="partial" if issued_mutations > 0 else "needs_user",
            stopped_reason="unverified_goal",
            summary=public_text or "No independent goal-completion evidence was observed.",
            evidence_ids=(),
        )

    return GoalVerdict(
        satisfied=True,
        state="succeeded",
        stopped_reason=None,
        summary=public_text or "Goal verified by independent evidence.",
        evidence_ids=tuple(ev_ids),
    )
