"""Tests for Teach-by-Demonstration DemoRecorder, Privacy Redaction, Parameterization & Self-Healing Replay."""

from __future__ import annotations

from pathlib import Path
import time
from unittest.mock import MagicMock

from app.demo_recorder import DemoRecorder, RecordedDemoEvent, compile_events_deterministically
from app.goal_verifier import VisualGoalJudgment
from app.input_arbiter import InputArbiter, WM_KEYDOWN, WM_KEYUP, WM_LBUTTONDOWN
from app.memory_store import MemoryStore, RoutineParameter, RoutineStep, RoutineUpsertRequest
from app.outcomes import ActionRecord, ComputerUseOutcome
from app.routine_runner import RoutineRunner


def test_deterministic_demo_compiler_auto_parameterizes_and_drops_raw_text() -> None:
    events = [
        RecordedDemoEvent(
            kind="click",
            timestamp_s=0.1,
            process_name="Spotify.exe",
            window_title="Spotify",
            exe_path=r"C:\Apps\Spotify\Spotify.exe",
            target_name="Search",
            control_type="input",
        ),
        RecordedDemoEvent(
            kind="type_text",
            timestamp_s=0.5,
            process_name="Spotify.exe",
            window_title="Spotify",
            exe_path=r"C:\Apps\Spotify\Spotify.exe",
            target_name="Search",
            control_type="input",
            text="Lo-fi Chill Beats",
            press_enter=True,
        ),
        RecordedDemoEvent(
            kind="click",
            timestamp_s=1.2,
            process_name="Spotify.exe",
            window_title="Spotify",
            exe_path=r"C:\Apps\Spotify\Spotify.exe",
            target_name="Play Top Result",
            control_type="button",
        ),
    ]

    req = compile_events_deterministically(task_name="Play Song on Spotify", events=events, auto_parameterize=True)
    assert req.source == "user_demo"
    assert len(req.parameters) == 1
    assert req.parameters[0].name == "search_query"
    # Raw typed text MUST be replaced with {{search_query}} placeholder and dropped!
    dumped = str([s.model_dump() for s in req.steps])
    assert "{{search_query}}" in dumped
    assert "Lo-fi Chill Beats" not in dumped


