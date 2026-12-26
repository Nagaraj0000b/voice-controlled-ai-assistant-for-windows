"""Sole surface-selection and execution router for Sol independent automation (Delivery 3).

Routing order & isolation guarantees:
1. Web / browser goals default to **Agent Browser** (`surface_kind="browser"`, `isolation="independent"`)
   so the human keeps their host mouse, keyboard, focus, and clipboard untouched.
2. Pure local background APIs (volume, mute/unmute) route to `host_background`
   (`isolation="background"`) with zero synthesized mouse/keyboard input.
3. Explicit Paint / native desktop goals route to **Agent PC** (`guest`) when paired, OR return
   `needs_user / surface_unavailable` with an explicit choice to opt into **This PC · Assisted**
   (`host_assisted`) — NEVER silently taking over the user's mouse!
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import os
import re
import threading
import time
from typing import Any, Literal

from .surfaces.base import SurfaceIsolation, SurfaceKind

logger = logging.getLogger(__name__)

ExecutionRoute = Literal[
    "agent_browser",
    "agent_pc_guest",
    "host_background",
    "host_assisted",
    "vector_canvas",
    "native_cu",
    "surface_unavailable",
]

# Pre-compiled word-boundary matchers prevent substring false positives
# (e.g. "commute" != "mute", "withdraw"/"drawer" != "draw").
_AUDIO_SIGNAL_RE = re.compile(r"\b(?:volume|mute|unmute)\b")
_AUDIO_DISQUALIFY_RE = re.compile(r"\b(?:click|open|browser|draw)\b")

_WEB_SIGNAL_RE = re.compile(
    r"(?:https?://|\b(?:browser|website|web\s+page|webpage)\b|(?<![\w/\\])[a-z0-9_-]+(?:\.[a-z0-9_-]+)*\.(?:com|org|io|net|dev|gov)\b)"
)
_USER_OPEN_TAB_RE = re.compile(
    r"\b(?:tab i already have open|my open tab|this browser window|in my browser|"
    r"same tab|this tab|current tab|existing tab|open tab|in chrome|in edge|in firefox|in brave)\b"
)

_DRAW_SIGNAL_RE = re.compile(r"\b(?:draw|sketch|paint|canvas|whiteboard|diagram)\b")
_HOST_PAINT_RE = re.compile(r"\b(?:this open paint|in paint on this pc|current paint)\b")


@dataclass(frozen=True)
class RouteDecision:
    """Immutable routing decision for an entire goal (never downgraded mid-run)."""

    route: ExecutionRoute
    surface_kind: SurfaceKind
    isolation: SurfaceIsolation
    reason: str
    requires_assisted_opt_in: bool = False
    choices: tuple[str, ...] = ()


def _is_router_debug_enabled() -> bool:
    flag = os.environ.get("PILL_DEBUG_ROUTER", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


class _RouterTelemetry:
    """Thread-safe, privacy-redacted routing counters and testing-mode trace ring."""

    def __init__(self, maxlen: int = 128) -> None:
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._events: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._total = 0
        self._by_route: dict[str, int] = {}

    def record(self, *, goal_len: int, decision: RouteDecision, elapsed_us: float) -> None:
        debug_on = _is_router_debug_enabled()
        with self._lock:
            self._total += 1
            self._by_route[decision.route] = self._by_route.get(decision.route, 0) + 1
            if debug_on:
                self._events.append(
                    {
                        "t_ms": round((time.monotonic() - self._started) * 1000.0, 3),
                        "goal_len": goal_len,
                        "route": decision.route,
                        "surface": decision.surface_kind,
                        "isolation": decision.isolation,
                        "opt_in": decision.requires_assisted_opt_in,
                        "us": round(elapsed_us, 1),
                    }
                )
        if debug_on and logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "router.select route=%s surface=%s isolation=%s goal_len=%d us=%.1f",
                decision.route,
                decision.surface_kind,
                decision.isolation,
                goal_len,
                elapsed_us,
            )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "debug_mode": _is_router_debug_enabled(),
                "total": self._total,
                "by_route": dict(self._by_route),
                "recent_decisions": list(self._events),
            }

    def reset(self) -> None:
        with self._lock:
            self._started = time.monotonic()
            self._events.clear()
            self._total = 0
            self._by_route.clear()


_ROUTER_TELEMETRY = _RouterTelemetry()


def get_router_debug_snapshot() -> dict[str, Any]:
    """Return thread-safe redacted routing counters and recent decisions."""
    return _ROUTER_TELEMETRY.snapshot()


def reset_router_debug_stats() -> None:
    """Reset in-memory router debug telemetry (for isolated tests)."""
    _ROUTER_TELEMETRY.reset()


def format_router_debug_report() -> str:
    """Render a compact summary of recent route selections."""
    snap = _ROUTER_TELEMETRY.snapshot()
    parts = ", ".join(f"{k}={v}" for k, v in sorted(snap["by_route"].items())) or "none"
    lines = [f"[Router] total={snap['total']} routes=({parts})"]
    for ev in snap["recent_decisions"][-6:]:
        lines.append(
            f"  +{ev['t_ms']}ms route={ev['route']} surface={ev['surface']} "
            f"iso={ev['isolation']} goal_len={ev['goal_len']} ({ev['us']}us)"
        )
    return "\n".join(lines)


def is_managed_browser_enabled() -> bool:
    return os.environ.get("CU_BROWSER", "managed").strip().lower() == "managed"


def is_vector_strokes_enabled() -> bool:
    return os.environ.get("CU_STROKES", "1").strip() == "1"


def _compute_route(
    goal: str,
    *,
    has_managed_browser: bool,
    has_guest_pc: bool,
    allow_host_assisted: bool,
    is_canvas_drawing: bool,
    prefer_vision_fallback: bool,
) -> RouteDecision:
    if not isinstance(goal, str) or not goal.strip():
        return RouteDecision(
            route="surface_unavailable",
            surface_kind="host_assisted",
            isolation="assisted",
            reason="Empty or invalid goal; refusing implicit desktop dispatch.",
            requires_assisted_opt_in=True,
        )

    low = goal.lower()

    # 1. Pure focus-preserving host background APIs (audio)
    if _AUDIO_SIGNAL_RE.search(low) and not _AUDIO_DISQUALIFY_RE.search(low):
        return RouteDecision(
            route="host_background",
            surface_kind="host_background",
            isolation="background",
            reason="Bounded local audio API (zero host pointer/focus impact).",
        )

    # 2. Web / browser goals (purely generic domain/web capability signals)
    if _WEB_SIGNAL_RE.search(low) and not _USER_OPEN_TAB_RE.search(low):
        if has_managed_browser:
            return RouteDecision(
                route="agent_browser",
                surface_kind="browser",
                isolation="independent",
                reason="Independent headless Agent Browser keeps host mouse/keyboard untouched.",
            )
        if allow_host_assisted:
            return RouteDecision(
                route="host_assisted",
                surface_kind="host_assisted",
                isolation="assisted",
                reason="Agent Browser unavailable; user explicitly opted into This PC (assisted).",
            )
        return RouteDecision(
            route="surface_unavailable",
            surface_kind="browser",
            isolation="independent",
            reason="Agent Browser runtime is unavailable; refusing silent host mouse takeover.",
            requires_assisted_opt_in=True,
            choices=("Install/enable Agent Browser", "Opt into This PC (assisted)"),
        )

    # 3. Canvas / drawing goals
    if is_canvas_drawing or _DRAW_SIGNAL_RE.search(low):
        wants_host_paint = bool(_HOST_PAINT_RE.search(low))
        if not wants_host_paint and has_managed_browser and is_vector_strokes_enabled():
            return RouteDecision(
                route="agent_browser",
                surface_kind="browser",
                isolation="independent",
                reason="Independent Agent Browser canvas with verified vector strokes.",
            )
        if has_guest_pc:
            return RouteDecision(
                route="agent_pc_guest",
                surface_kind="guest",
                isolation="independent",
                reason="Isolated Agent PC guest session for native Paint drawing.",
            )
        if allow_host_assisted:
            return RouteDecision(
                route="vector_canvas" if is_vector_strokes_enabled() else "host_assisted",
                surface_kind="host_assisted",
                isolation="assisted",
                reason="Explicitly opted into This PC (assisted) Paint canvas.",
            )
        return RouteDecision(
            route="surface_unavailable",
            surface_kind="host_assisted",
            isolation="assisted",
            reason="Drawing in the current Paint window requires explicit This PC (assisted) handoff.",
            requires_assisted_opt_in=True,
            choices=("Draw in independent Agent Canvas", "Hand off This PC (assisted)"),
        )

    # 4. Unrestricted native Windows work -> Agent PC guest if paired, else require explicit assisted opt-in
    if has_guest_pc:
        return RouteDecision(
            route="agent_pc_guest",
            surface_kind="guest",
            isolation="independent",
            reason="Isolated Agent PC guest workspace.",
        )

    if allow_host_assisted:
        return RouteDecision(
            route="host_assisted" if not prefer_vision_fallback else "native_cu",
            surface_kind="host_assisted",
            isolation="assisted",
            reason="Explicitly opted into This PC (assisted) desktop control.",
        )

    return RouteDecision(
        route="surface_unavailable",
        surface_kind="host_assisted",
        isolation="assisted",
        reason="Native desktop control requires either a paired Agent PC or explicit This PC (assisted) opt-in.",
        requires_assisted_opt_in=True,
        choices=("Pair Agent PC", "Opt into This PC (assisted)"),
    )


def select_execution_route(
    goal: str,
    *,
    has_managed_browser: bool = True,
    has_guest_pc: bool = False,
    allow_host_assisted: bool = False,
    has_uia_target: bool = False,
    is_canvas_drawing: bool = False,
    prefer_vision_fallback: bool = False,
) -> RouteDecision:
    """Route a goal ONCE to its authoritative surface without silent host fallback."""
    started = time.perf_counter()
    decision = _compute_route(
        goal,
        has_managed_browser=has_managed_browser,
        has_guest_pc=has_guest_pc,
        allow_host_assisted=allow_host_assisted,
        is_canvas_drawing=is_canvas_drawing,
        prefer_vision_fallback=prefer_vision_fallback,
    )
    elapsed_us = (time.perf_counter() - started) * 1_000_000.0
    _ROUTER_TELEMETRY.record(
        goal_len=len(goal) if isinstance(goal, str) else 0,
        decision=decision,
        elapsed_us=elapsed_us,
    )
    return decision
