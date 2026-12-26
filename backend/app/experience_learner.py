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
import logging
import math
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

logger = logging.getLogger(__name__)

_learner_stats_lock = threading.Lock()
_learner_stats: dict[str, int] = {
    "playbooks_compiled": 0,
    "lessons_distilled": 0,
    "trace_mines": 0,
    "fixture_records_skipped": 0,
    "user_corrections_saved": 0,
    "secret_args_dropped": 0,
}


def learner_debug_snapshot() -> dict[str, Any]:
    """Return privacy-safe experiential-learning counters for testing mode."""
    with _learner_stats_lock:
        return {"stats": dict(_learner_stats)}


def format_learner_debug_report() -> str:
    """Return a compact single-line testing-mode summary."""
    s = learner_debug_snapshot()["stats"]
    return (
        f"ExperienceLearner playbooks={s['playbooks_compiled']} lessons={s['lessons_distilled']} "
        f"mines={s['trace_mines']} fixture_skipped={s['fixture_records_skipped']} "
        f"corrections={s['user_corrections_saved']} secret_drops={s['secret_args_dropped']}"
    )


def _split_hotkey_chord(raw: str) -> list[str]:
    """Split a hotkey string like `'ctrl++'` or `'ctrl+shift+s'` preserving literal `+`."""
    cleaned = raw.strip()
    if not cleaned:
        return []
    if cleaned == "+":
        return ["plus"]
    sentinel = "\x00PLUS\x00"
    norm = re.sub(r"\+\s*\+$", f"+{sentinel}", cleaned)
    return [
        ("plus" if tok == sentinel else tok.lower())
        for tok in (p.strip() for p in re.split(r"\s*\+\s*", norm))
        if tok
    ]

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
    """Return a compact, secret-free, RFC-JSON-safe shallow copy of tool arguments for persistence."""
    if not isinstance(args, dict):
        return {}
    clean: dict[str, Any] = {}
    dropped = 0
    for k, v in args.items():
        lk = str(k).lower()
        if lk in _SENSITIVE_ARG_KEYS or any(bad in lk for bad in ("password", "secret", "api_key", "token")):
            dropped += 1
            continue
        if isinstance(v, (bool, int)):
            clean[k] = v
        elif isinstance(v, float):
            if math.isfinite(v):
                clean[k] = v
        elif isinstance(v, str):
            scrubbed = scrub_sensitive_text(v, max_len=160)
            if scrubbed and not detect_secret_reason(scrubbed):
                clean[k] = scrubbed
            elif scrubbed:
                dropped += 1
        elif isinstance(v, list) and len(v) <= 8:
            items = [scrub_sensitive_text(str(x), max_len=40) for x in v if x is not None]
            if all(not detect_secret_reason(i) for i in items):
                clean[k] = items
            else:
                dropped += 1
    if dropped:
        with _learner_stats_lock:
            _learner_stats["secret_args_dropped"] += dropped
    return clean


_DIRECT_ROUTINE_KINDS: frozenset[str] = frozenset(
    {
        "launch_app",
        "focus_window",
        "manage_window",
        "organize_windows",
        "open_url",
        "web_search",
        "media_control",
        "click_ui_element",
        "uia_set_value",
        "keyboard_hotkey",
        "keyboard_type",
        "file_action",
        "open_windows_setting",
        "clipboard_action",
        "calculator_compute",
        "wait",
    }
)


def _is_readonly_subaction(tool_name: str, args: dict[str, Any]) -> bool:
    """Filter out read-only sub-actions on hybrid tools so they never pollute recorded routines."""
    t = tool_name.strip().lower()
    act = str(args.get("action") or "").strip().lower()
    if t == "browser_tabs" and act in ("list", ""):
        return True
    if t == "file_action" and act == "search_files":
        return True
    if t == "clipboard_action" and act == "get":
        return True
    return False


