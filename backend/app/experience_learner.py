"""Experiential learning, error-lesson distillation, and verified playbook compilation (v1.3.0).

Design Principles:
- Store-Time Verification Gate: Only runs with `state == "succeeded"` and
  `verified_actions >= 1` are ever compiled into Playbooks.
- Zero-Secret Hygiene: Scrubs or drops password fields, API keys, tokens, and PANs
  before storing anything in `SessionProcessRecorder`, `ErrorLesson`, or `Playbook`.
- Noise Filtering: Transient network/rate-limit/cancellation/busy errors never pollute
  the persistent `error_lessons` store.
- Hybrid Replayability: Upgrades UIA-anchored clicks, hotkeys, and navigations to
  deterministic `RoutineStep`s while keeping pure visual steps semantic with
  `fallback_goal` so replays never blindly click stale coordinates.
"""

from __future__ import annotations

from collections import deque
import re
import threading
from typing import Any
from urllib.parse import urlparse

from .memory_store import (
    ErrorLessonUpsertRequest,
    PlaybookStep,
    PlaybookUpsertRequest,
    RoutineStep,
    detect_secret_reason,
)
from .outcomes import ActionRecord, ComputerUseOutcome, scrub_sensitive_text

READ_ONLY_SKIP_TOOLS: frozenset[str] = frozenset(
    {
        "list_windows",
        "inspect_ui",
        "capture_screen",
        "get_cursor_info",
        "get_system_info",
        "agent_status",
        "agent_stop",
        "quick_read_screen",
        "memory_manage",
        "routine_manage",
        "browser_read_page",
    }
)

_TRANSIENT_ERROR_TOKENS: tuple[str, ...] = (
    "rate_limited",
    "rate limit",
    "quota_exhausted",
    "quota",
    "429",
    "503",
    "500",
    "502",
    "504",
    "provider_5xx",
    "timeout",
    "timed out",
    "connection_error",
    "connection refused",
    "desktop lease rejected (busy)",
    "lease is busy",
    "cancelled",
    "canceled",
    "emergency stop",
    "emergency_stopped",
    "no api key credential",
    "missing_credential",
    "offline",
    "foreground window is not ready",
    "could not be brought to the foreground",
    "foreground lock",
    "desktop input lease revoked",
    "cancelled_before_accept",
)

_BROWSER_PROCESSES: frozenset[str] = frozenset({"chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"})
_SENSITIVE_ARG_KEYS: frozenset[str] = frozenset(
    {"password", "passwd", "pwd", "secret", "token", "api_key", "credential_id", "card", "cvv", "pan", "otp"}
)