def test_demo_recorder_privacy_redacts_password_fields_and_secrets(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    arbiter = InputArbiter()
    ctrl = MagicMock()
    ctrl._get_active_hwnd.return_value = 10
    ctrl._get_window_title.return_value = "Sign in - Example"
    ctrl._get_window_pid.return_value = 0
    ctrl.get_cursor_info.return_value = {
        "hovered_element": {"name": "Password", "type": "input", "is_password": True}
    }

    recorder = DemoRecorder(controller=ctrl, memory=store, arbiter=arbiter)
    start_res = recorder.start("Login Task")
    assert start_res["ok"] is True
    assert recorder.is_recording is True

    # Simulate physical user typing in a password field via InputArbiter observer
    for vk in (0x53, 0x45, 0x43, 0x0D):  # S, E, C, Enter
        arbiter.evaluate_key_event(msg=WM_KEYDOWN, vk_code=vk, flags=0)
        arbiter.evaluate_key_event(msg=WM_KEYUP, vk_code=vk, flags=0)

    # Also simulate clicking a safe button in Notepad
    ctrl.get_cursor_info.return_value = {
        "hovered_element": {"name": "Save", "type": "button", "automation_id": "btnSave"}
    }
    ctrl._get_window_title.return_value = "Untitled - Notepad"
    arbiter.process_mouse_event(msg=WM_LBUTTONDOWN, x=200, y=300, flags=0)

    time.sleep(0.15)
    stop_res = recorder.stop(save=True)
    assert stop_res["ok"] is True
    assert recorder.is_recording is False
    # Password characters must NEVER appear in compiled routine!
    assert "sec" not in str(stop_res["routine"]).lower()
    assert any("Save" in s["label"] for s in stop_res["routine"]["steps"])


def test_parameterized_routine_replay_missing_params_and_self_healing(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    saved, err = store.upsert_routine(
        RoutineUpsertRequest(
            name="Search Notes",
            steps=[
                RoutineStep(
                    kind="click_ui_element",
                    args={"name": "Old Search Button", "scope": "active_window"},
                    label="Click 'Old Search Button'",
                    fallback_goal="Click the Search button in Notes",
                ),
                RoutineStep(
                    kind="keyboard_type",
                    args={"text": "{{query}}", "press_enter": True},
                    label="Type {{query}}",
                ),
            ],
            parameters=[RoutineParameter(name="query", description="Search query", required=True)],
            source="user_demo",
        )
    )
    assert err is None and saved is not None

    ctrl = MagicMock()
    ctrl._abort_event.is_set.return_value = False
    ctrl.click_ui_element.side_effect = RuntimeError("Element 'Old Search Button' not found")
    ctrl.keyboard_type.return_value = {"typed": True}

    cu_mock = MagicMock()
    cu_mock.run.return_value = ComputerUseOutcome(
        run_id="r_heal",
        state="succeeded",
        summary="Clicked Search Icon",
        model="gemini-3.5-flash-lite",
        mode="generate_cu",
        turns=1,
        proposed_calls=1,
        issued_mutations=1,
        verified_actions=1,
        model_attempts=1,
        actions=[
            ActionRecord(
                turn=1,
                call_index=0,
                action_id="a1",
                action="click_at",
                intent="Click Search Icon",
                status="verified",
                effect="verified",
                target_name="Search Icon",
            )
        ],
    )

    runner = RoutineRunner(controller=ctrl, memory=store, computer_use=cu_mock)

    # 1. Missing required parameter -> returns needs_user cleanly
    miss_res = runner.run(saved, params={}, verify_goal=False)
    assert miss_res["ok"] is False
    assert miss_res["state"] == "needs_user"
    assert miss_res["missing_parameters"] == ["query"]
    assert miss_res["claim_done_allowed"] is False

    # 2. Providing parameter -> triggers CU fallback, self-heals step 1, substitutes {{query}}, and verifies!
    ok_res = runner.run(
        saved,
        params={"query": "quarterly budget"},
        api_key="test-fake-key-12345678",
        verify_goal=True,
        visual_judge_fn=lambda **_kw: VisualGoalJudgment(
            satisfied=True, confidence=0.94, observed_evidence="Search results for quarterly budget are visible."
        ),
    )
    assert ok_res["ok"] is True
    assert ok_res["healed_steps"] == 1
    assert ok_res["truth_gate"]["claim_done_allowed"] is True
    # Confirm keyboard_type received substituted text
    typed_args = ctrl.keyboard_type.call_args[0][0]
    assert typed_args.text == "quarterly budget"
    # Confirm SQLite routine was self-healed to the new button name!
    reloaded = store.get_routine(saved.id)
    assert reloaded is not None
    assert reloaded.steps[0].args["name"] == "Search Icon"


def test_demo_recorder_snapshot_unpacks_privacy_tuples_and_allows_normal_urls(tmp_path: Path) -> None:
    from unittest.mock import patch
    from app.app_catalog import WindowIdentity
    from app.privacy_shield import PrivacyShield, PrivacyShieldConfig

    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    arbiter = InputArbiter()
    shield = PrivacyShield(config=PrivacyShieldConfig(enabled=True))

    ctrl = MagicMock()
    ctrl._get_active_hwnd.return_value = 42
    ctrl._get_window_title.return_value = "YouTube Music - Google Chrome"
    ctrl._get_window_pid.return_value = 4242
    ctrl.get_cursor_info.return_value = {"hovered_element": {"name": "Search", "type": "input"}}

    ext = MagicMock()
    ext.is_connected = True
    ext.list_tabs_sync.return_value = {
        "tabs": [{"id": 1, "active": True, "url": "https://music.youtube.com/"}]
    }

    recorder = DemoRecorder(controller=ctrl, memory=store, arbiter=arbiter, privacy_shield=shield, browser_ext=ext)

    with patch(
        "app.demo_recorder.introspect_window_identity",
        return_value=WindowIdentity(
            hwnd=42,
            pid=4242,
            effective_pid=4242,
            title="YouTube Music - Google Chrome",
            process_name="chrome.exe",
            exe_path=r"C:\Chrome\chrome.exe",
            aumid="",
        ),
    ):
        ctx_ok = recorder._snapshot_window_context()
        assert ctx_ok["blocked"] == ""
        assert ctx_ok["url"] == "https://music.youtube.com/"

        ext.list_tabs_sync.return_value = {
            "tabs": [{"id": 2, "active": True, "url": "https://vault.bitwarden.com/#/vault"}]
        }
        ctx_blocked_url = recorder._snapshot_window_context()
        assert ctx_blocked_url["blocked"] == "privacy_url"

    with patch(
        "app.demo_recorder.introspect_window_identity",
        return_value=WindowIdentity(
            hwnd=42,
            pid=4242,
            effective_pid=4242,
            title="Bitwarden Vault",
            process_name="bitwarden.exe",
            exe_path=r"C:\BW\bitwarden.exe",
            aumid="",
        ),
    ):
        ctrl._get_window_title.return_value = "Bitwarden Vault"
        ctx_blocked_win = recorder._snapshot_window_context()
        assert ctx_blocked_win["blocked"] == "privacy_window"
