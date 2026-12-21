"""Tests for v1.0.0 REA Bridge (PE/ASAR evidence parser) & AppIntrospector App Cards."""

from __future__ import annotations

import json
from pathlib import Path
import struct
from unittest.mock import MagicMock

import pytest

from app.app_inspector import AppIntrospector
from app.memory_store import MemoryStore
from app.rea_bridge import ReaBridge, probe_re_tools
from app.schemas import MonitorInfo, WindowInfo


def _write_minimal_pe64(path: Path) -> None:
    """Create a tiny valid PE32+ (64-bit) stub binary for safe offline header parsing tests."""
    dos = bytearray(0x80)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 0x80)  # e_lfanew = 0x80

    pe = bytearray(0x100)
    pe[0:4] = b"PE\x00\x00"
    struct.pack_into("<HH", pe, 4, 0x8664, 2)  # AMD64, 2 sections
    struct.pack_into("<H", pe, 20, 0xF0)  # SizeOfOptionalHeader
    struct.pack_into("<H", pe, 24, 0x20B)  # PE32+ magic
    path.write_bytes(bytes(dos) + bytes(pe))


def _write_minimal_asar(path: Path, files_dict: dict) -> None:
    """Write a minimal valid Electron ASAR header (Chromium Pickle layout)."""
    payload = json.dumps({"files": files_dict}).encode("utf-8")
    pad = (4 - (len(payload) % 4)) % 4
    padded = payload + (b"\x00" * pad)
    header = struct.pack("<IIII", 4, len(padded) + 8, len(padded) + 4, len(payload))
    path.write_bytes(header + padded)


def test_probe_re_tools_json_serializable() -> None:
    status = probe_re_tools()
    dumped = status.model_dump()
    assert dumped["builtin_inspector_ready"] is True
    assert isinstance(dumped["rea_cli_available"], bool)
    assert isinstance(dumped["npx_available"], bool)
    assert json.dumps(dumped)  # strictly JSON serializable


def test_rea_bridge_parses_electron_pe_and_asar_and_blocks_private_paths(tmp_path: Path) -> None:
    # Build fixture in a workspace-local non-AppData dir so real is_blocked_inspection_path is exercised!
    import shutil
    fixture_root = Path(__file__).resolve().parent / "_tmp_rea_fixture"
    shutil.rmtree(fixture_root, ignore_errors=True)
    try:
        app_dir = fixture_root / "SampleElectronApp"
        res_dir = app_dir / "resources"
        res_dir.mkdir(parents=True)
        exe = app_dir / "sample.exe"
        _write_minimal_pe64(exe)
        _write_minimal_asar(
            res_dir / "app.asar",
            {
                "package.json": {"size": 120},
                "dist": {"files": {"main.js": {"size": 2048}, "preload.js": {"size": 512}}},
            },
        )

        bridge = ReaBridge()
        rep = bridge.inspect_executable_layout(exe)
        assert rep.target_kind == "electron_chromium"
        assert any("PE binary" in e for e in rep.evidence)
        assert rep.recovered_graph["pe"]["is_pe"] is True
        assert rep.recovered_graph["asar"]["entry_count"] >= 2
        assert "package.json" in rep.recovered_graph["asar"]["top_level_entries"]

        # Security boundary: private user data / AppData / credentials MUST be rejected
        env_file = fixture_root / ".env"
        env_file.write_text("API_KEY=secret", encoding="utf-8")
        with pytest.raises(ValueError, match="Blocked"):
            bridge.inspect_executable_layout(env_file)
        with pytest.raises(ValueError, match="Blocked"):
            bridge.inspect_executable_layout(tmp_path / "app.exe")  # inside AppData\Local\Temp
    finally:
        shutil.rmtree(fixture_root, ignore_errors=True)


def test_app_introspector_builds_and_persists_app_card(tmp_path: Path, monkeypatch) -> None:
    mem = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    ctrl = MagicMock()
    ctrl.list_windows.return_value = [
        WindowInfo(
            hwnd=12345,
            title="Visual Studio Code — main.py",
            process_name="Code.exe",
            pid=4242,
            is_active=True,
            is_minimized=False,
            is_maximized=True,
            left=0,
            top=0,
            width=1920,
            height=1080,
        )
    ]
    ctrl._get_active_hwnd.return_value = 12345
    ctrl.screen.get_monitor.return_value = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
    ctrl._monitor_for_point.return_value = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
    ctrl.uia.inspect_hwnds.return_value = [
        {"name": "Explorer", "type": "button", "automation_id": "workbench.view.explorer", "accelerator_key": "Ctrl+Shift+E", "patterns": ["invoke"]},
        {"name": "Search", "type": "input", "automation_id": "search.input", "accelerator_key": "Ctrl+Shift+F", "patterns": ["value"]},
        {"name": "Command Palette", "type": "button", "automation_id": "quickInput", "accelerator_key": "Ctrl+Shift+P", "patterns": ["invoke"]},
        {"name": "Terminal", "type": "button", "automation_id": "workbench.panel.terminal", "patterns": ["invoke"]},
        {"name": "Run", "type": "button", "automation_id": "workbench.view.debug", "patterns": ["invoke"]},
    ]
    monkeypatch.setattr("app.app_inspector.get_window_class_name", lambda _h: "Chrome_WidgetWin_1")
    monkeypatch.setattr("app.app_inspector.get_process_executable_path", lambda _p: None)

    inspector = AppIntrospector(ctrl, mem)
    report = inspector.inspect_app(title_or_process="code", deep=False, save_to_memory=True)

    assert report.process_name == "Code.exe"
    assert report.ui_stack == "electron_or_cef"
    assert report.recommended_strategy == "uia_and_shortcuts"
    assert report.shortcuts["Command Palette"] == "Ctrl+Shift+P"
    assert report.cached_memory_id is not None

    cards = mem.list_items(category="app_card")
    assert len(cards) == 1
    assert cards[0].canonical_key == "app_card:code.exe"
    assert "Ctrl+Shift+P" in cards[0].content