def extract_domain(url: str | None) -> str:
    """Return normalized lowercase hostname for an HTTP(S) URL, or empty string."""
    raw = (url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    try:
        host = (urlparse(raw).hostname or "").lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def sanitize_args_for_memory(args: dict[str, Any] | None) -> dict[str, Any]:
    """Return a compact, secret-free shallow copy of tool arguments suitable for persistence."""
    if not isinstance(args, dict):
        return {}
    clean: dict[str, Any] = {}
    for k, v in args.items():
        lk = str(k).lower()
        if lk in _SENSITIVE_ARG_KEYS or any(bad in lk for bad in ("password", "secret", "api_key", "token")):
            continue
        if isinstance(v, (bool, int, float)):
            clean[k] = v
        elif isinstance(v, str):
            scrubbed = scrub_sensitive_text(v, max_len=160)
            if scrubbed and not detect_secret_reason(scrubbed):
                clean[k] = scrubbed
        elif isinstance(v, list) and len(v) <= 8:
            items = [scrub_sensitive_text(str(x), max_len=40) for x in v if x is not None]
            if all(not detect_secret_reason(i) for i in items):
                clean[k] = items
    return clean


def _to_routine_step(tool_name: str, args: dict[str, Any], label: str, fallback_goal: str | None = None) -> RoutineStep | None:
    """Map a verified direct tool call into a validated `RoutineStep` when deterministic."""
    t = tool_name.strip().lower()
    if t in ("launch_app", "focus_window", "open_url", "web_search", "media_control", "click_ui_element", "uia_set_value", "keyboard_hotkey", "keyboard_type"):
        try:
            return RoutineStep(
                kind=t,  # type: ignore[arg-type]
                args=sanitize_args_for_memory(args),
                label=label[:120],
                fallback_goal=(fallback_goal[:400] if fallback_goal else None),
            )
        except Exception:
            return None
    if t == "browser_tabs" and args.get("action") == "switch":
        clean_bt = sanitize_args_for_memory({k: v for k, v in args.items() if k not in ("action", "tab_id")})
        if not clean_bt.get("query"):
            return None
        return RoutineStep(
            kind="browser_switch_tab",
            args=clean_bt,
            label=label[:120],
            fallback_goal=(fallback_goal[:400] if fallback_goal else None),
        )
    if t == "browser_act":
        clean_ba = sanitize_args_for_memory({k: v for k, v in args.items() if k not in ("tab_id", "ref")})
        # Never persist ephemeral ref-only clicks (e.g. ref='e22') that cannot be replayed later.
        if not (clean_ba.get("target") or clean_ba.get("selector")):
            return None
        return RoutineStep(
            kind="browser_act",
            args=clean_ba,
            label=label[:120],
            fallback_goal=(fallback_goal[:400] if fallback_goal else None),
        )
    return None


class SessionProcessRecorder:
    """Thread-safe ring buffer tracking the last 12 verified mutating actions in a session.

    Enables instant compilation when the user says *"save that process as ..."*.
    """

    def __init__(self, maxlen: int = 12) -> None:
        self._buf: deque[PlaybookStep] = deque(maxlen=max(4, min(30, maxlen)))
        self._lock = threading.Lock()

    def record(
        self,
        *,
        tool_name: str,
        args: dict[str, Any] | None = None,
        label: str = "",
        target_name: str | None = None,
        evidence: str = "verified",
        fallback_goal: str | None = None,
    ) -> None:
        """Append one verified, scrubbed mutating step to the session buffer."""
        t = (tool_name or "").strip().lower()
        if not t or t in READ_ONLY_SKIP_TOOLS:
            return
        safe_args = sanitize_args_for_memory(args)
        if detect_secret_reason(f"{label} {safe_args}"):
            return
        step_label = (label or t.replace("_", " "))[:140]
        det = _to_routine_step(t, safe_args, step_label, fallback_goal=fallback_goal)
        step = PlaybookStep(
            tool_or_action=t,
            label=step_label,
            args=safe_args,
            target_name=scrub_sensitive_text(target_name, max_len=120) if target_name else None,
            expected_evidence=evidence[:120],
            deterministic_step=det,
            fallback_goal=(fallback_goal[:400] if fallback_goal else None),
        )
        with self._lock:
            self._buf.append(step)

    def snapshot(self) -> list[PlaybookStep]:
        """Return an ordered copy of recorded verified steps."""
        with self._lock:
            return list(self._buf)

    def clear(self) -> None:
        """Reset recorded steps."""
        with self._lock:
            self._buf.clear()


def compile_cu_outcome_to_playbook(
    goal: str,
    app_process: str,
    outcome: ComputerUseOutcome,
) -> PlaybookUpsertRequest | None:
    """Compile a verified Computer Use outcome into a `PlaybookUpsertRequest`.

    Store-Time Verification Gate: returns `None` unless `outcome.state == "succeeded"`
    and `outcome.verified_actions >= 1`.
    """
    clean_goal = (goal or "").strip()
    if not clean_goal or outcome.state != "succeeded" or outcome.verified_actions < 1:
        return None

    verified_recs = [a for a in outcome.actions if a.status == "verified"]
    if not verified_recs:
        return None

    proc = (app_process or (verified_recs[0].app_process if verified_recs else "")).strip().lower()
    steps: list[PlaybookStep] = []
    all_deterministic = True

    for rec in verified_recs[:12]:
        fn = rec.action.strip().lower()
        safe_args = sanitize_args_for_memory(rec.args_summary)
        tgt = scrub_sensitive_text(rec.target_name, max_len=120) if rec.target_name else None
        lbl = (f"{fn}: {tgt}" if tgt else f"{fn} ({rec.intent[:48]})")[:140]
        det: RoutineStep | None = None

        if fn in ("key_combination", "hotkey", "keyboard_hotkey"):
            keys = safe_args.get("keys")
            if isinstance(keys, str):
                keys = [k.strip().lower() for k in re.split(r"\s*\+\s*", keys) if k.strip()]
            if isinstance(keys, list) and keys:
                det = RoutineStep(
                    kind="keyboard_hotkey",
                    args={"keys": [str(k).lower() for k in keys[:5]]},
                    label=lbl[:120],
                    fallback_goal=rec.intent[:300] or None,
                )
        elif fn == "navigate" and isinstance(safe_args.get("url"), str):
            det = RoutineStep(
                kind="open_url",
                args={"url": safe_args["url"], "same_tab": True},
                label=lbl[:120],
                fallback_goal=rec.intent[:300] or None,
            )
        elif fn in ("click", "click_at", "left_click", "click_ui_element") and tgt:
            det = RoutineStep(
                kind="click_ui_element",
                args={"name": tgt, "scope": "active_window"},
                label=lbl[:120],
                fallback_goal=f"Click '{tgt}' ({rec.intent[:120]})",
            )
        elif fn in ("type", "type_text", "type_text_at", "uia_set_value") and tgt and isinstance(safe_args.get("text"), str):
            det = RoutineStep(
                kind="uia_set_value",
                args={"name": tgt, "value": safe_args["text"], "press_enter": bool(safe_args.get("press_enter", False))},
                label=lbl[:120],
                fallback_goal=f"Type into '{tgt}' ({rec.intent[:120]})",
            )

        if det is None:
            all_deterministic = False

        steps.append(
            PlaybookStep(
                tool_or_action=fn,
                label=lbl,
                args=safe_args,
                target_name=tgt or None,
                expected_evidence=(rec.evidence or "verified")[:120],
                deterministic_step=det,
                fallback_goal=rec.intent[:300] or clean_goal[:300],
            )
        )

    if not steps:
        return None

    return PlaybookUpsertRequest(
        name=clean_goal[:96],
        goal_pattern=clean_goal[:240],
        trigger_phrases=[clean_goal[:80]],
        app_process=proc,
        steps=steps,
        verification_summary=scrub_sensitive_text(outcome.summary, max_len=280),
        deterministic_ready=bool(all_deterministic and len(steps) >= 1),
        auto_compiled=True,
    )


def extract_midrun_recovery_lessons(
    goal: str,
    app_process: str,
    actions: list[ActionRecord],
) -> list[ErrorLessonUpsertRequest]:
    """Distill mid-run error->recovery pairs from a successful run into concrete Error Lessons."""
    lessons: list[ErrorLessonUpsertRequest] = []
    if len(actions) < 2:
        return lessons
    proc = (app_process or "").strip().lower()
    seen_sigs: set[str] = set()

    for idx, rec in enumerate(actions[:-1]):
        if rec.status not in ("error", "unverified", "unknown_action"):
            continue
        # Look ahead for the first verified recovery action within 3 steps
        recovery: ActionRecord | None = None
        for nxt in actions[idx + 1 : idx + 4]:
            if nxt.status == "verified":
                recovery = nxt
                break
        if recovery is None:
            continue
        failed_tgt = f" on '{rec.target_name}'" if rec.target_name else ""
        rec_tgt = f" on '{recovery.target_name}'" if recovery.target_name else ""
        err_pat = f"{rec.action}{failed_tgt} failed ({rec.detail or rec.status})"[:280]
        avoid = f"Avoid {rec.action}{failed_tgt} during '{goal[:60]}' (produced {rec.detail or rec.status})."[:360]
        res = f"Use {recovery.action}{rec_tgt} ({recovery.intent[:80]}) instead."[:360]
        sig = f"cu_recovery:{proc or 'global'}:{rec.action}:{(rec.target_name or rec.status).lower()[:32]}"
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        lessons.append(
            ErrorLessonUpsertRequest(
                signature=sig[:160],
                app_process=proc,
                tool_name=rec.action[:64],
                error_pattern=err_pat,
                avoid_rule=avoid,
                resolution=res,
            )
        )
        if len(lessons) >= 3:
            break
    return lessons


def classify_tool_error_lesson(
    tool_name: str,
    args: dict[str, Any] | None,
    error_text: str,
    *,
    app_process: str = "",
) -> ErrorLessonUpsertRequest | None:
    """Convert a non-transient direct tool failure into a deduplicated `ErrorLessonUpsertRequest`.

    Returns `None` for transient network/quota/timeout/busy/cancellation failures.
    """
    err = scrub_sensitive_text(error_text, max_len=280)
    if not err:
        return None
    low = err.lower()
    if any(tok in low for tok in _TRANSIENT_ERROR_TOKENS):
        return None

    tool = (tool_name or "").strip().lower()
    proc = (app_process or "").strip().lower()
    dom = extract_domain(str((args or {}).get("url") or "")) if isinstance(args, dict) else ""

    # Specialized high-value operational lessons
    if tool == "click_ui_element" and proc in _BROWSER_PROCESSES:
        return ErrorLessonUpsertRequest(
            signature=f"click_ui_element:{proc}:browser_dom_miss",
            app_process=proc,
            domain=dom,
            tool_name=tool,
            error_pattern=err,
            avoid_rule="Do not use click_ui_element for webpage buttons/links inside a browser.",
            resolution="Use browser_read_page + browser_act (Companion Extension) or computer_use(goal=...) instead.",
        )
    if "extension is not connected" in low or "companion" in low:
        return ErrorLessonUpsertRequest(
            signature="browser_ext:global:disconnected",
            app_process=proc,
            domain=dom,
            tool_name=tool,
            error_pattern=err,
            avoid_rule="Browser Companion Extension is disconnected; do not retry DOM tools blindly.",
            resolution="Fall back to open_url/web_search(same_tab=true) or computer_use.",
        )
    if "unsupported uri scheme" in low or "disallowed url scheme" in low:
        return ErrorLessonUpsertRequest(
            signature=f"{tool}:global:disallowed_scheme",
            app_process=proc,
            tool_name=tool,
            error_pattern=err,
            avoid_rule="Only http://, https://, or allowlisted Windows app URIs are permitted.",
            resolution="Use launch_app for desktop apps or a clean https:// URL.",
        )
    if "not found" in low or "no matching" in low:
        err_class = "target_not_found"
        avoid = f"{tool} failed to locate target ({err[:140]})."
        resolution = "Inspect open windows/UI elements first (list_windows or inspect_ui) before targeting."
    elif "invalid args" in low or "validation failed" in low or "invalid tool arguments" in low:
        err_class = "invalid_arguments"
        avoid = f"{tool} rejected invalid arguments ({err[:140]})."
        resolution = "Verify required parameter names and value bounds before calling."
    else:
        err_class = re.sub(r"[^a-z0-9]+", "_", low)[:36].strip("_") or "tool_error"
        avoid = f"Avoid repeating failing {tool} call: {err[:160]}"
        resolution = ""

    return ErrorLessonUpsertRequest(
        signature=f"{tool}:{dom or proc or 'global'}:{err_class}"[:160],
        app_process=proc,
        domain=dom,
        tool_name=tool,
        error_pattern=err,
        avoid_rule=avoid,
        resolution=resolution,
    )


def compile_browser_trajectory_to_playbook(
    goal: str,
    domain: str,
    verified_steps: list[dict[str, Any]],
    summary: str,
) -> PlaybookUpsertRequest | None:
    """Compile verified independent Agent Browser steps into a domain-scoped Playbook."""
    clean_goal = (goal or "").strip()
    if not clean_goal or not verified_steps:
        return None
    dom = (domain or "").strip().lower()
    steps: list[PlaybookStep] = []
    for raw in verified_steps[:12]:
        op = str(raw.get("op") or "act").strip().lower()
        lbl = scrub_sensitive_text(str(raw.get("label") or op), max_len=140)
        safe_args = sanitize_args_for_memory(raw.get("args") if isinstance(raw.get("args"), dict) else {})
        det: RoutineStep | None = None
        if op == "navigate" and isinstance(safe_args.get("url"), str):
            det = RoutineStep(kind="open_url", args={"url": safe_args["url"], "same_tab": True}, label=lbl[:120])
        steps.append(
            PlaybookStep(
                tool_or_action=f"browser_{op}",
                label=lbl,
                args=safe_args,
                target_name=scrub_sensitive_text(str(raw.get("target_name") or ""), max_len=120) or None,
                expected_evidence=str(raw.get("evidence") or "verified")[:120],
                deterministic_step=det,
                fallback_goal=lbl[:240],
            )
        )
    if not steps:
        return None
    return PlaybookUpsertRequest(
        name=clean_goal[:96],
        goal_pattern=clean_goal[:240],
        trigger_phrases=[clean_goal[:80]],
        app_process="browser",
        domain=dom,
        steps=steps,
        verification_summary=scrub_sensitive_text(summary, max_len=280),
        deterministic_ready=False,
        auto_compiled=True,
    )


def compile_session_trace_to_playbook(
    name: str,
    steps: list[PlaybookStep],
    *,
    trigger_phrases: list[str] | None = None,
) -> PlaybookUpsertRequest | None:
    """Compile explicitly saved `SessionProcessRecorder` steps into a Playbook."""
    clean_name = (name or "").strip()
    if not clean_name or not steps:
        return None
    all_det = all(s.deterministic_step is not None for s in steps)
    return PlaybookUpsertRequest(
        name=clean_name[:120],
        goal_pattern=clean_name[:240],
        trigger_phrases=(trigger_phrases if trigger_phrases else [clean_name[:80]])[:12],
        steps=steps[:20],
        verification_summary=f"Explicitly saved session process ({len(steps)} verified step(s)).",
        deterministic_ready=bool(all_det),
        auto_compiled=False,
    )


# ---------------------------------------------------------------------------
# Closed-Loop Failure Reflection, RunTrace Mining & Voice Correction Capture (v1.10.0)
# ---------------------------------------------------------------------------


def distill_failure_reflection(
    *,
    goal: str,
    stopped_reason: str,
    summary: str,
    app_process: str = "",
    domain: str = "",
    tool_name: str = "computer_use",
    missing_steps: list[str] | None = None,
    verification_evidence: str = "",
) -> ErrorLessonUpsertRequest | None:
    """Distill a failed or unverified run into an actionable ``ErrorLessonUpsertRequest``.

    Filters transient network/quota/cancellation errors so only repeatable operational
    or verification lessons enter persistent memory.
    """
    reason_low = f"{stopped_reason} {summary}".lower()
    if any(tok in reason_low for tok in _TRANSIENT_ERROR_TOKENS):
        return None
    clean_goal = scrub_sensitive_text(goal, max_len=140)
    if not clean_goal:
        return None
    proc = (app_process or "").strip().lower()
    dom = (domain or "").strip().lower()
    tool = (tool_name or "computer_use").strip().lower()
    miss_clean = [scrub_sensitive_text(m, max_len=110) for m in (missing_steps or [])[:3] if str(m).strip()]
    obs = scrub_sensitive_text(verification_evidence or summary, max_len=180)
    slug = re.sub(r"[^a-z0-9]+", "_", (stopped_reason or "unverified").lower()).strip("_")[:40] or "unverified"
    goal_slug = re.sub(r"[^a-z0-9]+", "_", clean_goal.lower()).strip("_")[:36] or "task"

    if stopped_reason in ("goal_verification_failed", "routine_verification_failed", "unverified_effect", "missing_goal_evidence"):
        err_pat = f"Claimed done before verified ({stopped_reason}): {obs[:180]}"
        avoid = f"Do not stop early on '{clean_goal[:80]}' without verifying final screen state ({obs[:120]})."
        resolution = (
            "Ensure remaining step(s) are visibly completed first: " + "; ".join(miss_clean)
            if miss_clean
            else "Verify the final UI state on screen before reporting completion."
        )
        src = "verifier"
    else:
        err_pat = f"{tool} failed ({stopped_reason}): {obs[:180]}"
        avoid = f"Avoid dead-end path in '{clean_goal[:80]}' ({stopped_reason}: {obs[:120]})."
        resolution = "; ".join(miss_clean) if miss_clean else ""
        src = "tool_error"

    return ErrorLessonUpsertRequest(
        signature=f"reflect:{tool}:{dom or proc or 'global'}:{slug}:{goal_slug}"[:160],
        app_process=proc,
        domain=dom,
        tool_name=tool,
        error_pattern=err_pat[:320],
        avoid_rule=avoid[:400],
        resolution=resolution[:400],
        source=src,  # type: ignore[arg-type]
        confidence=0.72 if src == "verifier" else 0.65,
    )


def mine_recent_trace_errors(
    memory: Any,
    *,
    log_file: Any | None = None,
    max_lines: int = 1200,
) -> dict[str, Any]:
    """Mine recent ``RunTrace`` JSONL logs into reliability stats and recurring ``ErrorLesson``s.

    Reads only the allowlisted operational fields in ``cu.jsonl``, filters transient
    network/quota/cancellation events, distills recurring non-transient failure clusters
    (>= 2 occurrences) into ``memory.record_error_lesson(...)``, and decays stale lessons.
    """
    from collections import Counter
    import json
    from pathlib import Path
    from .trace import LOG_FILE

    path = Path(log_file) if log_file is not None else LOG_FILE
    decayed = 0
    if hasattr(memory, "decay_stale_error_lessons"):
        try:
            decayed = int(memory.decay_stale_error_lessons() or 0)
        except Exception:
            decayed = 0

    if not path.exists():
        return {
            "scanned_lines": 0,
            "total_runs": 0,
            "succeeded_runs": 0,
            "partial_runs": 0,
            "failed_runs": 0,
            "verification_failures": 0,
            "success_rate_pct": 100.0,
            "lessons_created_or_updated": 0,
            "decayed_lessons": decayed,
            "top_failure_reasons": [],
        }

    try:
        raw_lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()[-max(10, int(max_lines)) :]
    except OSError:
        raw_lines = []

    total_runs = 0
    succeeded = 0
    partial = 0
    failed = 0
    ver_failures = 0
    reason_counts: Counter[str] = Counter()
    reason_sample_msg: dict[str, str] = {}

    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("phase") != "terminal":
            continue
        total_runs += 1
        st = str(rec.get("state") or "").lower()
        sr = str(rec.get("stopped_reason") or rec.get("error_code") or "").strip().lower()
        msg = scrub_sensitive_text(str(rec.get("safe_message") or ""), max_len=200)
        if st == "succeeded":
            succeeded += 1
            continue
        if st == "partial":
            partial += 1
        elif st in ("failed", "timed_out"):
            failed += 1
        if sr in ("goal_verification_failed", "unverified_effect", "missing_goal_evidence", "routine_verification_failed"):
            ver_failures += 1
        if sr and not any(tok in f"{sr} {msg}".lower() for tok in _TRANSIENT_ERROR_TOKENS):
            reason_counts[sr] += 1
            if sr not in reason_sample_msg and msg:
                reason_sample_msg[sr] = msg

    lessons_updated = 0
    for reason, count in reason_counts.most_common(6):
        if count < 2:
            continue
        sample = reason_sample_msg.get(reason, reason)
        if reason in ("goal_verification_failed", "unverified_effect", "missing_goal_evidence"):
            avoid = f"Recurring verification gap ({reason}, {count}x in logs): confirm visible final state before ending."
            res = "Inspect active window/UIA/screenshot after mutations and complete missing steps before stopping."
        elif reason == "stuck_loop":
            avoid = f"Recurring stuck loop ({count}x in logs): avoid repeating identical clicks when UI does not change."
            res = "Switch to keyboard shortcuts, UIA direct controls, or ask the user for clarification."
        elif reason == "max_steps_reached":
            avoid = f"Recurring step-budget exhaustion ({count}x in logs): batch dependent UI actions and use direct tools first."
            res = "Prefer launch_app, open_url, browser_act, and hotkeys over slow step-by-step clicking."
        else:
            avoid = f"Recurring run failure '{reason}' ({count}x in recent logs): {sample[:140]}"
            res = "Inspect state and verify prerequisites before repeating this path."
        lesson, _err = memory.record_error_lesson(
            ErrorLessonUpsertRequest(
                signature=f"trace_miner:computer_use:{reason}"[:160],
                tool_name="computer_use",
                error_pattern=f"Recurring trace failure '{reason}' ({count}x): {sample[:180]}"[:320],
                avoid_rule=avoid[:400],
                resolution=res[:400],
                source="trace_miner",
                confidence=min(0.92, 0.65 + 0.05 * count),
            )
        )
        if lesson is not None:
            lessons_updated += 1

    rate = round((succeeded / total_runs) * 100.0, 1) if total_runs > 0 else 100.0
    return {
        "scanned_lines": len(raw_lines),
        "total_runs": total_runs,
        "succeeded_runs": succeeded,
        "partial_runs": partial,
        "failed_runs": failed,
        "verification_failures": ver_failures,
        "success_rate_pct": rate,
        "lessons_created_or_updated": lessons_updated,
        "decayed_lessons": decayed,
        "top_failure_reasons": [{"reason": r, "count": c} for r, c in reason_counts.most_common(5)],
    }


def capture_user_correction(
    memory: Any,
    *,
    mistake: str,
    correct_behavior: str,
    app_process: str = "",
    domain: str = "",
    preferred_browser: str | None = None,
    save_as_preference: bool = True,
) -> dict[str, Any]:
    """Persist an explicit user verbal correction as a pinned Error Lesson + standing preference.

    Rejects secrets cleanly through ``MemoryStore``'s Zero-Secret Gate.
    """
    from .memory_store import MemoryUpsertRequest

    clean_mistake = scrub_sensitive_text(mistake, max_len=240)
    clean_fix = scrub_sensitive_text(correct_behavior, max_len=320)
    if not clean_mistake or not clean_fix:
        return {"ok": False, "error": "Both mistake and correct_behavior are required."}
    if detect_secret_reason(f"{clean_mistake}\n{clean_fix}"):
        return {"ok": False, "error": "Rejected correction containing sensitive credentials or payment data."}

    proc = (app_process or "").strip().lower()
    dom = (domain or "").strip().lower()

    lesson, les_err = memory.record_error_lesson(
        ErrorLessonUpsertRequest(
            app_process=proc,
            domain=dom,
            tool_name="user_correction",
            error_pattern=f"User correction: {clean_mistake}"[:320],
            avoid_rule=f"NEVER repeat: {clean_mistake}"[:400],
            resolution=clean_fix[:400],
            source="user_correction",
            pinned=True,
            confidence=0.95,
        )
    )
    if les_err:
        return {"ok": False, "error": les_err}

    saved_pref = None
    if save_as_preference:
        saved_pref, _ = memory.upsert(
            MemoryUpsertRequest(
                category="user_preference",
                app_process=proc,
                title=f"Rule: {clean_fix[:80]}",
                content=f"Instead of '{clean_mistake}', always: {clean_fix}",
                confidence=1.0,
            )
        )

    updated_browser = None
    if preferred_browser and preferred_browser in ("default", "edge", "chrome", "brave", "firefox"):
        prefs = memory.update_preferences({"preferred_browser": preferred_browser})
        updated_browser = prefs.preferred_browser

    return {
        "ok": True,
        "lesson": lesson.model_dump() if lesson else None,
        "preference": saved_pref.model_dump() if saved_pref else None,
        "preferred_browser": updated_browser,
        "summary": f"Saved pinned rule: avoid '{clean_mistake[:60]}' and instead '{clean_fix[:80]}'.",
    }
