"""Unit tests for hardened session_logger.py URL userinfo redaction, RFC JSON, tail I/O, and bounds (v1.17.27)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile

from app.session_logger import (
    SessionDebugRecorder,
    _read_tail_lines,
    _strip_url_query_and_fragment,
    sanitize_debug_value,
)


def test_session_logger_strips_url_userinfo_and_non_finite_floats() -> None:
    stripped = _strip_url_query_and_fragment("https://alice:SuperSecret99@api.example.com/v1/items?token=abc#frag")
    assert "SuperSecret99" not in stripped
    assert "alice:" not in stripped
    assert "token=abc" not in stripped
    assert "api.example.com/v1/items" in stripped

    # Non-finite floats must coerce to None so serialized JSON is strictly RFC 8259 compliant
    sanitized, _rc = sanitize_debug_value({"ok": 1.25, "bad_nan": float("nan"), "bad_inf": float("inf")})
    encoded = json.dumps(sanitized, allow_nan=False)
    parsed = json.loads(encoded)
    assert parsed == {"ok": 1.25, "bad_nan": None, "bad_inf": None}


def test_session_logger_bounded_tail_io_fifo_run_ids_and_json_byte_cap() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cu_log = root / "cu.jsonl"
        # Write 2 MB of historical records followed by a recent user record
        with cu_log.open("w", encoding="utf-8") as fh:
            for i in range(4000):
                fh.write(json.dumps({"origin": "user", "run_id": f"old_{i}", "pad": "x" * 500}) + "\n")
            fh.write(json.dumps({"origin": "user", "run_id": "run_205", "event": "terminal"}) + "\n")

        tail = _read_tail_lines(cu_log, max_bytes=32 * 1024, max_lines=50)
        assert len(tail) <= 50 and "run_205" in tail[-1]

        rec = SessionDebugRecorder(
            log_file=root / "session.jsonl",
            cu_log_file=cu_log,
            tool_errors_file=root / "tool_errors.jsonl",
            backend_log_file=root / "backend.log",
        )
        # FIFO run_id eviction must NEVER drop the most recently added run_id
        for i in range(210):
            rec.record(source="cu", event="step", run_id=f"run_{i}", persist=False)
        assert "run_209" in rec._run_ids
        assert "run_0" not in rec._run_ids
        assert len(rec._run_ids) == 200

        # JSON bundle respects max_bytes even with large cu_jsonl_tail
        bundle = rec.build_bundle(format="json", session_only=False, max_bytes=4096)
        assert bundle["ok"] is True
        assert bundle["truncated"] is True
        assert json.loads(bundle["content"])["schema"] == "gemini-live-session-debug/v1"
        assert rec.debug_snapshot()["bundles_built"] == 1
        assert "SessionDebugRecorder" in rec.format_debug_report()
