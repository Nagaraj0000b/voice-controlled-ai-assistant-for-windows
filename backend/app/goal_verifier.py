"""Explicit goal-level predicate verification (Sol Delivery 2).

Separates intermediate action receipts from final goal completion:
- One prior verified click, a wait, a screenshot, pointer motion, an unrelated pixel delta,
  or a model saying "Done." NEVER constitutes goal completion on its own.
- Read-only goals can succeed with zero mutations when their predicate is directly observed.
- Every verification returns a typed `GoalVerdict` linking explicit evidence IDs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Literal

from google import genai
from google.genai import types as genai_types
from pydantic import BaseModel, ConfigDict, Field

from .gemini_schema import to_gemini_response_schema
from .outcomes import scrub_sensitive_text
from .surfaces.base import Evidence, EvidenceOutcome

GoalOutcomeState = Literal["succeeded", "partial", "needs_user", "failed"]

VISUAL_VERIFIER_MODEL = "gemini-3.5-flash-lite"

_DESTRUCTIVE_OR_SUBMIT_RE = re.compile(
    r"\b(send|submit|delete|remove|erase|wipe|format|purchase|buy|pay|checkout|transfer|"
    r"publish|post|confirm\s+order|place\s+order|unsubscribe|cancel\s+subscription)\b",
    re.I,
)


class VisualGoalJudgment(BaseModel):
    """Structured verdict from the independent `gemini-3.5-flash-lite` visual+state verifier."""

    model_config = ConfigDict(extra="forbid")

    satisfied: bool = False
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    observed_evidence: str = Field(default="", max_length=320)
    missing_steps: list[str] = Field(default_factory=list, max_length=6)
    contradictions: list[str] = Field(default_factory=list, max_length=4)


def is_destructive_or_submit_goal(goal_text: str, actions_summary: str = "") -> bool:
    """Return True if retrying the goal could duplicate an irreversible send, delete, or payment."""
    return bool(_DESTRUCTIVE_OR_SUBMIT_RE.search(f"{goal_text} {actions_summary}"))


def build_truth_gate(
    *,
    verified: bool,
    state: str,
    observed_evidence: str = "",
    missing_steps: list[str] | None = None,
    stopped_reason: str | None = None,
) -> dict[str, Any]:
    """Build the canonical anti-lying truthfulness envelope returned to Gemini Live and the UI.

    ``claim_done_allowed`` is strictly True ONLY when ``verified`` is True and ``state == "succeeded"``.
    """
    is_done = bool(verified and state == "succeeded")
    return {
        "verified": is_done,
        "claim_done_allowed": is_done,
        "state": state,
        "observed_evidence": scrub_sensitive_text(observed_evidence, max_len=240),
        "missing_steps": [scrub_sensitive_text(s, max_len=140) for s in (missing_steps or [])[:5] if str(s).strip()],
        "stopped_reason": None if is_done else (stopped_reason or state),
    }


def verify_goal_with_visual_judge(
    *,
    goal: str,
    api_key: str,
    screenshot_png: bytes,
    active_window_title: str = "",
    active_process: str = "",
    actions_summary: str = "",
    ui_context: str = "",
    extra_secrets: tuple[str, ...] = (),
) -> VisualGoalJudgment:
    """Independently judge whether the latest PNG screenshot & OS/DOM state satisfy ``goal``.

    Strictly uses pinned ``gemini-3.5-flash-lite`` with ``to_gemini_response_schema()``
    and fails closed (``satisfied=False``) if the judge cannot confirm completion.
    """
    cleaned_key = (api_key or "").strip()
    if not cleaned_key or not screenshot_png:
        return VisualGoalJudgment(
            satisfied=False,
            confidence=0.0,
            observed_evidence="Visual verification unavailable (missing screenshot or credential).",
            missing_steps=["Inspect the screen directly to confirm whether the goal completed."],
        )

    prompt = (
        "You are an independent, skeptical verification judge for a Windows desktop assistant.\n"
        "NEVER assume the assistant finished just because it clicked or typed earlier.\n"
        "Inspect the attached final screenshot and OS/DOM context and decide strictly whether EVERY part "
        "of the user's goal is visibly and unambiguously satisfied RIGHT NOW.\n"
        f"User Goal: {scrub_sensitive_text(goal, extra_secrets=extra_secrets, max_len=400)}\n"
        f"Active Window: {scrub_sensitive_text(active_window_title, extra_secrets=extra_secrets, max_len=140)} "
        f"(process={active_process or 'unknown'})\n"
        f"Recent Actions: {scrub_sensitive_text(actions_summary, extra_secrets=extra_secrets, max_len=400)}\n"
        + (f"Visible UI/DOM State:\n{scrub_sensitive_text(ui_context, extra_secrets=extra_secrets, max_len=700)}\n" if ui_context else "")
        + "Rules:\n"
        "1. Set satisfied=true ONLY when visible on-screen evidence clearly confirms the goal is complete.\n"
        "2. If a form/dialog/search is still empty, an error/login/CAPTCHA blocks completion, or only an intermediate step ran, set satisfied=false and list exact concrete missing_steps.\n"
        "3. In observed_evidence, state concisely what IS actually visible on screen right now."
    )

    try:
        client = genai.Client(api_key=cleaned_key, http_options={"api_version": "v1"})
        resp = client.models.generate_content(
            model=VISUAL_VERIFIER_MODEL,
            contents=[
                genai_types.Content(
                    role="user",
                    parts=[
                        genai_types.Part.from_text(text=prompt),
                        genai_types.Part.from_bytes(data=screenshot_png, mime_type="image/png"),
                    ],
                )
            ],
            config=genai_types.GenerateContentConfig(
                temperature=0.0,
                response_mime_type="application/json",
                response_schema=to_gemini_response_schema(VisualGoalJudgment),
            ),
        )
        raw_text = (getattr(resp, "text", None) or "").strip()
        if not raw_text:
            raise ValueError("Empty response from visual goal verifier.")
        parsed_raw = VisualGoalJudgment.model_validate_json(raw_text)
        # Defensive clamping & secret scrubbing
        return VisualGoalJudgment(
            satisfied=bool(parsed_raw.satisfied),
            confidence=round(max(0.0, min(1.0, float(parsed_raw.confidence))), 3),
            observed_evidence=scrub_sensitive_text(parsed_raw.observed_evidence, extra_secrets=extra_secrets, max_len=300),
            missing_steps=[
                scrub_sensitive_text(s, extra_secrets=extra_secrets, max_len=140)
                for s in parsed_raw.missing_steps[:5]
                if str(s).strip()
            ],
            contradictions=[
                scrub_sensitive_text(c, extra_secrets=extra_secrets, max_len=140)
                for c in parsed_raw.contradictions[:4]
                if str(c).strip()
            ],
        )
    except Exception as exc:
        return VisualGoalJudgment(
            satisfied=False,
            confidence=0.0,
            observed_evidence=f"Independent visual verification failed ({scrub_sensitive_text(str(exc), extra_secrets=extra_secrets, max_len=140)}).",
            missing_steps=["Verify the screen state before claiming completion."],
        )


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
