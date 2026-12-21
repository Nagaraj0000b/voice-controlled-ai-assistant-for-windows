"""Sol Delivery 3 tests: SurfaceBinding immutability, router isolation, and SurfaceRegistry owner scoping."""

from __future__ import annotations

import pytest

from app.canvas_registry import CanvasRegistry
from app.geometry import RectPx
from app.router import select_execution_route
from app.surfaces import SurfaceBinding, SurfaceRegistry
from app.surfaces.guest import GuestPCSurface, GuestUnavailableError


def test_router_defaults_web_to_independent_browser_and_never_silently_steals_mouse() -> None:
    r_web = select_execution_route("Find Mira on Chess.com and open challenge review", has_managed_browser=True)
    assert r_web.route == "agent_browser" and r_web.isolation == "independent"

    # When browser is unavailable and user hasn't opted in -> surface_unavailable (NO silent mouse takeover!)
    r_unavail = select_execution_route("Find Mira on Chess.com", has_managed_browser=False, allow_host_assisted=False)
    assert r_unavail.route == "surface_unavailable" and r_unavail.requires_assisted_opt_in is True

    # Volume API stays background (zero pointer/focus)
    r_vol = select_execution_route("Turn down this PC's volume to 30%")
    assert r_vol.route == "host_background" and r_vol.isolation == "background"

    # Explicit native Paint on this PC without opt-in requires explicit assisted handoff
    r_paint = select_execution_route("Draw an elephant in this open Paint document", has_guest_pc=False, allow_host_assisted=False)
    assert r_paint.route == "surface_unavailable" and r_paint.requires_assisted_opt_in is True


def test_surface_registry_owner_isolation_and_canvas_registration_validation() -> None:
    reg = SurfaceRegistry()
    guest = GuestPCSurface(owner_id="owner_a", guest_link=None)
    b = reg.register(guest, run_id="run_1")
    assert reg.get(b.surface_id, owner_id="owner_a") is guest
    assert reg.get(b.surface_id, owner_id="owner_b") is None
    assert reg.get_for_run("run_1", owner_id="owner_b") is None
    assert guest.available is False

    # Server-owned canvas registry rejects stale/foreign/mismatched registrations
    creg = CanvasRegistry()
    c = creg.register(owner_id="owner_a", hwnd=42, safe_rect=RectPx(10, 10, 400, 300))
    assert creg.resolve_and_validate(owner_id="owner_a", canvas_id=c.canvas_id, frame_id=c.frame_id, current_hwnd=42) == c
    with pytest.raises(ValueError, match="Stale"):
        creg.resolve_and_validate(owner_id="owner_a", canvas_id=c.canvas_id, frame_id="wrong_frame", current_hwnd=42)
    with pytest.raises(ValueError, match="different owner"):
        creg.resolve_and_validate(owner_id="owner_b", canvas_id=c.canvas_id, frame_id=c.frame_id, current_hwnd=42)
    with pytest.raises(ValueError, match="focus changed"):
        creg.resolve_and_validate(owner_id="owner_a", canvas_id=c.canvas_id, frame_id=c.frame_id, current_hwnd=99)