def _to_routine_step(
    tool_name: str,
    args: dict[str, Any],
    label: str,
    fallback_goal: str | None = None,
    result_data: dict[str, Any] | None = None,
) -> RoutineStep | None:
    """Map a verified direct tool call into a validated `RoutineStep` when deterministic."""
    t = tool_name.strip().lower()
    res = result_data if isinstance(result_data, dict) else {}
    if t in _DIRECT_ROUTINE_KINDS:
        if _is_readonly_subaction(t, args):
            return None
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
            # Enrich tab_id-only switches with the resolved tab title or domain from the tool result!
            inferred_q = str(res.get("title") or "").strip() or extract_domain(str(res.get("url") or ""))
            if inferred_q and not detect_secret_reason(inferred_q):
                clean_bt["query"] = scrub_sensitive_text(inferred_q, max_len=120)
        if not clean_bt.get("query"):
            return None
        return RoutineStep(
            kind="browser_switch_tab",
            args=clean_bt,
            label=(label or f"Switch to '{clean_bt['query'][:48]}'")[:120],
            fallback_goal=(fallback_goal[:400] if fallback_goal else None),
        )
    if t == "browser_act":
        clean_ba = sanitize_args_for_memory({k: v for k, v in args.items() if k not in ("tab_id", "ref")})
        # Enrich ephemeral ref-only actions (e.g. ref='e22') with the resolved DOM target/selector from result_data.
        if not (clean_ba.get("target") or clean_ba.get("selector")):
            inferred_target = str(res.get("target_name") or res.get("label") or res.get("text") or "").strip()
            inferred_sel = str(res.get("selector") or "").strip()
            if inferred_target and not detect_secret_reason(inferred_target):
                clean_ba["target"] = scrub_sensitive_text(inferred_target, max_len=120)
            elif inferred_sel and not detect_secret_reason(inferred_sel):
                clean_ba["selector"] = scrub_sensitive_text(inferred_sel, max_len=160)
        if not (clean_ba.get("target") or clean_ba.get("selector")):
            return None
        return RoutineStep(
            kind="browser_act",
            args=clean_ba,
            label=label[:120],
            fallback_goal=(fallback_goal[:400] if fallback_goal else None),
        )
    if t == "computer_use_step":
        goal_txt = str(args.get("goal") or fallback_goal or label).strip()
        if not goal_txt:
            return None
        return RoutineStep(
            kind="computer_use_step",
            args={"goal": scrub_sensitive_text(goal_txt, max_len=360), "max_steps": int(args.get("max_steps", 6))},
            label=label[:120],
            fallback_goal=scrub_sensitive_text(goal_txt, max_len=400),
        )
    return None


def _descriptive_step_label(tool_name: str, args: dict[str, Any]) -> str:
    """Produce a concise, human-readable label for a recorded routine step."""
    t = tool_name.strip().lower()
    if t == "launch_app" and args.get("target"):
        return f"Launch {args['target']}"[:120]
    if t == "focus_window" and args.get("title_or_process"):
        return f"Focus {args['title_or_process']}"[:120]
    if t == "open_url" and args.get("url"):
        return f"Open {args['url']}"[:120]
    if t == "web_search" and args.get("query"):
        return f"Search '{args['query']}'"[:120]
    if t == "browser_tabs" and args.get("query"):
        return f"Switch tab to '{args['query']}'"[:120]
    if t == "browser_act":
        act = str(args.get("action") or "click")
        tgt = str(args.get("target") or args.get("selector") or "")
        return f"Browser {act} '{tgt}'"[:120] if tgt else f"Browser {act}"
    if t == "keyboard_hotkey" and isinstance(args.get("keys"), list):
        return f"Press {'+'.join(str(k) for k in args['keys'])}"[:120]
    if t == "keyboard_type" and args.get("text"):
        return f"Type '{str(args['text'])[:48]}'"[:120]
    if t == "file_action" and args.get("action"):
        return f"File {args['action']} {args.get('path') or args.get('query') or ''}".strip()[:120]
    if t == "manage_window" and args.get("action"):
        return f"Window {args['action']} {args.get('title_or_process') or ''}".strip()[:120]
    if t == "media_control" and args.get("action"):
        return f"Media {args['action']}"[:120]
    return t.replace("_", " ")[:120]


