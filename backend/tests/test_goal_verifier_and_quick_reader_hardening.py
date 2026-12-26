"""Unit tests for hardened goal_verifier.py and quick_reader.py (v1.17.24)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app import goal_verifier as gv
from app import quick_reader as qr


def test_goal_verifier_word_boundaries_contradiction_fail_closed_and_telemetry() -> None:
    # Word-boundary regexes must NOT false-trigger ink_verified on "withdraw" or "drawer"
    spec_withdraw = gv.infer_goal_spec("Check if the drawer is open")
    assert "ink_verified" not in spec_withdraw.required_predicates

    spec_draw = gv.infer_goal_spec("Draw a house in Paint")
    assert "ink_verified" in spec_draw.required_predicates

    # Contradictions reported by visual judge MUST force satisfied=False (fail-closed)
    fake_client = MagicMock()
    fake_client.models.generate_content.return_value = SimpleNamespace(
        text='```json\n'
        + json.dumps(
            {
                "satisfied": True,
                "confidence": 0.92,
                "observed_evidence": "Form visible",
                "missing_steps": [],
                "contradictions": ["Red error banner says payment failed"],
            }
        )
        + "\n```"
    )
    judgment = gv.verify_goal_with_visual_judge(
        goal="Complete checkout",
        api_key="",
        screenshot_png=b"\x89PNGfake",
        client=fake_client,
    )
    assert judgment.satisfied is False
    assert len(judgment.contradictions) == 1
    assert gv.debug_snapshot()["stats"]["visual_contradiction_blocks"] >= 1
    assert "GoalVerifier" in gv.format_debug_report()


def test_quick_reader_blocks_unc_sensitive_paths_and_reads_bounded_bytes() -> None:
    for bad_path in (
        r"\\attacker\share\notes.txt",
        r"\\.\PhysicalDrive0",
        "/home/user/.ssh/id_ecdsa",
        "/home/user/.aws/credentials",
        "/home/user/.npmrc",
        "C:\\proj\\notes.txt\x00.png",
    ):
        with pytest.raises(ValueError, match="Blocked sensitive file"):
            qr.quick_read(source="file", path=bad_path)

    with pytest.raises(ValueError, match="Unsupported quick_read source"):
        qr.quick_read(source="invalid_src")  # type: ignore[arg-type]

    # Large sparse text file (> 4 MB) must only read MAX_FILE_BYTES (64 KiB) cleanly
    with tempfile.TemporaryDirectory() as td:
        big_txt = Path(td) / "huge_log.txt"
        with big_txt.open("wb") as fh:
            fh.write(b"HEADER_LINE\n")
            fh.write(b"A" * (4 * 1024 * 1024))
        res = qr.quick_read(source="file", path=str(big_txt))
        assert res["source"] == "file"
        assert res["char_count"] <= qr.MAX_FILE_BYTES
        assert res["text"].startswith("HEADER_LINE")

    assert "QuickReader" in qr.format_debug_report()
