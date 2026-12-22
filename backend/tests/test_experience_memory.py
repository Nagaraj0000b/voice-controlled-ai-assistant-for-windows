"""Offline tests for v1.3.0 Experiential Error Lessons, Verified Playbooks, and Session Process Recording."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from app.experience_learner import (
    SessionProcessRecorder,
    classify_tool_error_lesson,
    compile_cu_outcome_to_playbook,
    compile_session_trace_to_playbook,
    extract_midrun_recovery_lessons,
)
from app.memory_store import (
    ErrorLessonUpsertRequest,
    MemoryStore,
    PlaybookStep,
    PlaybookUpsertRequest,
    RoutineStep,
)
from app.outcomes import ActionRecord, ComputerUseOutcome


def test_error_lesson_dedup_escalation_secret_gate_and_resolution(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")

    # Secret must be rejected
    bad, err = store.record_error_lesson(
        ErrorLessonUpsertRequest(
            app_process="code.exe",
            tool_name="keyboard_type",
            error_pattern="Failed with key AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz12345",
            avoid_rule="Never store secrets",
        )
    )
    assert bad is None and err is not None and "rejected_secret" in err

    # Same signature deduplicates and escalates severity: 1->low, 2->medium, 3->high
    req = ErrorLessonUpsertRequest(
        signature="click_ui_element:chrome.exe:browser_dom_miss",
        app_process="chrome.exe",
        tool_name="click_ui_element",
        error_pattern="Element 'Search' not found in UIA tree",
        avoid_rule="Do not use click_ui_element on webpage DOM inside chrome.exe",
    )
    l1, _ = store.record_error_lesson(req)
    assert l1 is not None and l1.occurrence_count == 1 and l1.severity == "low" and l1.status == "active"

    l2, _ = store.record_error_lesson(req)
    assert l2 is not None and l2.id == l1.id and l2.occurrence_count == 2 and l2.severity == "medium"

    l3, _ = store.record_error_lesson(req)
    assert l3 is not None and l3.id == l1.id and l3.occurrence_count == 3 and l3.severity == "high"

    # Resolve attaches fix
    resolved_cnt = store.resolve_error_lesson(
        "click_ui_element:chrome.exe:browser_dom_miss",
        resolution="Use browser_act or computer_use instead.",
    )
    assert resolved_cnt == 1
    listed = store.list_error_lessons(app_process="chrome.exe")
    assert listed[0].status == "resolved"
    assert "browser_act" in listed[0].resolution


def test_transient_errors_do_not_pollute_error_lessons() -> None:
    for msg in [
        "Request was rate_limited (429)",
        "Quota exhausted on model",
        "Connection timed out after 10s",
        "Desktop lease rejected (busy).",
        "Cancelled by user",
        "Emergency stop is latched",
    ]:
        assert classify_tool_error_lesson("open_url", {"url": "https://example.com"}, msg) is None

    # Real operational mistake IS captured
    real = classify_tool_error_lesson(
        "click_ui_element",
        {"name": "Subscribe"},
        "Element 'Subscribe' not found.",
        app_process="chrome.exe",
    )
    assert real is not None
    assert "browser_act" in real.resolution


def test_playbook_verification_gate_graduation_demotion_and_promotion(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")

    # Store-time verification gate rejects partial/failed/0-verified outcomes
    failed_out = ComputerUseOutcome(
        run_id="r1",
        state="partial",
        summary="Incomplete",
        model="gemini-3.5-flash-lite",
        mode="generate_cu",
        turns=2,
        proposed_calls=2,
        issued_mutations=2,
        verified_actions=1,
        model_attempts=2,
        actions=[
            ActionRecord(1, 0, "a1", "click", "Click Save", "verified", "verified", target_name="Save", app_process="notepad.exe")
        ],
    )
    assert compile_cu_outcome_to_playbook("Save file", "notepad.exe", failed_out) is None

    # Verified succeeded outcome with UIA-anchored click compiles into deterministic Playbook
    ok_out = ComputerUseOutcome(
        run_id="r2",
        state="succeeded",
        summary="Saved cleanly",
        model="gemini-3.5-flash-lite",
        mode="generate_cu",
        turns=2,
        proposed_calls=2,
        issued_mutations=2,
        verified_actions=2,
        model_attempts=2,
        actions=[
            ActionRecord(
                1, 0, "a1", "key_combination", "Press Ctrl+S", "verified", "verified",
                args_summary={"keys": ["ctrl", "s"]}, app_process="notepad.exe"
            ),
            ActionRecord(
                1, 1, "a2", "click", "Click Save button", "verified", "verified",
                target_name="Save", app_process="notepad.exe"
            ),
        ],
    )
    pb_req = compile_cu_outcome_to_playbook("Save document in Notepad", "notepad.exe", ok_out)
    assert pb_req is not None
    assert pb_req.deterministic_ready is True

    pb1, err = store.upsert_playbook(pb_req)
    assert pb1 is not None and err is None
    assert pb1.success_count == 1
    # 1st auto-compiled run is GUIDED only (not auto-replayed yet)
    assert store.find_replayable_playbook("Save document in Notepad", app_process="notepad.exe") is None

    # 2nd verified run graduates to replay-eligible (conf = (2+1)/(2+0+2) = 0.75)
    pb2, _ = store.upsert_playbook(pb_req)
    assert pb2 is not None and pb2.success_count == 2 and pb2.confidence >= 0.75
    found = store.find_replayable_playbook("Save document in Notepad", app_process="notepad.exe")
    assert found is not None and found.id == pb2.id

    # Promote to One-Voice Routine
    routine, r_err = store.promote_playbook_to_routine(pb2.id, name="Quick Save Notepad")
    assert routine is not None and r_err is None and len(routine.steps) == 2

    # 2 consecutive failures auto-demote deterministic_ready to False
    store.record_playbook_outcome(pb2.id, succeeded=False)
    demoted = store.record_playbook_outcome(pb2.id, succeeded=False)
    assert demoted is not None and demoted.consecutive_failures == 2 and demoted.deterministic_ready is False
    assert store.find_replayable_playbook("Save document in Notepad", app_process="notepad.exe") is None


def test_midrun_recovery_lessons_and_session_process_recorder(tmp_path: Path) -> None:
    actions = [
        ActionRecord(1, 0, "a1", "click", "Click hidden icon", "unverified", "issued", detail="no_visual_delta", target_name="Menu"),
        ActionRecord(2, 0, "a2", "key_combination", "Open command palette", "verified", "verified", args_summary={"keys": ["ctrl", "shift", "p"]}),
    ]
    lessons = extract_midrun_recovery_lessons("Open palette", "code.exe", actions)
    assert len(lessons) == 1
    assert "click" in lessons[0].avoid_rule
    assert "key_combination" in lessons[0].resolution

    rec = SessionProcessRecorder(maxlen=12)
    rec.record(tool_name="list_windows", args={})  # skipped (read-only)
    rec.record(tool_name="launch_app", args={"target": "notepad"}, label="Open Notepad")
    rec.record(tool_name="keyboard_type", args={"text": "hello world"}, label="Type greeting")
    snap = rec.snapshot()
    assert len(snap) == 2
    assert snap[0].deterministic_step is not None

    pb_req = compile_session_trace_to_playbook("Morning Note", snap, trigger_phrases=["morning note"])
    assert pb_req is not None and pb_req.auto_compiled is False and pb_req.deterministic_ready is True

    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    saved_pb, _ = store.upsert_playbook(pb_req)
    assert saved_pb is not None
    # Explicit user save is immediately replayable on first save!
    assert store.find_replayable_playbook("Morning Note") is not None


def test_build_execution_brief_priority_and_bounding(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    store.record_error_lesson(
        ErrorLessonUpsertRequest(
            app_process="code.exe",
            tool_name="click",
            error_pattern="Clicked wrong panel",
            avoid_rule="Avoid clicking bottom bar in VS Code when opening terminal.",
            resolution="Use Ctrl+` hotkey instead.",
        )
    )
    store.upsert_playbook(
        PlaybookUpsertRequest(
            name="Run tests in VS Code",
            goal_pattern="Run tests in VS Code",
            app_process="code.exe",
            steps=[PlaybookStep(tool_or_action="hotkey", label="Ctrl+`", deterministic_step=RoutineStep(kind="keyboard_hotkey", args={"keys": ["ctrl", "`"]}))],
            deterministic_ready=True,
        )
    )
    brief = store.build_execution_brief("Run tests in VS Code", app_process="code.exe", max_chars=700)
    assert "[AVOID — LEARNED ERRORS]" in brief
    assert "[VERIFIED PROCESS / PLAYBOOK]" in brief
    assert brief.index("[AVOID — LEARNED ERRORS]") < brief.index("[VERIFIED PROCESS / PLAYBOOK]")
    assert len(brief) <= 700
    st = store.stats()
    assert st.get("error_lesson") == 1
    assert st.get("playbook") == 1
    assert store.reset("procedures") == 2
    assert store.stats()["total"] == 0


def test_routine_runner_invokes_on_confirm_for_protected_steps(tmp_path: Path) -> None:
    from app.memory_store import Routine
    from app.routine_runner import RoutineRunner

    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    ctrl = MagicMock()
    ctrl._abort_event = MagicMock()
    ctrl._abort_event.is_set.return_value = False
    runner = RoutineRunner(controller=ctrl, memory=store)

    r = Routine(
        id="r_test",
        name="Protected Step Test",
        trigger_phrases=["protected test"],
        steps=[RoutineStep(kind="keyboard_hotkey", args={"keys": ["win", "l"]}, label="Lock screen")],
        icon="zap",
        created_utc="2026-01-01T00:00:00Z",
        updated_utc="2026-01-01T00:00:00Z",
    )
    seen: list[str] = []
    res_denied = runner.run(r, on_confirm=lambda expl, _k, _a: (seen.append(expl), False)[1])
    assert res_denied["ok"] is False and res_denied["state"] == "denied"
    assert len(seen) == 1
    assert not ctrl.keyboard_hotkey.called