class SessionProcessRecorder:
    """Thread-safe recorder supporting both passive recent-process capture and explicit Agent-Guided Routine Recording.

    In explicit recording mode (`start_recording` -> agent executes exact steps -> `stop_recording`),
    every verified action performed by the agent is captured verbatim in order (with zero pollution
    from earlier session tasks and zero read-only tool noise) and compiled directly into a runnable Routine.
    """

    def __init__(self, maxlen: int = 25) -> None:
        self._buf: deque[PlaybookStep] = deque(maxlen=max(8, min(40, maxlen)))
        self._lock = threading.Lock()
        self._recording_active: bool = False
        self._recording_name: str = ""
        self._recording_triggers: list[str] = []
        self._recording_icon: str = "zap"
        self._recording_steps: list[PlaybookStep] = []
        self._recorded_count: int = 0
        self._skipped_readonly: int = 0
        self._skipped_secret: int = 0

    def debug_snapshot(self) -> dict[str, Any]:
        """Return privacy-safe recorder buffer and counter telemetry."""
        with self._lock:
            return {
                "buffer_len": len(self._buf),
                "buffer_max": self._buf.maxlen,
                "recording_active": self._recording_active,
                "recording_steps": len(self._recording_steps),
                "recorded_count": self._recorded_count,
                "skipped_readonly": self._skipped_readonly,
                "skipped_secret": self._skipped_secret,
            }

    def format_debug_report(self) -> str:
        """Return a compact single-line testing-mode summary."""
        s = self.debug_snapshot()
        return (
            f"SessionProcessRecorder buf={s['buffer_len']}/{s['buffer_max']} "
            f"recording={s['recording_active']} rec_steps={s['recording_steps']} "
            f"total={s['recorded_count']} skip_ro={s['skipped_readonly']} skip_sec={s['skipped_secret']}"
        )

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._recording_active

    def start_recording(
        self,
        name: str,
        *,
        trigger_phrases: list[str] | None = None,
        icon: str = "zap",
    ) -> dict[str, Any]:
        """Begin an explicit, isolated agent-guided routine recording session."""
        clean_name = (name or "").strip()[:120] or "Recorded Routine"
        triggers = [str(t).strip()[:80] for t in (trigger_phrases or [clean_name]) if str(t).strip()][:12]
        if not triggers:
            triggers = [clean_name[:80]]
        with self._lock:
            self._recording_active = True
            self._recording_name = clean_name
            self._recording_triggers = triggers
            self._recording_icon = icon or "zap"
            self._recording_steps = []
        return {
            "recording": True,
            "name": clean_name,
            "trigger_phrases": triggers,
            "step_count": 0,
            "message": f"Recording started for routine '{clean_name}'. Execute every step in order, then call routine_manage(action='stop_recording').",
        }

    def recording_status(self) -> dict[str, Any]:
        """Inspect current explicit recording state and captured steps."""
        with self._lock:
            return {
                "recording": self._recording_active,
                "name": self._recording_name,
                "trigger_phrases": list(self._recording_triggers),
                "step_count": len(self._recording_steps),
                "steps": [
                    {
                        "index": idx,
                        "kind": s.deterministic_step.kind if s.deterministic_step else s.tool_or_action,
                        "label": s.label,
                    }
                    for idx, s in enumerate(self._recording_steps, start=1)
                ],
            }

    def cancel_recording(self) -> dict[str, Any]:
        """Abort an active recording session and discard captured steps."""
        with self._lock:
            was_active = self._recording_active
            prev_name = self._recording_name
            dropped = len(self._recording_steps)
            self._recording_active = False
            self._recording_name = ""
            self._recording_triggers = []
            self._recording_steps = []
        return {"recording": False, "cancelled": was_active, "name": prev_name, "discarded_steps": dropped}

    def stop_recording(
        self,
        *,
        name: str | None = None,
        trigger_phrases: list[str] | None = None,
        icon: str | None = None,
    ) -> tuple[str, list[str], str, list[PlaybookStep]]:
        """Finish explicit recording and return `(name, trigger_phrases, icon, captured_steps)`."""
        with self._lock:
            if not self._recording_active:
                raise ValueError("No active routine recording session. Call routine_manage(action='start_recording', name='...') first.")
            final_name = (name or self._recording_name or "Recorded Routine").strip()[:120]
            final_triggers = (
                [str(t).strip()[:80] for t in trigger_phrases if str(t).strip()][:12]
                if trigger_phrases
                else list(self._recording_triggers)
            )
            if not final_triggers:
                final_triggers = [final_name[:80]]
            final_icon = icon or self._recording_icon or "zap"
            steps = list(self._recording_steps)
            self._recording_active = False
            self._recording_name = ""
            self._recording_triggers = []
            self._recording_steps = []
        return final_name, final_triggers, final_icon, steps

    def record(
        self,
        *,
        tool_name: str,
        args: dict[str, Any] | None = None,
        label: str = "",
        target_name: str | None = None,
        evidence: str = "verified",
        fallback_goal: str | None = None,
        result_data: dict[str, Any] | None = None,
    ) -> None:
        """Append one verified, scrubbed mutating step to the session buffer (and active recording if enabled)."""
        t = (tool_name or "").strip().lower()
        if not t or t in READ_ONLY_SKIP_TOOLS:
            with self._lock:
                self._skipped_readonly += 1
            return
        safe_args = sanitize_args_for_memory(args)
        if _is_readonly_subaction(t, safe_args):
            with self._lock:
                self._skipped_readonly += 1
            return
        if detect_secret_reason(f"{label} {safe_args}"):
            with self._lock:
                self._skipped_secret += 1
            return
        step_label = (label.strip() if label and label.strip() != t.replace("_", " ") else _descriptive_step_label(t, safe_args))[:140]
        det = _to_routine_step(t, safe_args, step_label, fallback_goal=fallback_goal, result_data=result_data)
        # Never store unreplayable noise steps that have neither a deterministic step nor a fallback goal.
        if det is None and not fallback_goal:
            return
        step = PlaybookStep(
            tool_or_action=det.kind if det is not None else t,
            label=det.label if (det is not None and det.label) else step_label,
            args=det.args if det is not None else safe_args,
            target_name=scrub_sensitive_text(target_name, max_len=120) if target_name else None,
            expected_evidence=evidence[:120],
            deterministic_step=det,
            fallback_goal=(fallback_goal[:400] if fallback_goal else None),
        )
        with self._lock:
            self._buf.append(step)
            self._recorded_count += 1
            if self._recording_active and len(self._recording_steps) < 20:
                # Skip duplicate consecutive focus_window on the exact same target to keep routines clean.
                if (
                    self._recording_steps
                    and step.deterministic_step is not None
                    and step.deterministic_step.kind == "focus_window"
                    and self._recording_steps[-1].deterministic_step is not None
                    and self._recording_steps[-1].deterministic_step.kind == "focus_window"
                    and self._recording_steps[-1].deterministic_step.args == step.deterministic_step.args
                ):
                    return
                self._recording_steps.append(step)

    def snapshot(self) -> list[PlaybookStep]:
        """Return an ordered copy of recorded verified steps."""
        with self._lock:
            return list(self._buf)

    def clear(self) -> None:
        """Reset passive session buffer."""
        with self._lock:
            self._buf.clear()


