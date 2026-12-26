"""Unit tests for hardened experience_learner.py trace isolation, chord preservation, and telemetry (v1.17.31)."""

from __future__ import annotations

import json
from pathlib import Path

from app import experience_learner as el
from app.memory_store import MemoryStore
from app.outcomes import ActionRecord, ComputerUseOutcome


def test_experience_learner_trace_miner_isolates_fixtures_and_handles_stuck(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "mem.sqlite3")
    log_file = tmp_path / "cu.jsonl"

    rows = [
        # Fixture errors MUST be ignored even if repeated >= 2x
        {"origin": "fixture", "phase": "terminal", "state": "failed", "stopped_reason": "fixture_boom", "safe_message": "fake"},
        {"origin": "fixture", "phase": "terminal", "state": "failed", "stopped_reason": "fixture_boom", "safe_message": "fake"},
        # Real user stuck runs (stopped_reason="stuck") MUST distill into a stuck lesson
        {"origin": "user", "phase": "terminal", "state": "partial", "stopped_reason": "stuck", "safe_message": "no delta"},
        {"origin": "user", "phase": "terminal", "state": "partial", "stopped_reason": "stuck", "safe_message": "no delta"},
        {"origin": "user", "phase": "terminal", "state": "succeeded"},
    ]
    log_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    summary = el.mine_recent_trace_errors(store, log_file=log_file)
    assert summary["total_runs"] == 3
    assert summary["succeeded_runs"] == 1
    assert summary["lessons_created_or_updated"] == 1

    lessons = store.list_error_lessons()
    assert len(lessons) == 1
    assert lessons[0].signature == "trace_miner:computer_use:stuck"
    assert "stuck loop" in lessons[0].avoid_rule.lower()
    assert "ExperienceLearner" in el.format_learner_debug_report()


def test_experience_learner_preserves_ctrl_plus_drops_nan_and_reports_recorder_telemetry() -> None:
    clean = el.sanitize_args_for_memory(
        {"x": 100, "bad_nan": float("nan"), "bad_inf": float("inf"), "api_key": "AIzaSySecret12345678901234"}
    )
    assert clean == {"x": 100}

    outcome = ComputerUseOutcome(
        run_id="r1",
        state="succeeded",
        summary="Zoomed in",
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
                action="hotkey",
                intent="Zoom in",
                status="verified",
                effect="verified",
                args_summary={"keys": "ctrl++"},
                app_process="code.exe",
            )
        ],
    )
    pb = el.compile_cu_outcome_to_playbook("Zoom in editor", "code.exe", outcome)
    assert pb is not None and pb.deterministic_ready is True
    assert pb.steps[0].deterministic_step is not None
    assert pb.steps[0].deterministic_step.args["keys"] == ["ctrl", "plus"]

    rec = el.SessionProcessRecorder()
    rec.record(tool_name="list_windows", args={})
    rec.record(tool_name="open_url", args={"url": "https://example.com"})
    snap = rec.debug_snapshot()
    assert snap["recorded_count"] == 1 and snap["skipped_readonly"] == 1
    assert "SessionProcessRecorder" in rec.format_debug_report()
