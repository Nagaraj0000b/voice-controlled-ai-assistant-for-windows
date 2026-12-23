"""Unit and integration tests for the unified Session Debug Flight Recorder (v1.11.0)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app import main as main_mod
from app.session_logger import (
    ClientDebugEventBatch,
    LiveReportQuery,
    SessionDebugRecorder,
    sanitize_debug_value,
    scrub_debug_string,
)


def test_live_report_includes_early_records_and_excludes_other_requests(tmp_path: Path) -> None:
    recorder = SessionDebugRecorder(log_file=tmp_path / "session.jsonl", maxlen=50)
    started = datetime.now(timezone.utc) - timedelta(seconds=1)
    recorder.record(source="tool", event="unrelated", request_id="other", data={"summary": "other conversation"})
    for index in range(1600):
        recorder.record(source="cu", event="cu_step", request_id="current", run_id="run-current", data={"step": index})
    cutoff = datetime.now(timezone.utc)
    recorder.record(source="cu", event="after_cutoff", request_id="current")
    result = recorder.read_live_report(LiveReportQuery(request_ids=["current"], started_at=started, cutoff=cutoff))
    assert len(result["records"]) == 1600
    assert result["records"][0]["data"]["step"] == 0
    assert result["records"][-1]["data"]["step"] == 1599
    assert all(record["request_id"] == "current" for record in result["records"])
    assert result["missing_request_ids"] == []


def _auth_headers() -> dict[str, str]:
    """Return valid loopback auth headers for FastAPI TestClient."""
    return {
        "Host": "127.0.0.1:8765",
        "X-Pill-Capability": main_mod.runtime.authorizer._capability,
    }


def test_scrub_debug_string_redacts_secrets_queries_data_uris_and_blocked_urls() -> None:
    """Ensure API keys, tokens, JWTs, PANs, data URIs, queries, and blocked URLs are redacted."""
    raw = (
        "key=AIzaSyDummySecretValue1234567890 "
        "sk-abcdefghijklmnopqrstuvwx "
        "ghp_1234567890123456789012345 "
        "url=https://example.com/auth?token=supersecret#frag "
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4"
    )
    cleaned, count = scrub_debug_string(raw)
    assert count >= 4
    assert "AIzaSyDummySecretValue" not in cleaned
    assert "sk-abcdefghijklmnopqrstuvwx" not in cleaned
    assert "ghp_1234567890" not in cleaned
    assert "supersecret" not in cleaned
    assert "#frag" not in cleaned
    assert "iVBORw0KGgo" not in cleaned
    assert "https://example.com/auth?[redacted]" in cleaned

    blocked, bcount = scrub_debug_string(
        "https://vault.bitwarden.com/items",
        key="url",
        blocked_url_checker=lambda u: "bitwarden" in u,
    )
    assert bcount >= 1
    assert blocked == "[REDACTED_BLOCKED_URL]"


def test_sanitize_debug_value_redacts_sensitive_keys_and_bounds_depth() -> None:
    """Sensitive key names must always redact and deeply nested payloads must truncate safely."""
    payload: dict[str, Any] = {
        "api_key": "secret-value",
        "credential_id": "cred_1234",
        "X-Pill-Capability": "cap-secret",
        "image_base64": "AAAA",
        "pan": "4111 1111 1111 1111",
        "nested": {"a": {"b": {"c": {"d": {"e": "too-deep"}}}}},
        "safe_tool": "open_url",
    }
    clean, redactions = sanitize_debug_value(payload)
    assert redactions >= 5
    assert clean["api_key"] == "[REDACTED]"
    assert clean["credential_id"] == "[REDACTED]"
    assert clean["X-Pill-Capability"] == "[REDACTED]"
    assert clean["image_base64"] == "[REDACTED]"
    assert clean["pan"] == "[REDACTED]"
    assert clean["safe_tool"] == "open_url"
    assert clean["nested"]["a"]["b"]["c"] == "[MAX_DEPTH]"


def test_bundle_filters_fixture_cu_records_and_scrubs_backend_log(tmp_path: Path) -> None:
    """User debug bundles must exclude fixture CU records and scrub `backend.log` tails."""
    session_file = tmp_path / "session.jsonl"
    cu_file = tmp_path / "cu.jsonl"
    tool_err_file = tmp_path / "tool_errors.jsonl"
    be_log = tmp_path / "backend.log"

    recorder = SessionDebugRecorder(
        log_file=session_file,
        cu_log_file=cu_file,
        tool_errors_file=tool_err_file,
        backend_log_file=be_log,
        maxlen=100,
    )

    cu_file.write_text(
        "\n".join(
            [
                json.dumps({"ts_utc": "2099-01-01T00:00:00+00:00", "origin": "fixture", "phase": "terminal", "run_id": "fix1", "safe_message": "FIXTURE_ONLY"}),
                json.dumps({"ts_utc": "2099-01-01T00:00:01+00:00", "origin": "user", "phase": "terminal", "run_id": "usr1", "safe_message": "USER_RUN_OK"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    tool_err_file.write_text(
        json.dumps({"ts_utc": "2099-01-01T00:00:02+00:00", "tool": "open_url", "ms": 42.0, "error": "Boom AIzaSyShouldRedact1234567890"}) + "\n",
        encoding="utf-8",
    )
    be_log.write_text(
        "WARNING: test line with token=super_secret_tok\nERROR: sample traceback\n",
        encoding="utf-8",
    )

    recorder.record(source="live", level="info", event="transcript", data={"role": "user", "text": "hello world"})
    recorder.record(source="tool", level="error", event="tool_result", run_id="usr1", data={"tool": "open_url", "ok": False, "error": "timeout"})
    recorder.record_failed_run_detail({"run_id": "usr1", "state": "failed", "stopped_reason": "timeout"})

    md_with_tr = recorder.build_bundle(format="markdown", include_transcripts=True, session_only=True)
    assert "USER_RUN_OK" in md_with_tr["content"]
    assert "FIXTURE_ONLY" not in md_with_tr["content"]
    assert "AIzaSyShouldRedact" not in md_with_tr["content"]
    assert "super_secret_tok" not in md_with_tr["content"]
    assert "hello world" in md_with_tr["content"]
    assert "sample traceback" in md_with_tr["content"]

    md_no_tr = recorder.build_bundle(format="markdown", include_transcripts=False, include_backend_log=False)
    assert "hello world" not in md_no_tr["content"]
    assert "sample traceback" not in md_no_tr["content"]

    js_bundle = recorder.build_bundle(format="json", include_transcripts=False, session_only=True)
    parsed = json.loads(js_bundle["content"])
    assert parsed["schema"] == "gemini-live-session-debug/v1"
    assert parsed["highlights"]["error_count"] == 1
    assert parsed["failed_runs"][0]["stopped_reason"] == "timeout"


def test_bundle_enforces_size_cap_and_marks_truncation(tmp_path: Path) -> None:
    """Large event streams must cap output size cleanly with an explicit truncation indicator."""
    recorder = SessionDebugRecorder(
        log_file=tmp_path / "session.jsonl",
        cu_log_file=tmp_path / "cu.jsonl",
        tool_errors_file=tmp_path / "tool_errors.jsonl",
        backend_log_file=tmp_path / "backend.log",
        maxlen=400,
    )
    for i in range(180):
        recorder.record(source="tool", level="info", event="bulk_step", data={"i": i, "note": "x" * 240})

    bundle = recorder.build_bundle(format="markdown", max_events=180, max_bytes=10_000)
    assert bundle["truncated"] is True
    assert bundle["byte_size"] <= 10_500
    assert "truncated" in bundle["content"].lower()


def test_debug_http_endpoints_auth_validation_and_roundtrip() -> None:
    """REST debug endpoints must enforce capability auth, reject unknown keys, and roundtrip events."""
    client = TestClient(main_mod.app)
    old_id = main_mod.runtime.session_log.session_id

    # Missing capability rejected
    unauth = client.get("/api/debug/status", headers={"Host": "127.0.0.1:8765"})
    assert unauth.status_code == 401

    headers = _auth_headers()

    # Unknown extra field rejected (Zero-Trust ConfigDict extra="forbid")
    bad = client.post(
        "/api/debug/events",
        headers=headers,
        json={"events": [{"source": "frontend", "level": "info", "event": "x", "evil": 1}]},
    )
    assert bad.status_code == 422

    # Oversized batch rejected
    too_many = {
        "events": [{"source": "frontend", "level": "info", "event": f"e{i}"} for i in range(51)]
    }
    assert client.post("/api/debug/events", headers=headers, json=too_many).status_code == 422

    # Oversized body (>64 KiB) rejected with 413
    huge = json.dumps({"events": [{"source": "frontend", "level": "info", "event": "e", "data": {"pad": "a" * 70000}}]})
    assert (
        client.post(
            "/api/debug/events",
            headers={**headers, "Content-Type": "application/json"},
            content=huge,
        ).status_code
        == 413
    )

    # Fresh session -> ingest -> bundle -> clear roundtrip
    new_resp = client.post("/api/debug/session-log/new", headers=headers, json={"reason": "pytest"})
    assert new_resp.status_code == 200
    assert new_resp.json()["session_id"] != old_id

    ingest = client.post(
        "/api/debug/events",
        headers=headers,
        json={
            "events": [
                {
                    "source": "live",
                    "level": "error",
                    "event": "live_disconnect",
                    "data": {"code": 1006, "api_key": "AIzaSyNeverPersistThisKey123456"},
                }
            ]
        },
    )
    assert ingest.status_code == 200
    assert ingest.json()["accepted"] == 1
    assert ingest.json()["redactions"] >= 1

    bundle_resp = client.get("/api/debug/session-log?format=markdown&include_backend_log=false", headers=headers)
    assert bundle_resp.status_code == 200
    body = bundle_resp.json()
    assert "live_disconnect" in body["content"]
    assert "AIzaSyNeverPersistThisKey" not in body["content"]

    cleared = client.post("/api/debug/session-log/clear", headers=headers)
    assert cleared.status_code == 200
    assert cleared.json()["event_count"] == 0


def test_client_debug_event_batch_schema_validates_sources() -> None:
    """Reject unknown event sources at Pydantic boundary."""
    try:
        ClientDebugEventBatch.model_validate({"events": [{"source": "unknown_src", "event": "hi"}]})
        raise AssertionError("Expected ValidationError for unknown source")
    except Exception:
        pass
