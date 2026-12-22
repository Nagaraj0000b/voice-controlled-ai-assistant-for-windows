"""Sol Delivery 1 & 2 tests: unified EffectBroker policy, confirmation, surface isolation, and typed reduction."""

from __future__ import annotations

from app.effect_broker import authorize_effect, reduce_direct_tool_result
from app.surfaces.base import SurfaceBinding


def test_independent_browser_surface_blocks_host_tools() -> None:
    binding = SurfaceBinding(
        surface_id="b1",
        kind="browser",
        isolation="independent",
        owner_id="owner1",
        instance_epoch=1,
    )
    for host_tool in ("mouse_click", "keyboard_type", "open_url", "clipboard_action", "run_command", "focus_window"):
        dec = authorize_effect(tool_name=host_tool, args={}, surface_binding=binding)
        assert dec.allowed is False
        assert dec.status == "surface_violation"
        assert dec.reason_code == "host_fallback_forbidden"


def test_broker_enforces_confirmation_on_direct_tools_and_fails_closed_without_channel() -> None:
    # Normal close_window runs directly in tiered mode without confirmation
    d_close = authorize_effect(tool_name="close_window", args={"title_or_process": "Notepad"}, safety_mode="tiered")
    assert d_close.allowed is True

    # Destructive direct tool without on_confirm channel MUST fail closed (denied)
    d_no_chan = authorize_effect(tool_name="run_command", args={"command": "Get-Process"}, safety_mode="tiered")
    assert d_no_chan.allowed is False and d_no_chan.status == "denied"

    # Explicit user denial -> denied
    d_deny = authorize_effect(
        tool_name="run_command",
        args={"command": "Get-Process"},
        safety_mode="tiered",
        on_confirm=lambda *_: False,
    )
    assert d_deny.allowed is False and d_deny.reason_code == "user_denied"

    # Explicit user approval -> allowed
    d_allow = authorize_effect(
        tool_name="run_command",
        args={"command": "Get-Process"},
        safety_mode="tiered",
        on_confirm=lambda *_: True,
    )
    assert d_allow.allowed is True and d_allow.reason_code == "confirmed"


def test_direct_tool_typed_result_reduction_never_hides_failures() -> None:
    assert reduce_direct_tool_result("mouse_draw_strokes", {"status": "cancelled"})[0] is False
    assert reduce_direct_tool_result("mouse_draw_strokes", {"status": "partial"})[0] is False
    assert reduce_direct_tool_result("mouse_draw_strokes", {"status": "preview"})[0] is True
    assert reduce_direct_tool_result("mouse_draw_strokes", {"status": "verified"})[0] is True
    assert reduce_direct_tool_result("run_command", {"returncode": 1, "stdout": ""})[0] is False
    assert reduce_direct_tool_result("run_command", {"returncode": 0, "stdout": "ok"})[0] is True
    assert reduce_direct_tool_result("agent_steer", {"steered": False, "error": "stale_revision"})[0] is False


def test_execute_tool_sync_fails_closed_on_confirm_without_channel() -> None:
    """Direct tool execution must route through authorize_effect and deny confirm without WS."""
    from app.main import runtime
    from app.schemas import ToolExecutionRequest

    res = runtime.execute_tool_sync(
        ToolExecutionRequest(
            request_id="req_confirm_no_ws",
            tool_name="run_command",
            args={"command": "Get-Process"},
            safety_mode="tiered",
        ),
        owner_id="test_owner",
        websocket=None,
    )
    assert res.ok is False
    assert res.data["denied"] is True
    assert res.data["status"] == "denied"
    assert res.data["reason_code"] == "confirmation_unavailable"


def test_broker_auto_mode_allows_without_confirmation_channel_but_keeps_hard_blocks() -> None:
    """Full Auto approves confirmable tools immediately without on_confirm, while preserving hard blocks."""
    d_auto = authorize_effect(
        tool_name="run_command",
        args={"command": "Get-Process"},
        safety_mode="auto",
        on_confirm=None,
    )
    assert d_auto.allowed is True
    assert d_auto.status == "allowed"
    assert d_auto.reason_code == "auto_approved"

    d_hard_block = authorize_effect(
        tool_name="run_command",
        args={"command": "format C:"},
        safety_mode="auto",
        on_confirm=lambda *_: True,
    )
    assert d_hard_block.allowed is False
    assert d_hard_block.status == "blocked"