def compile_recorded_steps_to_routine_steps(recorded: list[PlaybookStep]) -> list[RoutineStep]:
    """Convert recorded `PlaybookStep`s verbatim into validated `RoutineStep`s without dropping steps."""
    out: list[RoutineStep] = []
    for ps in recorded[:20]:
        if ps.deterministic_step is not None:
            out.append(ps.deterministic_step)
        elif ps.fallback_goal:
            out.append(
                RoutineStep(
                    kind="computer_use_step",
                    args={"goal": ps.fallback_goal, "max_steps": 6},
                    label=(ps.label or ps.tool_or_action)[:120],
                    fallback_goal=ps.fallback_goal[:400],
                )
            )
    return out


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
                keys = _split_hotkey_chord(keys)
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

    with _learner_stats_lock:
        _learner_stats["playbooks_compiled"] += 1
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
        max_bytes = 512 * 1024
        size = path.stat().st_size
        with path.open("rb") as fh:
            truncated_head = False
            if size > max_bytes:
                fh.seek(size - max_bytes)
                truncated_head = True
            chunk = fh.read().decode("utf-8", errors="ignore")
        split_lines = chunk.splitlines()
        if truncated_head and len(split_lines) > 1:
            split_lines = split_lines[1:]
        raw_lines = split_lines[-max(10, int(max_lines)) :]
    except OSError:
        raw_lines = []

    total_runs = 0
    succeeded = 0
    partial = 0
    failed = 0
    ver_failures = 0
    fixture_skipped = 0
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
        # Test isolation: never mine fixture/bench traces into production error lessons.
        if str(rec.get("origin") or "user").lower() != "user":
            fixture_skipped += 1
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
        elif reason in ("stuck", "stuck_loop"):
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

    with _learner_stats_lock:
        _learner_stats["trace_mines"] += 1
        _learner_stats["lessons_distilled"] += lessons_updated
        _learner_stats["fixture_records_skipped"] += fixture_skipped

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

    with _learner_stats_lock:
        _learner_stats["user_corrections_saved"] += 1
    return {
        "ok": True,
        "lesson": lesson.model_dump() if lesson else None,
        "preference": saved_pref.model_dump() if saved_pref else None,
        "preferred_browser": updated_browser,
        "summary": f"Saved pinned rule: avoid '{clean_mistake[:60]}' and instead '{clean_fix[:80]}'.",
    }
