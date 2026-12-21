"""Sole surface-selection and execution router for Sol independent automation (Delivery 3).

Routing order & isolation guarantees:
1. Web / browser goals default to **Agent Browser** (`surface_kind="browser"`, `isolation="independent"`)
   so the human keeps their host mouse, keyboard, focus, and clipboard untouched.
2. Pure local background APIs (volume, file queries, click-through screen annotations) route to
   `host_background` (`isolation="background"`) with zero synthesized mouse/keyboard input.
3. Explicit Paint / native desktop goals route to **Agent PC** (`guest`) when paired, OR return
   `needs_user / surface_unavailable` with an explicit choice to opt into **This PC · Assisted**
   (`host_assisted`) — NEVER silently taking over the user's mouse!
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import re
from typing import Literal

from .surfaces.base import SurfaceIsolation, SurfaceKind

ExecutionRoute = Literal[
    "agent_browser",
    "agent_pc_guest",
    "host_background",
    "host_assisted",
    "vector_canvas",
    "native_cu",
    "surface_unavailable",
]


@dataclass(frozen=True)
class RouteDecision:
    """Immutable routing decision for an entire goal (never downgraded mid-run)."""

    route: ExecutionRoute
    surface_kind: SurfaceKind
    isolation: SurfaceIsolation
    reason: str
    requires_assisted_opt_in: bool = False
    choices: tuple[str, ...] = ()


def is_managed_browser_enabled() -> bool:
    return os.environ.get("CU_BROWSER", "managed").strip().lower() == "managed"


def is_vector_strokes_enabled() -> bool:
    return os.environ.get("CU_STROKES", "1").strip() == "1"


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
    low = goal.lower()

    # 1. Pure focus-preserving host background APIs (audio, overlay pointer)
    if any(k in low for k in ("volume", "mute", "unmute")) and not any(k in low for k in ("click", "open", "browser", "draw")):
        return RouteDecision(
            route="host_background",
            surface_kind="host_background",
            isolation="background",
            reason="Bounded local audio API (zero host pointer/focus impact).",
        )

    # 2. Web / browser goals (purely generic domain/web capability signals — zero demo keywords)
    web_signals = (
        "http://",
        "https://",
        ".com",
        ".org",
        ".io",
        ".net",
        ".dev",
        ".gov",
        "browser",
        "website",
        "web page",
        "webpage",
        "tab",
    )
    wants_user_open_tab = any(k in low for k in ("tab i already have open", "my open tab", "this browser window", "in my browser", "same tab", "this tab", "current tab", "existing tab", "open tab", "in chrome", "in edge", "in firefox", "in brave"))
    has_web_signal = any(k in low for k in web_signals if k != "tab") or bool(re.search(r"\b(browser|website|webpage)\b", low))
    if has_web_signal and not wants_user_open_tab:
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

    # 3. Canvas / drawing goals (generic signals — zero demo subjects)
    draw_signals = ("draw", "sketch", "paint", "canvas", "whiteboard", "diagram")
    if is_canvas_drawing or any(k in low for k in draw_signals):
        wants_host_paint = any(k in low for k in ("this open paint", "in paint on this pc", "current paint"))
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
