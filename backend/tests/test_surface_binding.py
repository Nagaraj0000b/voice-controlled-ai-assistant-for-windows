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


def test_router_word_boundaries_prevent_substring_misrouting_and_emit_redacted_telemetry() -> None:
    from app.router import format_router_debug_report, get_router_debug_snapshot, reset_router_debug_stats

    reset_router_debug_stats()

    # "commute" contains "mute" -> MUST route to web browser, NOT host_background audio!
    r_commute = select_execution_route("Check my commute time on maps.google.com", has_managed_browser=True)
    assert r_commute.route == "agent_browser"

    # "withdraw" / "drawer" contain "draw" -> MUST NOT misroute to canvas drawing!
    r_withdraw = select_execution_route("Withdraw 50 dollars from my account", has_managed_browser=True, allow_host_assisted=False)
    assert r_withdraw.route == "surface_unavailable"
    r_drawer = select_execution_route("Open the app drawer", has_managed_browser=True, allow_host_assisted=False)
    assert r_drawer.route == "surface_unavailable"

    # Empty / malformed goal fails cleanly without crashing
    assert select_execution_route("").route == "surface_unavailable"
    assert select_execution_route("   ").route == "surface_unavailable"
    assert select_execution_route(None).route == "surface_unavailable"  # type: ignore[arg-type]

    secret_goal = "Check my secret_project_xyz.com dashboard"
    assert select_execution_route(secret_goal, has_managed_browser=True).route == "agent_browser"
    snap = get_router_debug_snapshot()
    report = format_router_debug_report()
    assert snap["total"] == 7
    assert "[Router]" in report
    assert "secret_project_xyz" not in str(snap)
    assert "secret_project_xyz" not in report


def test_surface_registry_prevents_hijack_bounds_memory_and_supports_run_unbind() -> None:
    reg = SurfaceRegistry(max_surfaces=2, max_run_bindings=3)
    g1 = GuestPCSurface(owner_id="owner_a", guest_link=None)
    b1 = reg.register(g1, run_id="run_1")

    # Foreign owner cannot unregister or unbind
    assert reg.unregister(b1.surface_id, owner_id="owner_b") is None
    assert reg.unbind_run("run_1", owner_id="owner_b") is False
    assert reg.get(b1.surface_id, owner_id="owner_a") is g1

    # Foreign owner cannot hijack existing run_id
    g_foreign = GuestPCSurface(owner_id="owner_b", guest_link=None)
    try:
        reg.register(g_foreign, run_id="run_1")
        assert False, "Expected ValueError on cross-owner run hijack"
    except ValueError:
        pass

    # Owner can unbind run while keeping surface alive
    assert reg.unbind_run("run_1", owner_id="owner_a") is True
    assert reg.get_for_run("run_1", owner_id="owner_a") is None
    assert reg.get(b1.surface_id, owner_id="owner_a") is g1

    # Evicts oldest surfaces past max_surfaces=2
    g2 = GuestPCSurface(owner_id="owner_a", guest_link=None)
    g3 = GuestPCSurface(owner_id="owner_a", guest_link=None)
    reg.register(g2, run_id="run_2")
    reg.register(g3, run_id="run_3")
    snap = reg.debug_snapshot()
    assert snap["surfaces"] == 2
    assert snap["stats"]["evicted_surfaces"] == 1
    assert "[SurfaceRegistry]" in reg.format_debug_report()


def test_guest_surface_enforces_binding_owner_and_lease_deadline_before_network() -> None:
    import asyncio
    import time
    from app.surfaces.base import BoundAction, Intent, LeaseToken, Observation, Predicate, Receipt

    class _FakeLink:
        is_paired = True
        calls = 0

        async def perform(self, *_args):
            self.calls += 1
            raise AssertionError("Link perform must not be called on rejected actions")

        async def verify(self, *_args):
            self.calls += 1
            raise AssertionError("Link verify must not be called on foreign receipts")

    link = _FakeLink()
    surf = GuestPCSurface(owner_id="owner_a", guest_link=link)
    foreign_binding = SurfaceBinding(
        surface_id="other_surf",
        kind="guest",
        isolation="independent",
        owner_id="owner_b",
        instance_epoch=1,
    )

    async def _run() -> None:
        # Cross-surface observation in resolve() fails closed
        bad_obs = Observation(
            binding=foreign_binding,
            frame_id="f1",
            monotonic_ns=1,
            epoch=1,
            target_fingerprint="x",
            input_space="physical_px",
            width=1280,
            height=720,
        )
        try:
            await surf.resolve(bad_obs, Intent(op="click"))
            assert False, "Expected ValueError on cross-surface observation"
        except ValueError:
            pass

        valid_lease = LeaseToken(run_id="r1", owner_id="owner_a", revision=1, generation=1, deadline_monotonic=time.monotonic() + 10.0)
        bad_action = BoundAction(
            binding=foreign_binding,
            action_id="a1",
            frame_id="f1",
            op="click",
            target_id=None,
            args={},
            expected_effect="pixel_change",
        )
        r_bind = await surf.perform(bad_action, valid_lease)
        assert r_bind.status == "rejected" and r_bind.detail == "surface_binding_mismatch"

        good_action = BoundAction(
            binding=surf.binding,
            action_id="a2",
            frame_id="f1",
            op="click",
            target_id=None,
            args={},
            expected_effect="pixel_change",
        )
        foreign_lease = LeaseToken(run_id="r1", owner_id="owner_b", revision=1, generation=1, deadline_monotonic=time.monotonic() + 10.0)
        r_own = await surf.perform(good_action, foreign_lease)
        assert r_own.status == "rejected" and r_own.detail == "lease_owner_mismatch"

        expired_lease = LeaseToken(run_id="r1", owner_id="owner_a", revision=1, generation=1, deadline_monotonic=time.monotonic() - 1.0)
        r_exp = await surf.perform(good_action, expired_lease)
        assert r_exp.status == "rejected" and r_exp.detail == "lease_deadline_expired"

        foreign_receipt = Receipt(binding=foreign_binding, action_id="a3", status="issued")
        ev = await surf.verify(foreign_receipt, Predicate(kind="pixel_change"))
        assert ev.outcome == "unknown"

    asyncio.run(_run())
    assert link.calls == 0
    assert surf.debug_snapshot()["available"] is True
