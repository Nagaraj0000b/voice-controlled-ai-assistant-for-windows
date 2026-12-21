"""Sol Delivery 2 tests: explicit goal predicates, read-only goals, and zero unearned completions."""

from __future__ import annotations

from app.goal_verifier import evaluate_goal_evidence, infer_goal_spec
from app.surfaces.base import Evidence, Predicate, SurfaceBinding


def _binding() -> SurfaceBinding:
    return SurfaceBinding(surface_id="b1", kind="browser", isolation="independent", owner_id="o1", instance_epoch=1)


def test_goal_verifier_requires_all_predicates_and_rejects_contradictions() -> None:
    spec = infer_goal_spec("Select Mira Test, choose 10 minutes and open challenge review without sending")
    assert "review_visible" in spec.required_predicates
    assert "no_submission" in spec.required_predicates
    assert spec.forbid_submission is True

    # Missing review_visible -> NOT succeeded
    v_missing = evaluate_goal_evidence(
        spec,
        [Evidence(_binding(), "e1", Predicate("no_submission"), "f1", "f2", "verified", "No submit")],
        issued_mutations=2,
        public_text="Done!",
    )
    assert v_missing.satisfied is False and v_missing.state == "partial"

    # All required predicates verified -> succeeded
    v_ok = evaluate_goal_evidence(
        spec,
        [
            Evidence(_binding(), "e1", Predicate("review_visible"), "f1", "f2", "verified", "Review visible"),
            Evidence(_binding(), "e2", Predicate("target_selected"), "f1", "f2", "verified", "Mira selected"),
            Evidence(_binding(), "e3", Predicate("no_submission"), "f1", "f2", "verified", "Zero submits"),
        ],
        issued_mutations=3,
    )
    assert v_ok.satisfied is True and v_ok.state == "succeeded" and v_ok.stopped_reason is None


def test_read_only_goal_can_succeed_with_zero_mutations_when_observed() -> None:
    spec = infer_goal_spec("Check if the review panel is visible")
    assert spec.read_only is True
    v = evaluate_goal_evidence(
        spec,
        [Evidence(_binding(), "e1", Predicate("review_visible"), "f1", "f1", "already_satisfied", "Already visible")],
        issued_mutations=0,
    )
    assert v.satisfied is True and v.state == "succeeded"
