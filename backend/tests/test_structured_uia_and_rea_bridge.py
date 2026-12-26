"""Unit tests for hardened structured_uia.py and rea_bridge.py (v1.17.17)."""

from __future__ import annotations

import json
import math
from pathlib import Path
import struct
import tempfile

import pytest

from app import structured_uia
from app.rea_bridge import (
    ReaBridge,
    inspect_electron_asar_header,
    inspect_pe_header_readonly,
    is_blocked_inspection_path,
)


def _write_pe64_with_subsystem(path: Path, *, pe_offset: int = 0x80, subsystem: int = 2, trailing_bytes: int = 0) -> None:
    dos = bytearray(pe_offset)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, pe_offset)

    pe = bytearray(0x100)
    pe[0:4] = b"PE\x00\x00"
    struct.pack_into("<HH", pe, 4, 0x8664, 2)
    struct.pack_into("<H", pe, 20, 0xF0)
    struct.pack_into("<H", pe, 24, 0x20B)
    struct.pack_into("<H", pe, 92, subsystem)
    with path.open("wb") as fh:
        fh.write(dos)
        fh.write(pe)
        if trailing_bytes > 0:
            fh.seek(pe_offset + len(pe) + trailing_bytes - 1)
            fh.write(b"\x00")


def test_structured_uia_sanitizes_newlines_nan_bools_and_tracks_duplicate_controls() -> None:
    before = [
        {"name": "Delete\r\nRow", "type": "button", "x": 100, "y": 50, "accelerator_key": "Del\n"},
        {"name": "Delete Row", "type": "button", "x": 100, "y": 90},
        {"name": "Glitch", "type": "button", "x": float("nan"), "y": True},
        "not-a-dict",  # type: ignore[list-item]
    ]
    controls, shortcuts = structured_uia.format_uia_context_lines(before)
    assert "\n" not in controls and "\r" not in controls
    assert "#1 Delete Row [button @(100,50) Del]" in controls
    assert "#3 Glitch [button]" in controls
    assert "Delete Row=Del" in shortcuts

    # Removing one of two identically named buttons MUST be detected
    after = [
        {"name": "Delete Row", "type": "button", "x": 100, "y": 50, "accelerator_key": "Del"},
        {"name": "Glitch", "type": "button", "x": float("inf"), "y": False, "patterns": "invoke"},
    ]
    diff = structured_uia.compute_uia_diff(before, after)
    assert diff["removed"] == ["Delete Row [button]"]
    assert diff["changed_count"] == 1
    assert "StructuredUIA" in structured_uia.format_debug_report()


def test_rea_bridge_blocks_unc_device_paths_and_handles_corrupt_asar() -> None:
    assert is_blocked_inspection_path(r"\\attacker-host\share\evil.exe") is True
    assert is_blocked_inspection_path(r"\\.\PhysicalDrive0") is True
    assert is_blocked_inspection_path(r"\\?\UNC\server\share\app.exe") is True
    assert is_blocked_inspection_path("C:\\Program Files\\App\\app.exe\x00.png") is True
    assert is_blocked_inspection_path(r"C:\Users\alice\AppData\Local\Programs\Microsoft VS Code\Code.exe") is False
    assert is_blocked_inspection_path(r"C:\Users\alice\AppData\Roaming\Secret\app.exe") is True

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        # Corrupt/truncated ASAR must return valid_asar=False instead of raising
        bad_asar = root / "app.asar"
        bad_asar.write_bytes(struct.pack("<IIII", 4, 32, 28, 20) + b"{truncated")
        assert inspect_electron_asar_header(bad_asar) == {"valid_asar": False}

        # Valid PE with pe_offset > 4096 and large sparse tail reads O(1) bytes safely
        big_exe = root / "large_app.exe"
        _write_pe64_with_subsystem(big_exe, pe_offset=8192, subsystem=2, trailing_bytes=8 * 1024 * 1024)
        pe = inspect_pe_header_readonly(big_exe)
        assert pe["is_pe"] is True
        assert pe["architecture"] == "x64"
        assert pe["pe_format"] == "PE32+"
        assert pe["subsystem"] == "windows_gui"
        assert pe["file_size_kb"] >= 8192.0


def test_rea_bridge_missing_file_redacts_full_path_and_tracks_telemetry() -> None:
    bridge = ReaBridge()
    with pytest.raises(ValueError, match="Blocked"):
        bridge.inspect_executable_layout(r"\\evil\share\tool.exe")

    missing = bridge.inspect_executable_layout("/nonexistent_safe_dir_12345/missing_app.exe")
    assert missing.target == "missing_app.exe"
    assert missing.target_kind == "missing"

    snap = bridge.debug_snapshot()
    assert snap["blocked_count"] == 1
    assert snap["missing_count"] == 1
    assert "ReaBridge" in bridge.format_debug_report()
