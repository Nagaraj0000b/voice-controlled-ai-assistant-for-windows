"""Unified Effect Broker enforcing policy, confirmation, surface isolation, and typed results (Sol Delivery 1 & 2).

Every delegated and direct Live tool passes through this broker:
- Policy `block` dominates unconditionally.
- Policy `confirm` ALWAYS requires an explicit, bound confirmation callback (never bypassed on direct tools!).
- Independent surfaces (`browser`, `guest`) are structurally forbidden from invoking host input/focus/clipboard/shell tools.
- Direct-tool results are reduced truthfully (non-zero command exit, cancelled/partial stroke batches,
  failed stops, or unverified launches NEVER collapse into `ok=True`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .policy import PolicyDecision, SafetyMode, evaluate_policy
from .surfaces.base import SurfaceBinding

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
    }
)


@dataclass(frozen=True)
class BrokerDecision:
    """Result of pre-execution broker authorization."""

    allowed: bool
    status: str  # "allowed" | "blocked" | "denied" | "surface_violation"
    reason_code: str
    explanation: str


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
    # 1. Surface isolation boundary: independent surfaces can NEVER call host Win32/shell/focus tools!
    if surface_binding is not None and surface_binding.isolation == "independent":
        if tool_name in HOST_ONLY_TOOLS:
            return BrokerDecision(
                allowed=False,
                status="surface_violation",
                reason_code="host_fallback_forbidden",
                explanation=(
                    f"Tool '{tool_name}' requires host desktop control, which is forbidden on independent "
                    f"surface '{surface_binding.surface_id}' ({surface_binding.kind})."
                ),
            )

    # 2. Unified pre-execution backend policy (block > confirm > allow; unknown fails closed)
    pol: PolicyDecision = evaluate_policy(
        tool_name,
        args,
        safety_mode=safety_mode,
        active_process=active_process,
        intent=intent,
        provider_safety_decision=provider_safety_decision,
    )
    if pol.action == "block":
        return BrokerDecision(
            allowed=False,
            status="blocked",
            reason_code=pol.reason_code,
            explanation=pol.explanation,
        )

    if pol.action == "confirm":
        if on_confirm is None:
            return BrokerDecision(
                allowed=False,
                status="denied",
                reason_code="confirmation_unavailable",
                explanation=f"Confirmation required ({pol.explanation}), but no approval channel is bound.",
            )
        approved = bool(on_confirm(pol.explanation, tool_name, args))
        if not approved:
            return BrokerDecision(
                allowed=False,
                status="denied",
                reason_code="user_denied",
                explanation=f"User declined confirmation: {pol.explanation}",
            )
        return BrokerDecision(allowed=True, status="allowed", reason_code="confirmed", explanation=pol.explanation)

    if pol.action != "allow":
        return BrokerDecision(
            allowed=False,
            status="blocked",
            reason_code="unknown_policy_verdict",
            explanation="Policy returned an unrecognized verdict; failing closed.",
        )

    return BrokerDecision(allowed=True, status="allowed", reason_code=pol.reason_code, explanation=pol.explanation)


def reduce_direct_tool_result(tool_name: str, data: dict[str, Any]) -> tuple[bool, str | None]:
    """Truthfully reduce a direct tool's output dictionary into `(ok, safe_error)`.

    Ensures a cancelled/partial stroke batch, non-zero command exit, failed stop,
    or unverified launch NEVER returns `ok=True`.
    """
    if not isinstance(data, dict):
        return False, f"Tool '{tool_name}' returned malformed non-dict output."

    if tool_name == "mouse_draw_strokes" or tool_name == "draw_in_canvas":
        st = str(data.get("status", "")).lower()
        if st in ("verified", "preview"):
            return True, None
        err = str(data.get("error") or f"Drawing ended with status '{st or 'unknown'}'.")
        return False, err

    if tool_name == "run_command":
        rc = data.get("returncode")
        if rc is not None and int(rc) != 0:
            return False, f"Command exited with non-zero status ({rc})."

    if tool_name == "agent_stop":
        if data.get("stopped") is False and data.get("reason") not in ("no_active_run",):
            return False, f"Stop was not accepted ({data.get('reason', 'unknown')})."

    if tool_name == "agent_steer":
        if data.get("steered") is False:
            return False, f"Steering rejected ({data.get('error', 'unknown')})."

    if tool_name == "launch_app" and (data.get("ambiguous") is True or data.get("launched") is False):
        return False, str(
            data.get("hint")
            or data.get("error")
            or "App could not be matched with high confidence — ask the user which installed app they want and bind it via app_manage."
        )
    if tool_name in ("launch_app", "open_url", "web_search") and data.get("window_ready") is False:
        return False, "Launch was requested, but the intended foreground window is not ready. Check existing windows before retrying."
    if tool_name == "focus_window" and data.get("focused") is False:
        return False, "The intended window could not be brought to the foreground."
    if data.get("claim_done_allowed") is False or data.get("verified") is False:
        return False, str(
            data.get("error")
            or data.get("hint")
            or data.get("summary")
            or f"Tool '{tool_name}' did not independently verify completion."
        )

    if data.get("ok") is False or data.get("error"):
        return False, str(data.get("error") or f"Tool '{tool_name}' reported failure.")

    return True, None
