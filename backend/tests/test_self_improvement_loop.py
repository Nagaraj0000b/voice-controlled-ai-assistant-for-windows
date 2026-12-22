"""Tests for Closed-Loop Self-Improvement: Failure Reflection, RunTrace Mining, Confidence Lifecycle & Voice Corrections."""

from __future__ import annotations

import json
from pathlib import Path

from app.experience_learner import (
    capture_user_correction,
    distill_failure_reflection,
    mine_recent_trace_errors,
)
from app.memory_store import ErrorLessonUpsertRequest, MemoryStore


def test_error_lesson_confidence_promotion_pin_and_auto_resolve(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    unpinned, err1 = store.record_error_lesson(
        ErrorLessonUpsertRequest(
            app_process="notepad.exe",
            tool_name="computer_use",
            error_pattern="Clicked wrong save icon",
            avoid_rule="Use Ctrl+S instead of clicking toolbar.",
            source="verifier",
        )
    )
    pinned, err2 = store.record_error_lesson(
        ErrorLessonUpsertRequest(
            app_process="notepad.exe",
            tool_name="computer_use",
            error_pattern="Closed without saving",
            avoid_rule="Never close Notepad before verifying asterisk is gone.",
            source="user_correction",
            pinned=True,
        )
    )
    assert err1 is None and unpinned is not None
    assert err2 is None and pinned is not None
    assert pinned.pinned is True
    assert pinned.severity == "high"

    # 5 clean verified runs in notepad.exe promote confidence and auto-resolve unpinned lesson,
    # while keeping the pinned rule active!
    for _ in range(5):
        store.record_error_lesson_prevented(app_process="notepad.exe", tool_name="computer_use")

    lessons = {l.id: l for l in store.list_error_lessons(app_process="notepad.exe")}
    assert lessons[unpinned.id].prevented_count == 5
    assert lessons[unpinned.id].status == "resolved"
    assert lessons[pinned.id].prevented_count == 5
    assert lessons[pinned.id].status == "active"

    # Dashboard update_error_lesson toggles pinned & status
    toggled = store.update_error_lesson(unpinned.id, pinned=True, status="active")
    assert toggled is not None and toggled.pinned is True and toggled.status == "active"


def test_run_trace_log_miner_extracts_recurring_failures_and_ignores_transient(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    log_path = tmp_path / "cu.jsonl"
    records = [
        {"phase": "terminal", "state": "succeeded"},
        {"phase": "terminal", "state": "succeeded"},
        {"phase": "terminal", "state": "partial", "stopped_reason": "goal_verification_failed", "safe_message": "Search box still empty"},
        {"phase": "terminal", "state": "partial", "stopped_reason": "goal_verification_failed", "safe_message": "Results not loaded"},
        {"phase": "terminal", "state": "failed", "stopped_reason": "rate_limited", "safe_message": "429 quota exceeded"},
        {"phase": "terminal", "state": "failed", "stopped_reason": "rate_limited", "safe_message": "429 quota exceeded"},
    ]
    log_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    report = mine_recent_trace_errors(store, log_file=log_path)
    assert report["total_runs"] == 6
    assert report["succeeded_runs"] == 2
    assert report["verification_failures"] == 2
    assert report["lessons_created_or_updated"] == 1  # rate_limited ignored, goal_verification_failed mined!

    lessons = store.list_error_lessons()
    assert len(lessons) == 1
    assert lessons[0].source == "trace_miner"
    assert "goal_verification_failed" in lessons[0].signature


def test_distill_failure_reflection_and_capture_user_correction(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")

    # Transient errors are ignored
    assert distill_failure_reflection(goal="Open Docs", stopped_reason="rate_limited", summary="HTTP 429") is None

    # Verification failure distills actionable lesson
    ref = distill_failure_reflection(
        goal="Filter items under $50",
        stopped_reason="goal_verification_failed",
        summary="Price filter was not applied.",
        app_process="chrome.exe",
        missing_steps=["Click Apply Filter button"],
    )
    assert ref is not None
    assert ref.source == "verifier"
    assert "Apply Filter" in ref.resolution

    # Verbal user correction atomically creates pinned lesson + preference + updates browser preference
    res = capture_user_correction(
        store,
        mistake="Opened Microsoft Edge instead of Chrome",
        correct_behavior="Always open web searches and URLs in Google Chrome",
        preferred_browser="chrome",
    )
    assert res["ok"] is True
    assert res["preferred_browser"] == "chrome"
    assert store.get_preferences().preferred_browser == "chrome"

    brief = store.build_execution_brief("web search")
    assert "[USER PREFERENCES]" in brief
    assert "browser=chrome" in brief
    assert "[AVOID — LEARNED ERRORS]" in brief
    assert "NEVER repeat: Opened Microsoft Edge instead of Chrome" in brief
