"""Unified Effect Broker enforcing policy, confirmation, surface isolation, and typed results (Sol Delivery 1 & 2).

Every delegated and direct Live tool passes through this broker:
- Policy `block` dominates unconditionally.
- Policy `confirm` ALWAYS requires an explicit, strict-boolean confirmation callback (never bypassed on direct tools!).
- Independent surfaces (`browser`, `guest`) are structurally forbidden from invoking host input/focus/clipboard/shell tools.
- Direct-tool results are reduced truthfully (non-zero or malformed command exit, cancelled/partial stroke batches,
  failed stops, or unverified launches NEVER collapse into `ok=True`).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import os
import threading
import time
from typing import Any, Callable

from .policy import PolicyDecision, SafetyMode, evaluate_policy
from .surfaces.base import SurfaceBinding

logger = logging.getLogger(__name__)

HOST_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "mouse_click",
        "mouse_move_drag",
        "mouse_scroll",
        "keyboard_type",
        "keyboard_hotkey",
        "focus_window",
        "manage_window",
        "close_window",
        "click_ui_element",
        "clipboard_action",
        "run_command",
        "system_power",
        "open_url",
        "web_search",
        "launch_app",
        "uia_set_value",
        "ui_act",
        "open_windows_setting",
        "organize_windows",
        "file_action",
        "media_control",
        "calculator_compute",
    }
)


@dataclass(frozen=True)
class BrokerDecision:
    """Result of pre-execution broker authorization."""

    allowed: bool
    status: str  # "allowed" | "blocked" | "denied" | "surface_violation"
    reason_code: str
    explanation: str


def _is_broker_debug_enabled() -> bool:
    flag = os.environ.get("PILL_DEBUG_BROKER", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


class _BrokerTelemetry:
    """Thread-safe broker authorization & reduction audit counters and debug ring."""

    def __init__(self, maxlen: int = 128) -> None:
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._events: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._counts: dict[str, int] = {
            "authorizations": 0,
            "allowed": 0,
            "blocked": 0,
            "denied": 0,
            "surface_violation": 0,
            "confirmed": 0,
            "confirmation_errors": 0,
            "reductions": 0,
            "reduction_failures": 0,
        }

    def record_auth(self, *, tool: str, decision: BrokerDecision, elapsed_us: float) -> None:
        debug_on = _is_broker_debug_enabled()
        with self._lock:
            self._counts["authorizations"] += 1
            if decision.status in self._counts:
                self._counts[decision.status] += 1
            if decision.reason_code == "confirmed":
                self._counts["confirmed"] += 1
            elif decision.reason_code in ("confirmation_error", "non_boolean_confirmation"):
                self._counts["confirmation_errors"] += 1
            if debug_on:
                self._events.append(
                    {
                        "t_ms": round((time.monotonic() - self._started) * 1000.0, 3),
                        "kind": "auth",
                        "tool": tool,
                        "status": decision.status,
                        "reason": decision.reason_code,
                        "us": round(elapsed_us, 1),
                    }
                )
        if decision.status in ("blocked", "surface_violation"):
            logger.warning("broker.%s tool=%s reason=%s us=%.1f", decision.status, tool, decision.reason_code, elapsed_us)
        elif debug_on and logger.isEnabledFor(logging.DEBUG):
            logger.debug("broker.%s tool=%s reason=%s us=%.1f", decision.status, tool, decision.reason_code, elapsed_us)

    def record_reduction(self, *, tool: str, ok: bool, error: str | None) -> None:
        debug_on = _is_broker_debug_enabled()
        with self._lock:
            self._counts["reductions"] += 1
            if not ok:
                self._counts["reduction_failures"] += 1
            if debug_on and not ok:
                self._events.append(
                    {
                        "t_ms": round((time.monotonic() - self._started) * 1000.0, 3),
                        "kind": "reduce_fail",
                        "tool": tool,
                        "error": (error or "")[:120],
                    }
                )
        if not ok and debug_on and logger.isEnabledFor(logging.DEBUG):
            logger.debug("broker.reduce_fail tool=%s error=%s", tool, (error or "")[:120])

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "debug_mode": _is_broker_debug_enabled(),
                "counts": dict(self._counts),
                "recent_events": list(self._events),
            }

    def reset(self) -> None:
        with self._lock:
            self._started = time.monotonic()
            self._events.clear()
            for k in self._counts:
                self._counts[k] = 0


_BROKER_TELEMETRY = _BrokerTelemetry()


def get_broker_debug_snapshot() -> dict[str, Any]:
    """Return thread-safe broker authorization and reduction telemetry."""
    return _BROKER_TELEMETRY.snapshot()


def reset_broker_debug_stats() -> None:
    """Reset in-memory broker debug counters and trace ring (for isolated tests)."""
    _BROKER_TELEMETRY.reset()


def format_broker_debug_report() -> str:
    """Render a compact summary of recent broker authorizations and reduction failures."""
    snap = _BROKER_TELEMETRY.snapshot()
    c = snap["counts"]
    lines = [
        f"[EffectBroker] auth={c['authorizations']} allowed={c['allowed']} confirmed={c['confirmed']} "
        f"denied={c['denied']} blocked={c['blocked']} surface_violations={c['surface_violation']} "
        f"confirm_err={c['confirmation_errors']} reductions={c['reductions']} reduce_fail={c['reduction_failures']}"
    ]
    for ev in snap["recent_events"][-6:]:
        if ev["kind"] == "auth":
            lines.append(f"  +{ev['t_ms']}ms auth {ev['status']} tool={ev['tool']} reason={ev['reason']} ({ev['us']}us)")
        else:
            lines.append(f"  +{ev['t_ms']}ms reduce_fail tool={ev['tool']} err={ev['error']}")
    return "\n".join(lines)


def _finish_auth(tool: str, decision: BrokerDecision, started: float) -> BrokerDecision:
    _BROKER_TELEMETRY.record_auth(
        tool=tool,
        decision=decision,
        elapsed_us=(time.perf_counter() - started) * 1_000_000.0,
    )
    return decision


def authorize_effect(
    *,
    tool_name: str,
    args: dict[str, Any],
    safety_mode: SafetyMode = "tiered",
    active_process: str = "",
    intent: str = "",
    provider_safety_decision: dict[str, Any] | None = None,
    surface_binding: SurfaceBinding | None = None,
    on_confirm: Callable[[str, str, dict[str, Any]], bool] | None = None,
) -> BrokerDecision:
    """Authorize one effect before dispatch across ALL routes (direct tools, CU, browser, guest)."""
    started = time.perf_counter()
    if not isinstance(tool_name, str) or not tool_name.strip():
        return _finish_auth(
            "<invalid>",
            BrokerDecision(False, "blocked", "invalid_tool_name", "Blocked empty or non-string tool name."),
            started,
        )
    norm_tool = tool_name.strip().lower()

    # 1. Surface isolation boundary: independent surfaces can NEVER call host Win32/shell/focus tools!
    if surface_binding is not None and surface_binding.isolation == "independent":
        if norm_tool in HOST_ONLY_TOOLS:
            return _finish_auth(
                norm_tool,
                BrokerDecision(
                    allowed=False,
                    status="surface_violation",
                    reason_code="host_fallback_forbidden",
                    explanation=(
                        f"Tool '{norm_tool}' requires host desktop control, which is forbidden on independent "
                        f"surface '{surface_binding.surface_id}' ({surface_binding.kind})."
                    ),
                ),
                started,
            )

    # 2. Unified pre-execution backend policy (block > confirm > allow; unknown fails closed)
    pol: PolicyDecision = evaluate_policy(
        norm_tool,
        args,
        safety_mode=safety_mode,
        active_process=active_process,
        intent=intent,
        provider_safety_decision=provider_safety_decision,
    )
    if pol.action == "block":
        return _finish_auth(
            norm_tool,
            BrokerDecision(
                allowed=False,
                status="blocked",
                reason_code=pol.reason_code,
                explanation=pol.explanation,
            ),
            started,
        )

    if pol.action == "confirm":
        if on_confirm is None:
            return _finish_auth(
                norm_tool,
                BrokerDecision(
                    allowed=False,
                    status="denied",
                    reason_code="confirmation_unavailable",
                    explanation=f"Confirmation required ({pol.explanation}), but no approval channel is bound.",
                ),
                started,
            )
        try:
            raw_approved = on_confirm(pol.explanation, tool_name, args)
        except Exception:
            logger.exception("broker.on_confirm raised tool=%s", norm_tool)
            return _finish_auth(
                norm_tool,
                BrokerDecision(
                    allowed=False,
                    status="denied",
                    reason_code="confirmation_error",
                    explanation=f"Confirmation callback failed; failing closed: {pol.explanation}",
                ),
                started,
            )
        if type(raw_approved) is not bool:
            logger.warning("broker.non_boolean_confirmation tool=%s type=%s", norm_tool, type(raw_approved).__name__)
            return _finish_auth(
                norm_tool,
                BrokerDecision(
                    allowed=False,
                    status="denied",
                    reason_code="non_boolean_confirmation",
                    explanation="Confirmation callback returned a non-boolean value; failing closed.",
                ),
                started,
            )
        if not raw_approved:
            return _finish_auth(
                norm_tool,
                BrokerDecision(
                    allowed=False,
                    status="denied",
                    reason_code="user_denied",
                    explanation=f"User declined confirmation: {pol.explanation}",
                ),
                started,
            )
        return _finish_auth(
            norm_tool,
            BrokerDecision(allowed=True, status="allowed", reason_code="confirmed", explanation=pol.explanation),
            started,
        )

    if pol.action != "allow":
        return _finish_auth(
            norm_tool,
            BrokerDecision(
                allowed=False,
                status="blocked",
                reason_code="unknown_policy_verdict",
                explanation="Policy returned an unrecognized verdict; failing closed.",
            ),
            started,
        )

    return _finish_auth(
        norm_tool,
        BrokerDecision(allowed=True, status="allowed", reason_code=pol.reason_code, explanation=pol.explanation),
        started,
    )


def _finish_reduction(tool: str, ok: bool, error: str | None) -> tuple[bool, str | None]:
    _BROKER_TELEMETRY.record_reduction(tool=tool, ok=ok, error=error)
    return ok, error


def reduce_direct_tool_result(tool_name: str, data: dict[str, Any]) -> tuple[bool, str | None]:
    """Truthfully reduce a direct tool's output dictionary into `(ok, safe_error)`.

    Ensures a cancelled/partial stroke batch, non-zero/malformed command exit, failed stop,
    or unverified launch NEVER returns `ok=True`.
    """
    norm_tool = tool_name.strip().lower() if isinstance(tool_name, str) else "<invalid>"
    if not isinstance(data, dict):
        return _finish_reduction(norm_tool, False, f"Tool '{norm_tool}' returned malformed non-dict output.")

    if norm_tool in ("mouse_draw_strokes", "draw_in_canvas"):
        st = str(data.get("status", "")).lower()
        if st in ("verified", "preview"):
            return _finish_reduction(norm_tool, True, None)
        err = str(data.get("error") or f"Drawing ended with status '{st or 'unknown'}'.")
        return _finish_reduction(norm_tool, False, err)

    if norm_tool == "run_command":
        rc = data.get("returncode")
        if rc is not None:
            if type(rc) is bool:
                return _finish_reduction(norm_tool, False, f"Command returned invalid boolean exit status ({rc!r}).")
            try:
                rc_int = int(rc)
            except (TypeError, ValueError):
                return _finish_reduction(norm_tool, False, f"Command returned invalid exit status ({rc!r}).")
            if rc_int != 0:
                return _finish_reduction(norm_tool, False, f"Command exited with non-zero status ({rc_int}).")

    if norm_tool == "agent_stop":
        if data.get("stopped") is False and data.get("reason") not in ("no_active_run",):
            return _finish_reduction(norm_tool, False, f"Stop was not accepted ({data.get('reason', 'unknown')}).")

    if norm_tool == "agent_steer":
        if data.get("steered") is False:
            return _finish_reduction(norm_tool, False, f"Steering rejected ({data.get('error', 'unknown')}).")

    if norm_tool == "launch_app" and (data.get("ambiguous") is True or data.get("launched") is False):
        return _finish_reduction(
            norm_tool,
            False,
            str(
                data.get("hint")
                or data.get("error")
                or "App could not be matched with high confidence — ask the user which installed app they want and bind it via app_manage."
            ),
        )
    if norm_tool in ("launch_app", "open_url", "web_search") and data.get("window_ready") is False:
        return _finish_reduction(
            norm_tool,
            False,
            "Launch was requested, but the intended foreground window is not ready. Check existing windows before retrying.",
        )
    if norm_tool == "focus_window" and data.get("focused") is False:
        return _finish_reduction(norm_tool, False, "The intended window could not be brought to the foreground.")
    if data.get("claim_done_allowed") is False or data.get("verified") is False:
        return _finish_reduction(
            norm_tool,
            False,
            str(
                data.get("error")
                or data.get("hint")
                or data.get("summary")
                or f"Tool '{norm_tool}' did not independently verify completion."
            ),
        )

    if data.get("ok") is False or data.get("error"):
        return _finish_reduction(norm_tool, False, str(data.get("error") or f"Tool '{norm_tool}' reported failure."))

    return _finish_reduction(norm_tool, True, None)
