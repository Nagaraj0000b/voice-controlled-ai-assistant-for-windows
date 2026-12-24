"""Tests for v1.2.0 Deterministic One-Voice Routines (SQLite CRUD, Zero-Secret Gate, Runner & CU Fallback)."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.main import app, runtime
from app.memory_store import MemoryStore, RoutineStep, RoutineUpsertRequest
from app.outcomes import ComputerUseOutcome
from app.routine_runner import RoutineRunner


def test_routine_crud_trigger_search_and_zero_secret_gate(tmp_path) -> None:
    """Routines persist in SQLite WAL+FTS5, resolve fuzzy voice triggers, and reject secrets."""
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")

    # Zero-Secret Gate must reject API keys or passwords inside routine steps
    bad, err = store.upsert_routine(
        RoutineUpsertRequest(
            name="Bad Routine",
            steps=[RoutineStep(kind="keyboard_type", args={"text": "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz12345"})],
        )
    )
    assert bad is None and err is not None and "secret" in err.lower()

    # Save valid routine
    saved, err2 = store.upsert_routine(
        RoutineUpsertRequest(
            name="Morning Setup",
            trigger_phrases=["start my day", "morning workflow"],
            steps=[
                RoutineStep(kind="open_url", args={"url": "https://github.com", "same_tab": False}, label="Open GitHub"),
                RoutineStep(kind="launch_app", args={"target": "notepad"}, label="Open Notepad"),
            ],
        )
    )
    assert err2 is None and saved is not None
    assert len(saved.steps) == 2

    # Fuzzy trigger lookup matches both name and spoken trigger phrase
    found1 = store.find_routine_by_trigger("morning workflow")
    assert found1 is not None and found1.id == saved.id
    found2 = store.find_routine_by_trigger("Morning Setup")
    assert found2 is not None and found2.id == saved.id

    store.record_routine_run(saved.id)
    reloaded = store.get_routine(saved.id)
    assert reloaded is not None and reloaded.run_count == 1

    assert store.delete_routine(saved.id) is True
    assert store.get_routine(saved.id) is None


def test_routine_runner_executes_deterministically_and_falls_back_to_cu(tmp_path) -> None:
    """RoutineRunner runs Win32 steps in <1s and triggers gemini-3.5-flash-lite CU only on step miss."""
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    routine, _ = store.upsert_routine(
        RoutineUpsertRequest(
            name="Quick Dev",
            steps=[
                RoutineStep(kind="open_url", args={"url": "https://youtube.com", "same_tab": True}, delay_ms=0, label="Open YT"),
                RoutineStep(
                    kind="click_ui_element",
                    args={"name": "Missing Button", "scope": "active_window"},
                    delay_ms=0,
                    label="Click Button",
                    fallback_goal="Click the Subscribe button",
                ),
            ],
        )
    )
    assert routine is not None

    ctrl = MagicMock()
    ctrl._abort_event = threading.Event()
    ctrl.open_url.return_value = {"opened": True, "url": "https://youtube.com"}
    ctrl.click_ui_element.side_effect = ValueError("UIA element not found")

    cu = MagicMock()
    cu.run.return_value = ComputerUseOutcome(
        run_id="r_fb_1",
        state="succeeded",
        summary="Clicked Subscribe via CU fallback.",
        model="gemini-3.5-flash-lite",
        mode="generate_cu",
        turns=1,
        proposed_calls=1,
        issued_mutations=1,
        verified_actions=1,
        model_attempts=1,
    )

    runner = RoutineRunner(controller=ctrl, memory=store, computer_use=cu)
    res = runner.run(routine, api_key="AIzaSyTestKey1234567890")
    assert res["ok"] is True
    assert res["state"] == "succeeded"
    assert res["completed_steps"] == 2
    assert res["fallback_used"] == 1
    ctrl.open_url.assert_called_once()
    cu.run.assert_called_once()


def test_routines_rest_api_round_trip() -> None:
    """Verify GET/POST/DELETE `/api/routines` endpoints validate and persist cleanly."""
    import os
    auth_headers = {"X-Pill-Capability": os.environ["PILL_BRIDGE_CAPABILITY"]}
    with TestClient(app, headers=auth_headers) as client:
        r_post = client.post(
            "/api/routines",
            json={
                "name": "UnitTest Routine",
                "trigger_phrases": ["unit test routine"],
                "steps": [{"kind": "wait", "args": {"ms": 10}, "delay_ms": 0, "label": "Tiny wait"}],
            },
        )
        assert r_post.status_code == 200
        rid = r_post.json()["routine"]["id"]

        try:
            r_list = client.get("/api/routines")
            assert r_list.status_code == 200
            assert any(r["id"] == rid for r in r_list.json()["routines"])

            r_run = client.post(f"/api/routines/{rid}/run")
            assert r_run.status_code == 200
            assert r_run.json()["ok"] is True
        finally:
            r_del = client.delete(f"/api/routines/{rid}")
            assert r_del.status_code == 200 and r_del.json()["deleted"] is True
            _ = runtime


def test_routine_step_normalizes_flat_args_media_control_and_rejects_empty() -> None:
    """RoutineStep folds flat args, normalizes media_control aliases, strips ephemeral refs, and rejects empty steps."""
    import pytest

    s1 = RoutineStep.model_validate({"kind": "open_url", "url": "https://music.youtube.com", "same_tab": True})
    assert s1.args["url"] == "https://music.youtube.com"
    assert s1.args["same_tab"] is True

    s2 = RoutineStep.model_validate({"kind": "media_control", "action": "play"})
    assert s2.args["action"] == "play_pause"

    s3 = RoutineStep.model_validate({"kind": "browser_act", "args": {"action": "click", "target": "Replay Mix", "tab_id": 12345, "ref": "e22"}})
    assert s3.args["target"] == "Replay Mix"
    assert "tab_id" not in s3.args
    assert "ref" not in s3.args

    with pytest.raises(ValueError):
        RoutineStep.model_validate({"kind": "open_url", "args": {}})
    with pytest.raises(ValueError):
        RoutineStep.model_validate({"kind": "browser_act", "args": {}})


def test_routine_runner_threads_tab_id_retries_spa_hydration_and_uses_capture_png_bytes(tmp_path) -> None:
    """RoutineRunner threads tab_id from open_url to browser_act, retries SPA hydration, runs media_control, and calls capture_png_bytes."""
    from types import SimpleNamespace
    from app.goal_verifier import VisualGoalJudgment

    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    routine, err = store.upsert_routine(
        RoutineUpsertRequest(
            name="Play music",
            steps=[
                RoutineStep(kind="open_url", args={"url": "https://music.youtube.com", "same_tab": False}, delay_ms=0, label="Open YTM"),
                RoutineStep(kind="browser_act", args={"action": "click", "target": "Replay Mix"}, delay_ms=0, label="Click Replay Mix"),
                RoutineStep(kind="media_control", args={"action": "play_pause"}, delay_ms=0, label="Resume media"),
            ],
        )
    )
    assert err is None and routine is not None

    ctrl = MagicMock()
    ctrl._abort_event = threading.Event()
    ctrl._find_open_browser_window.return_value = SimpleNamespace(title="Active Tab - Google Chrome")
    ctrl._focus_open_browser.return_value = SimpleNamespace(title="YouTube Music - Google Chrome")
    ctrl._get_active_hwnd.return_value = 101
    ctrl._get_window_title.return_value = "YouTube Music - Google Chrome"
    ctrl.media_control.return_value = {"action": "play_pause", "sent": True}
    ctrl.screen = MagicMock()
    ctrl.screen.capture_png_bytes.return_value = (b"\x89PNG\r\n\x1a\nfake", None, 1280, 720, 12.0)

    ext = MagicMock()
    ext.is_connected = True
    ext.status.return_value = {"browser": "chrome"}
    ext.navigate_tab_sync.return_value = {"ok": True, "tab_id": 777, "window_id": 55, "title": "YouTube Music"}
    ext.dom_act_sync.side_effect = [
        {"ok": False, "error": "Element matching 'Replay Mix' not found on page."},
        {"ok": True, "tab_id": 777, "url": "https://music.youtube.com", "title": "YouTube Music"},
    ]

    captured_pngs: list[bytes] = []

    def _fake_judge(**kwargs) -> VisualGoalJudgment:
        captured_pngs.append(kwargs["screenshot_png"])
        return VisualGoalJudgment(satisfied=True, confidence=0.95, observed_evidence="YouTube Music playing Replay Mix.")

    runner = RoutineRunner(controller=ctrl, memory=store, browser_ext=ext)
    res = runner.run(routine, verify_goal=True, visual_judge_fn=_fake_judge)

    assert res["ok"] is True
    assert res["completed_steps"] == 3
    ext.navigate_tab_sync.assert_called_once_with(
        "https://music.youtube.com",
        same_tab=False,
        force_new_window=False,
        preferred_window_title="Active Tab - Google Chrome",
    )
    assert ext.dom_act_sync.call_count == 2
    assert ext.dom_act_sync.call_args_list[0].kwargs["tab_id"] == 777
    assert ext.dom_act_sync.call_args_list[1].kwargs["tab_id"] == 777
    ctrl.media_control.assert_called_once()
    ctrl.screen.capture_png_bytes.assert_called_once()
    assert captured_pngs == [b"\x89PNG\r\n\x1a\nfake"]


def test_truncated_chrome_title_matches_and_request_id_not_redacted_as_pan() -> None:
    """Truncated Chrome titles with '…' match their full tab hint; Luhn-valid request_ids are not redacted."""
    from app.memory_store import detect_secret_reason
    from app.session_logger import sanitize_debug_value

    assert runtime._window_matches_tab_hint(
        "NVIDIA/NOCA: Open-source agent for browser and terminal workflo… - Google Chrome",
        title_hint="NVIDIA/NOCA: Open-source agent for browser and terminal workflows",
    ) is True
    assert runtime._window_matches_tab_hint(
        "YouTube - Google Chrome",
        title_hint="YouTube Music",
    ) is False

    req_id = "t_1798107408815_upekg"
    assert detect_secret_reason(req_id) is None
    sanitized, _ = sanitize_debug_value({"request_id": req_id, "card": "4111 1111 1111 1111", "note": "paid 4111 1111 1111 1111"})
    assert sanitized["request_id"] == req_id
    assert sanitized["card"] == "[REDACTED]"
    assert sanitized["note"] == "paid [REDACTED_PAN]"


def test_routine_runner_synthesizes_cu_fallback_for_generic_browser_act_target(tmp_path) -> None:
    """Generic targets like 'First available item' fail fast (<=2 retries) and auto-fallback to CU even without fallback_goal."""
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    routine, err = store.upsert_routine(
        RoutineUpsertRequest(
            name="Play music",
            steps=[
                RoutineStep(kind="browser_act", args={"action": "click", "target": "First available item"}, delay_ms=0, label="Click first item"),
            ],
        )
    )
    assert err is None and routine is not None

    ctrl = MagicMock()
    ctrl._abort_event = threading.Event()
    ext = MagicMock()
    ext.is_connected = True
    ext.dom_act_sync.return_value = {"ok": False, "error": "Element matching 'First available item' not found on page."}

    cu = MagicMock()
    cu.run.return_value = ComputerUseOutcome(
        run_id="r_fb_generic",
        state="succeeded",
        summary="Clicked the first song in YouTube Music.",
        model="gemini-3.5-flash-lite",
        mode="generate_cu",
        turns=1,
        proposed_calls=1,
        issued_mutations=1,
        verified_actions=1,
        model_attempts=1,
    )

    runner = RoutineRunner(controller=ctrl, memory=store, browser_ext=ext, computer_use=cu)
    res = runner.run(routine, api_key="AIzaSyTestKey1234567890", verify_goal=False)
    assert res["ok"] is True
    assert res["fallback_used"] == 1
    assert ext.dom_act_sync.call_count == 2
    cu.run.assert_called_once()
    assert "First available item" in cu.run.call_args.kwargs["goal"]


def test_file_action_resolves_query_path_and_falls_back_to_notepad_and_run_command_detaches_gui(tmp_path) -> None:
    """file_action resolves file path passed via query and falls back to Notepad; run_command detaches GUI apps."""
    from unittest.mock import patch
    from app.schemas import FileActionArgs, RunCommandArgs
    from app.win32_controller import Win32Controller

    env_file = tmp_path / "nvidia.env"
    env_file.write_text("NVIDIA_API_KEY=\n", encoding="utf-8")

    ctrl = Win32Controller()
    ctrl.list_windows = MagicMock(return_value=[])  # type: ignore[method-assign]
    ctrl._wait_for_opened_file_window = MagicMock(return_value=None)  # type: ignore[method-assign]

    with patch("os.startfile", side_effect=OSError("No app associated")), patch("subprocess.Popen") as mock_popen:
        res = ctrl.file_action(FileActionArgs(action="open_file", query=str(env_file)))
        assert res["opened_file"] == str(env_file)
        assert res["opened_with"] == "notepad.exe"
        mock_popen.assert_called_once()
        assert mock_popen.call_args.args[0] == ["notepad.exe", str(env_file)]

    with patch("subprocess.Popen") as mock_popen2:
        rc_res = ctrl.run_command(RunCommandArgs(command=f'notepad.exe "{env_file}"'))
        assert rc_res["exit_code"] == 0
        assert rc_res["launched"] is True
        mock_popen2.assert_called_once()
        assert mock_popen2.call_args.args[0] == ["notepad.exe", str(env_file)]


def test_demo_recorder_fixed_routine_without_auto_parameterize() -> None:
    """When auto_parameterize=False (fixed routines like 'Play my liked music'), no required input_text slot is created."""
    from app.demo_recorder import RecordedDemoEvent, compile_events_deterministically

    req = compile_events_deterministically(
        task_name="Play my liked music",
        events=[
            RecordedDemoEvent(
                kind="type_text",
                timestamp_s=0.1,
                process_name="chrome.exe",
                window_title="Chrome",
                target_name="Search",
                text="YouTube Music",
                press_enter=True,
            ),
        ],
        auto_parameterize=False,
    )
    assert req.parameters == []
    assert any(s.kind == "browser_act" and s.args.get("text") == "YouTube Music" for s in req.steps)


def test_agent_guided_routine_recording_captures_all_steps_filters_noise_and_replays_exact_sequence(tmp_path: Path) -> None:
    """Agent-guided recording isolates steps from prior session history, filters read-only noise, enriches tab/ref steps, and replays verbatim."""
    from unittest.mock import MagicMock
    from app.experience_learner import SessionProcessRecorder, compile_recorded_steps_to_routine_steps
    from app.memory_store import MemoryStore, RoutineUpsertRequest
    from app.routine_runner import RoutineRunner

    rec = SessionProcessRecorder()
    # Unrelated earlier action BEFORE start_recording must NEVER leak into the recorded routine.
    rec.record(tool_name="open_url", args={"url": "https://unrelated.example.com"})

    st = rec.start_recording("Morning Coding Setup", trigger_phrases=["morning coding"])
    assert st["recording"] is True
    assert st["step_count"] == 0

    # Read-only sub-actions must be ignored.
    rec.record(tool_name="browser_tabs", args={"action": "list"})
    rec.record(tool_name="file_action", args={"action": "search_files", "query": "foo"})

    # Real steps performed by the agent in exact order:
    rec.record(
        tool_name="browser_tabs",
        args={"action": "switch", "tab_id": 12345},
        result_data={"ok": True, "tab_id": 12345, "title": "GitHub", "url": "https://github.com/"},
    )
    rec.record(
        tool_name="browser_act",
        args={"action": "click", "ref": "e9"},
        result_data={"ok": True, "target_name": "Pull requests"},
    )
    rec.record(tool_name="launch_app", args={"target": "notepad", "wait_for_window": True})
    rec.record(tool_name="keyboard_hotkey", args={"keys": ["ctrl", "n"]})
    rec.record(tool_name="keyboard_type", args={"text": "Daily standup notes"})
    rec.record(tool_name="manage_window", args={"action": "snap_right", "title_or_process": "notepad"})

    name, triggers, icon, raw_steps = rec.stop_recording()
    assert name == "Morning Coding Setup"
    assert triggers == ["morning coding"]
    assert rec.is_recording is False

    compiled = compile_recorded_steps_to_routine_steps(raw_steps)
    assert [s.kind for s in compiled] == [
        "browser_switch_tab",
        "browser_act",
        "launch_app",
        "keyboard_hotkey",
        "keyboard_type",
        "manage_window",
    ]
    assert compiled[0].args["query"] == "GitHub"
    assert compiled[1].args["target"] == "Pull requests"
    assert all("unrelated.example.com" not in str(s.args) for s in compiled)

    # Save and replay verbatim via RoutineRunner
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    saved, err = store.upsert_routine(
        RoutineUpsertRequest(name=name, trigger_phrases=triggers, steps=compiled, source="agent", icon=icon)  # type: ignore[arg-type]
    )
    assert err is None and saved is not None

    ctrl = MagicMock()
    ctrl._abort_event = MagicMock(is_set=lambda: False)
    ctrl.launch_app.return_value = {"launched": True}
    ctrl.keyboard_hotkey.return_value = {"ok": True}
    ctrl.keyboard_type.return_value = {"typed": True}
    ctrl.manage_window.return_value = {"action": "snap_right"}

    ext = MagicMock()
    ext.is_connected = True
    ext.status.return_value = {"browser": "chrome"}
    ext.switch_tab_sync.return_value = {"ok": True, "tab_id": 99, "title": "GitHub", "url": "https://github.com/"}
    ext.dom_act_sync.return_value = {"ok": True, "target_name": "Pull requests"}

    runner = RoutineRunner(controller=ctrl, memory=store, browser_ext=ext)
    res = runner.run(saved, verify_goal=False)
    assert res["ok"] is True
    assert res["completed_steps"] == 6
    assert res["total_steps"] == 6
    ctrl.manage_window.assert_called_once()
