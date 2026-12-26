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


def test_surface_isolation_normalizes_case_and_covers_extended_host_tools() -> None:
    binding = SurfaceBinding(
        surface_id="b2",
        kind="browser",
        isolation="independent",
        owner_id="owner1",
        instance_epoch=2,
    )
    for tool in ("Mouse_Click", " RUN_COMMAND ", "uia_set_value", "ui_act", "file_action", "open_windows_setting"):
        dec = authorize_effect(tool_name=tool, args={}, surface_binding=binding)
        assert dec.allowed is False and dec.status == "surface_violation", tool


def test_broker_confirmation_fails_closed_on_non_boolean_and_exception() -> None:
    # String "false" MUST NOT be truthy-coerced via bool("false") == True!
    d_str = authorize_effect(
        tool_name="run_command",
        args={"command": "Get-Process"},
        safety_mode="tiered",
        on_confirm=lambda *_: "false",  # type: ignore[arg-type, return-value]
    )
    assert d_str.allowed is False and d_str.status == "denied" and d_str.reason_code == "non_boolean_confirmation"

    d_int = authorize_effect(
        tool_name="run_command",
        args={"command": "Get-Process"},
        safety_mode="tiered",
        on_confirm=lambda *_: 1,  # type: ignore[arg-type, return-value]
    )
    assert d_int.allowed is False and d_int.status == "denied" and d_int.reason_code == "non_boolean_confirmation"

    def _boom(*_args):
        raise RuntimeError("approval channel broke")

    d_err = authorize_effect(
        tool_name="run_command",
        args={"command": "Get-Process"},
        safety_mode="tiered",
        on_confirm=_boom,
    )
    assert d_err.allowed is False and d_err.status == "denied" and d_err.reason_code == "confirmation_error"


def test_reduce_direct_tool_result_rejects_malformed_returncode_and_types() -> None:
    # Boolean False must NOT coerce to exit code 0!
    ok_bool, err_bool = reduce_direct_tool_result("run_command", {"returncode": False})
    assert ok_bool is False and err_bool and "boolean" in err_bool

    # Non-integer exit code must NOT raise ValueError
    ok_str, err_str = reduce_direct_tool_result("run_command", {"returncode": "timeout"})
    assert ok_str is False and err_str and "invalid exit status" in err_str

    # Case-insensitive tool name + non-dict output
    assert reduce_direct_tool_result("RUN_COMMAND", {"returncode": 2})[0] is False
    assert reduce_direct_tool_result("run_command", "not-a-dict")[0] is False  # type: ignore[arg-type]


def test_broker_debug_telemetry_snapshot_and_report() -> None:
    from app.effect_broker import (
        format_broker_debug_report,
        get_broker_debug_snapshot,
        reset_broker_debug_stats,
    )

    reset_broker_debug_stats()
    authorize_effect(tool_name="list_windows", args={}, safety_mode="tiered")
    authorize_effect(tool_name="run_command", args={"command": "format C:"}, safety_mode="auto")
    authorize_effect(
        tool_name="run_command",
        args={"command": "Get-Process"},
        safety_mode="tiered",
        on_confirm=lambda *_: True,
    )
    reduce_direct_tool_result("run_command", {"returncode": 1})

    snap = get_broker_debug_snapshot()
    report = format_broker_debug_report()
    assert snap["counts"]["authorizations"] == 3
    assert snap["counts"]["allowed"] == 2
    assert snap["counts"]["confirmed"] == 1
    assert snap["counts"]["blocked"] == 1
    assert snap["counts"]["reductions"] == 1
    assert snap["counts"]["reduction_failures"] == 1
    assert "[EffectBroker]" in report
