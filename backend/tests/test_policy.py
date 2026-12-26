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


def test_provider_require_confirmation_cannot_bypass_hard_blocks_in_auto_mode() -> None:
    """Hard blocks MUST still block in Full Auto even if provider sets require_confirmation."""
    hint = {"decision": "require_confirmation", "explanation": "Are you sure?"}
    for tool_name, args, proc in (
        ("run_command", {"command": "format C:"}, None),
        ("open_url", {"url": "javascript:alert(1)"}, None),
        ("type_text_at", {"text": "diskpart\r"}, "wt.exe"),
    ):
        dec = evaluate_policy(
            tool_name,
            args,
            safety_mode="auto",
            active_process=proc,
            provider_safety_decision=hint,
        )
        assert dec.action == "block", f"Hard block bypassed for {tool_name}: {dec}"


def test_uri_scheme_smuggling_and_nested_view_source_blocked() -> None:
    smuggled = (
        "java\tscript:alert(1)",
        "java\nscript:alert(1)",
        "j\ravascript:alert(1)",
        "\x00javascript:alert(1)",
        "\ufefffile:///C:/Windows/win.ini",
        "view-source:javascript:alert(1)",
        "view-source:file:///C:/Windows/win.ini",
        "view-source:view-source:data:text/html,<h1>x</h1>",
    )
    for bad_uri in smuggled:
        assert evaluate_policy("open_url", {"url": bad_uri}, safety_mode="auto").action == "block", bad_uri
        assert evaluate_policy("navigate", {"url": bad_uri}, safety_mode="auto").action == "block", bad_uri
        assert evaluate_policy("launch_app", {"target": bad_uri}, safety_mode="auto").action == "block", bad_uri
        assert evaluate_policy("app_manage", {"action": "bind", "launch_target": bad_uri}, safety_mode="auto").action == "block", bad_uri

    # Benign URLs and view-source of HTTPS remain allowed
    assert evaluate_policy("open_url", {"url": "https://example.com"}).action == "allow"
    assert evaluate_policy("open_url", {"url": "ms-windows-store:"}).action == "allow"
    assert evaluate_policy("open_url", {"url": "view-source:https://example.com"}).action == "allow"


def test_hard_blocked_command_variants_and_flag_reordering() -> None:
    catastrophic = (
        "Remove-Item C:\\Windows -Force -Recurse",
        "rm -rf C:\\Users\\",
        "rd /s /q C:\\Windows",
        "rmdir /s /q C:\\Users",
        "shutdown -s -t 0",
        "shutdown.exe -r",
        "Restart-Computer -Force",
        "Format-Volume -DriveLetter C",
        "format.com D:",
        "reg.exe delete HKEY_LOCAL_MACHINE\\SOFTWARE\\Test",
        "cipher /w:C:",
    )
    for cmd in catastrophic:
        dec = evaluate_policy("run_command", {"command": cmd}, safety_mode="auto")
        assert dec.action == "block", f"Expected hard block for: {cmd}"

    # Full-path terminal process + carriage-return submit triggers hard block
    dec_cr = evaluate_policy(
        "keyboard_type",
        {"text": "bcdedit /deletevalue safeboot\r"},
        safety_mode="auto",
        active_process=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    )
    assert dec_cr.action == "block" and dec_cr.reason_code == "terminal_destructive_command"

    # Benign subdir cleanup under a specific user folder is confirmable (NOT hard-blocked)
    benign = evaluate_policy("run_command", {"command": r"Remove-Item C:\Users\alice\temp\cache -Recurse -Force"}, safety_mode="tiered")
    assert benign.action == "confirm"


def test_hotkey_aliases_tuples_and_executable_path_normalization() -> None:
    for keys in (
        ["control", "alt", "del"],
        ("lwin", "l"),
        "Control + Shift + Del",
        ("rwin", "L"),
    ):
        dec = evaluate_policy("keyboard_hotkey", {"keys": keys}, safety_mode="tiered")
        assert dec.action == "confirm" and dec.reason_code == "destructive_hotkey", keys

    # Trailing dots/spaces & uppercase action in file_action
    dec_exe = evaluate_policy(
        "file_action",
        {"action": " OPEN_FILE ", "path_or_alias": r"C:\Users\alice\Downloads\dropper.exe . "},
        safety_mode="tiered",
    )
    assert dec_exe.action == "confirm" and dec_exe.reason_code == "executable_file_open"

    # Full Windows path in launch_app
    dec_sh = evaluate_policy("launch_app", {"target": r"C:\Windows\System32\cmd.exe"}, safety_mode="tiered")
    assert dec_sh.action == "confirm" and dec_sh.reason_code == "shell_app_launch"


def test_policy_fail_closed_on_malformed_inputs_and_redacted_telemetry() -> None:
    from app.policy import format_policy_debug_report, get_policy_debug_snapshot, reset_policy_debug_stats

    reset_policy_debug_stats()

    assert evaluate_policy("", {}).action == "block"
    assert evaluate_policy("mouse_click", "not-a-dict").action == "block"  # type: ignore[arg-type]
    assert evaluate_policy("mouse_click", {}, safety_mode="full_auto").action == "block"  # type: ignore[arg-type]

    secret_token = "SUPER_SECRET_PASSWORD_999"
    evaluate_policy(
        "keyboard_type",
        {"text": f"echo {secret_token}\n", "press_enter": True},
        safety_mode="tiered",
        active_process="powershell.exe",
    )
    snap = get_policy_debug_snapshot()
    report = format_policy_debug_report()
    assert snap["counts"]["evaluations"] == 4
    assert snap["counts"]["block"] == 3
    assert snap["counts"]["confirm"] == 1
    assert "[Policy]" in report
    # Privacy invariant: raw typed text / secrets must NEVER appear in telemetry
    assert secret_token not in str(snap)
    assert secret_token not in report
