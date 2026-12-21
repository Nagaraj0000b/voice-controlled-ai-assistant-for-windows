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
    if t in ("launch_app", "focus_window", "open_url", "web_search", "click_ui_element", "uia_set_value", "keyboard_hotkey", "keyboard_type"):
        return RoutineStep(
            kind=t,  # type: ignore[arg-type]
            args=sanitize_args_for_memory(args),
            label=label[:120],
            fallback_goal=(fallback_goal[:400] if fallback_goal else None),
        )
    if t == "browser_tabs" and args.get("action") == "switch":
        return RoutineStep(
            kind="browser_switch_tab",
            args=sanitize_args_for_memory({k: v for k, v in args.items() if k != "action"}),
            label=label[:120],
            fallback_goal=(fallback_goal[:400] if fallback_goal else None),
        )
    if t == "browser_act":
        return RoutineStep(
            kind="browser_act",
            args=sanitize_args_for_memory(args),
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
