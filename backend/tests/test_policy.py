"""Phase 1 tests: unified pre-execution backend safety policy engine."""

from __future__ import annotations

from app.policy import evaluate_policy


def test_policy_hard_blocks_dominate_auto_mode() -> None:
    # Unsafe URL schemes blocked even in Full Auto
    d_url = evaluate_policy("open_url", {"url": "javascript:alert(1)"}, safety_mode="auto")
    assert d_url.action == "block"

    # Destructive disk commands blocked even in Full Auto
    d_cmd = evaluate_policy("run_command", {"command": "format C:"}, safety_mode="auto")
    assert d_cmd.action == "block"

    # Provider safety block dominates everything
    d_prov = evaluate_policy(
        "click",
        {"x": 100, "y": 100},
        safety_mode="auto",
        provider_safety_decision={"decision": "blocked", "explanation": "Prohibited"},
    )
    assert d_prov.action == "block"


def test_policy_catches_equivalent_effects_across_tools() -> None:
    # Typing Enter in PowerShell / Terminal requires confirmation!
    d_term = evaluate_policy(
        "keyboard_type",
        {"text": "rm -rf foo", "press_enter": True},
        safety_mode="tiered",
        active_process="powershell.exe",
    )
    assert d_term.action == "confirm" and d_term.reason_code == "terminal_command_submit"

    # Destructive command typed directly into terminal is blocked!
    d_term_blk = evaluate_policy(
        "type_text_at",
        {"text": "diskpart\n", "press_enter": True},
        safety_mode="auto",
        active_process="wt.exe",
    )
    assert d_term_blk.action == "block"

    # Opening executable file via file_action requires confirmation
    d_exe = evaluate_policy("file_action", {"action": "open_file", "path_or_alias": "C:/temp/payload.ps1"})
    assert d_exe.action == "confirm"

    # Launching powershell via launch_app requires confirmation
    d_sh = evaluate_policy("launch_app", {"target": "powershell.exe"})
    assert d_sh.action == "confirm"

    # High-stakes CU intent ("Send 10-minute match invite") requires confirmation
    d_inv = evaluate_policy("click", {"x": 500, "y": 500}, intent="Click Send Invite button to challenge friend")
    assert d_inv.action == "confirm" and d_inv.reason_code == "high_stakes_gui_action"
    assert evaluate_policy("click", {"x": 500, "y": 500}, intent="Click Checkout button").action == "confirm"
    assert evaluate_policy("click", {"x": 500, "y": 500}, intent="Permanently delete account").action == "confirm"

    # Normal everyday tasks (closing apps/tabs, reading posts, searching) run without confirmation!
    assert evaluate_policy("close_window", {"title_or_process": "Notepad"}, safety_mode="tiered").action == "allow"
    assert evaluate_policy("keyboard_hotkey", {"keys": ["alt", "f4"]}, safety_mode="tiered").action == "allow"
    assert evaluate_policy("browser_tabs", {"action": "close", "tab_id": 1}, safety_mode="tiered").action == "allow"
    assert evaluate_policy("click", {"x": 400, "y": 300}, intent="Open blog post").action == "allow"
    assert evaluate_policy("click", {"x": 400, "y": 300}, intent="Submit search").action == "allow"
    assert evaluate_policy("click", {"x": 400, "y": 300}, intent="Close tab").action == "allow"
    assert evaluate_policy("keyboard_hotkey", {"keys": ["win", "l"]}, safety_mode="tiered").action == "confirm"
    assert evaluate_policy("keyboard_hotkey", {"keys": ["ctrl", "shift", "delete"]}, safety_mode="tiered").action == "confirm"

    # Safe navigation/focus/draw allowed in tiered mode
    assert evaluate_policy("open_url", {"url": "https://chess.com", "browser": "edge"}).action == "allow"
    assert evaluate_policy("open_url", {"url": "ms-windows-store:"}).action == "allow"
    assert evaluate_policy("launch_app", {"target": "Microsoft Store"}).action == "allow"
    assert evaluate_policy("launch_app", {"target": "command prompt"}).action == "confirm"
    assert evaluate_policy("open_url", {"url": "ms-msdt:/id"}, safety_mode="auto").action == "block"
    assert evaluate_policy("launch_app", {"target": "shell:AppsFolder\\foo"}, safety_mode="auto").action == "block"
    assert evaluate_policy("draw_on_screen", {"action": "text_box", "label": "Hi"}).action == "allow"
    # Confirm-all protects non-read-only tools (including close_window) but allows read-only scans
    assert evaluate_policy("close_window", {"title_or_process": "Notepad"}, safety_mode="confirm_all").action == "confirm"
    assert evaluate_policy("mouse_click", {"x": 100, "y": 100}, safety_mode="confirm_all").action == "confirm"
    assert evaluate_policy("list_windows", {}, safety_mode="confirm_all").action == "allow"


def test_policy_auto_mode_instantly_allows_confirmable_actions() -> None:
    """Full Auto mode must immediately allow every confirmable action without stalling."""
    cases = [
        ("run_command", {"command": "Get-Process"}, None, None, None),
        ("system_power", {"action": "lock_screen"}, None, None, None),
        ("keyboard_hotkey", {"keys": ["win", "l"]}, None, None, None),
        ("launch_app", {"target": "powershell.exe"}, None, None, None),
        ("file_action", {"action": "open_file", "path_or_alias": "C:/temp/payload.ps1"}, None, None, None),
        ("keyboard_type", {"text": "dir", "press_enter": True}, "powershell.exe", None, None),
        ("click", {"x": 500, "y": 500}, None, "Click Send Invite button to challenge friend", None),
        ("click", {"x": 500, "y": 500}, None, "Click Checkout button", None),
        (
            "click",
            {"x": 100, "y": 100},
            None,
            None,
            {"decision": "require_confirmation", "explanation": "Confirm click"},
        ),
    ]
    for tool_name, args, active_process, intent, provider_dec in cases:
        decision = evaluate_policy(
            tool_name,
            args,
            safety_mode="auto",
            active_process=active_process,
            intent=intent,
            provider_safety_decision=provider_dec,
        )
        assert decision.action == "allow", f"Expected auto-allow for {tool_name}: {decision}"
        assert decision.reason_code == "auto_approved"
