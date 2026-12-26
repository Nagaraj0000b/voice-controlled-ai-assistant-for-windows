"""Hardening & regression tests for DemoRecorder (v1.17.33)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.app_catalog import WindowIdentity
from app.demo_recorder import (
    DEMO_COMPILER_MODEL,
    DemoRecorder,
    RecordedDemoEvent,
    compile_events_deterministically,
    refine_demo_with_gemini,
)
from app.memory_store import MemoryStore


def test_tab_and_hwnd_switch_flush_typing_and_enforce_privacy(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    ctrl = MagicMock()

    state = {"hwnd": 100, "title": "Sign In - App", "is_password": False, "field": "Username"}
    ctrl._get_active_hwnd.side_effect = lambda: state["hwnd"]
    ctrl._get_window_title.side_effect = lambda _h: state["title"]
    ctrl._get_window_pid.return_value = 0
    ctrl.get_cursor_info.side_effect = lambda: {
        "hovered_element": {
            "name": state["field"],
            "type": "input",
            "is_password": state["is_password"],
        }
    }

    shield = MagicMock()
    shield.is_window_blocked.side_effect = lambda proc, title: (
        ("bitwarden" in title.lower(), "blocked_app")
    )

    recorder = DemoRecorder(controller=ctrl, memory=store, privacy_shield=shield)
    assert recorder.start("Login Flow")["ok"] is True

    # 1. Type "al" into Username, press Tab -> focus moves to Password field -> type "pw"
    for vk in (0x41, 0x4C):
        recorder._handle_raw_event({"kind": "key", "vk_code": vk, "is_down": True})
    recorder._handle_raw_event({"kind": "key", "vk_code": 0x09, "is_down": True})

    state["field"] = "Password"
    state["is_password"] = True
    for vk in (0x50, 0x57):
        recorder._handle_raw_event({"kind": "key", "vk_code": vk, "is_down": True})

    # 2. Type "hi" in Notepad (hwnd=101), then focus switches to Bitwarden (hwnd=202) -> type "secret"
    state.update({"hwnd": 101, "title": "Notes - Notepad", "field": "Editor", "is_password": False})
    for vk in (0x48, 0x49):
        recorder._handle_raw_event({"kind": "key", "vk_code": vk, "is_down": True})

    state.update({"hwnd": 202, "title": "Bitwarden Vault", "field": "Master", "is_password": False})
    for vk in (0x53, 0x45, 0x43):
        recorder._handle_raw_event({"kind": "key", "vk_code": vk, "is_down": True})

    res = recorder.stop(save=True, auto_parameterize=False)
    assert res["ok"] is True
    dumped = str(res["routine"]).lower()
    assert "al" in dumped
    assert "hi" in dumped
    assert "pw" not in dumped
    assert "sec" not in dumped

    snap = recorder.debug_snapshot()
    assert snap["tab_flushes"] >= 1
    assert snap["hwnd_switch_flushes"] >= 1
    assert snap["events_redacted"] >= 2
    report = recorder.format_debug_report()
    assert "DemoRecorder[" in report
    assert "pw" not in report.lower()
    assert "sec" not in report.lower()


def test_privacy_shield_exception_fails_closed(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    ctrl = MagicMock()
    ctrl._get_active_hwnd.return_value = 55
    ctrl._get_window_title.return_value = "Bank Portal"
    ctrl._get_window_pid.return_value = 1234

    broken_shield = MagicMock()
    broken_shield.is_window_blocked.side_effect = RuntimeError("shield crashed")

    recorder = DemoRecorder(controller=ctrl, memory=store, privacy_shield=broken_shield)
    with patch(
        "app.demo_recorder.introspect_window_identity",
        return_value=WindowIdentity(
            hwnd=55, pid=1234, effective_pid=1234, title="Bank Portal", process_name="chrome.exe"
        ),
    ):
        ctx = recorder._snapshot_window_context()
    assert ctx["blocked"] == "privacy_check_error"


def test_deterministic_compiler_sanitizes_urls_and_hotkey_plus() -> None:
    events = [
        RecordedDemoEvent(
            kind="browser_url",
            timestamp_s=0.1,
            process_name="chrome.exe",
            url="https://user:pass@example.com/private",
        ),
        RecordedDemoEvent(
            kind="browser_url",
            timestamp_s=0.2,
            process_name="chrome.exe",
            url="https://example.com/docs\x00",
        ),
        RecordedDemoEvent(
            kind="hotkey",
            timestamp_s=0.3,
            process_name="chrome.exe",
            keys=["Ctrl", "+"],
        ),
    ]
    req = compile_events_deterministically(task_name="Zoom Docs", events=events)
    url_steps = [s for s in req.steps if s.kind == "open_url"]
    assert len(url_steps) == 1
    assert url_steps[0].args["url"] == "https://example.com/docs"
    hk_steps = [s for s in req.steps if s.kind == "keyboard_hotkey"]
    assert hk_steps[0].args["keys"] == ["ctrl", "plus"]


def test_refine_demo_with_gemini_fenced_json_filters_unsafe_steps_and_closes_client() -> None:
    events = [
        RecordedDemoEvent(
            kind="click",
            timestamp_s=0.1,
            process_name="notepad.exe",
            window_title="Untitled - Notepad",
            target_name="Save",
        )
    ]
    base = compile_events_deterministically(task_name="Save Note", events=events)

    fenced_payload = """```json
    {
      "name": "Save Document",
      "trigger_phrases": ["save doc"],
      "icon": "zap",
      "parameters": [{"name": "File Name", "description": "Output name", "required": true}],
      "steps": [
        {"kind": "open_url", "label": "Unsafe", "args_json": "{\\"url\\": \\"file:///C:/Windows/win.ini\\"}", "fallback_goal": "nope", "delay_ms": 100, "optional": false},
        {"kind": "keyboard_type", "label": "Leaked", "args_json": "{\\"text\\": \\"AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ1234567\\"}", "fallback_goal": "nope", "delay_ms": 100, "optional": false},
        {"kind": "keyboard_hotkey", "label": "Zoom In", "args_json": "{\\"keys\\": [\\"Ctrl\\", \\"+\\"]}", "fallback_goal": "Zoom in", "delay_ms": 150, "optional": false}
      ]
    }
    ```"""

    fake_client = MagicMock()
    fake_client.models.generate_content.return_value = SimpleNamespace(text=fenced_payload)

    with patch("app.demo_recorder.genai.Client", return_value=fake_client) as client_ctor:
        refined = refine_demo_with_gemini(
            base_request=base,
            events=events,
            narration="Zoom in on document",
            api_key="test-fake-key-12345678",
        )

    assert client_ctor.called
    assert fake_client.models.generate_content.call_args.kwargs["model"] == DEMO_COMPILER_MODEL
    assert fake_client.close.called
    assert refined.name == "Save Document"
    assert [p.name for p in refined.parameters] == ["file_name"]
    # Unsafe file:// URL and leaked AIzaSy key step MUST be filtered out
    assert len(refined.steps) == 1
    assert refined.steps[0].kind == "keyboard_hotkey"
    assert refined.steps[0].args["keys"] == ["ctrl", "plus"]


def test_cancel_drains_full_queue_and_tracks_drops(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    ctrl = MagicMock()
    recorder = DemoRecorder(controller=ctrl, memory=store)
    recorder.start("Overflow Test")
    # Pause worker implicitly by stuffing >512 events rapidly
    for i in range(600):
        recorder.on_raw_input({"kind": "noop", "i": i})
    cancel_res = recorder.cancel()
    assert cancel_res["ok"] is True
    assert cancel_res["cancelled"] is True
    assert recorder.is_recording is False
    snap = recorder.debug_snapshot()
    assert snap["sessions_cancelled"] == 1
