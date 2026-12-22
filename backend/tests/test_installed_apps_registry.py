"""Tests for the persisted SQLite Installed Apps Map and strict launch confidence gate (v1.10.0)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from app.app_catalog import DiscoveredApp
from app.effect_broker import reduce_direct_tool_result
from app.memory_store import MemoryStore
from app.schemas import LaunchAppArgs
from app.win32_controller import Win32Controller


def test_installed_apps_sync_pin_search_and_directory(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    apps = [
        DiscoveredApp(
            display_name="Visual Studio Code",
            launch_kind="shortcut",
            launch_target=r"C:\StartMenu\Visual Studio Code.lnk",
            resolved_exe_path=r"C:\Apps\VSCode\Code.exe",
            process_name="Code.exe",
            source="start_menu",
        ),
        DiscoveredApp(
            display_name="Spotify",
            launch_kind="aumid",
            launch_target="SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify",
            aumid="SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify",
            source="apps_folder",
        ),
        DiscoveredApp(
            display_name="Blender 4.2",
            launch_kind="executable",
            launch_target=r"C:\Program Files\Blender\blender.exe",
            resolved_exe_path=r"C:\Program Files\Blender\blender.exe",
            process_name="blender.exe",
            source="uninstall_reg",
        ),
    ]

    sync1 = store.sync_installed_apps(apps)
    assert sync1["total"] == 3
    assert sync1["added"] == 3
    assert store.stats().get("installed_app") == 3

    listed = store.list_installed_apps(query="spotify")
    assert len(listed) == 1
    assert listed[0].display_name == "Spotify"

    # Pin Blender and verify pinned status survives rescan pruning
    blender = store.list_installed_apps(query="blender")[0]
    pinned = store.set_installed_app_pinned(blender.id, True)
    assert pinned is not None and pinned.pinned is True

    sync2 = store.sync_installed_apps(apps[:2], prune_missing=True)
    # Pinned Blender stays even if omitted from next scan
    assert sync2["total"] == 3
    directory = store.build_installed_apps_directory()
    assert "Blender 4.2*" in directory
    assert "Spotify" in directory

    brief = store.build_execution_brief("")
    assert "[INSTALLED APPS MAP]" in brief
    assert "Blender 4.2*" in brief


def test_launch_app_refuses_low_confidence_and_unindexed_guesses(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    store.sync_installed_apps(
        [
            DiscoveredApp(
                display_name="SuperNova Photo Studio Pro",
                launch_kind="executable",
                launch_target=r"C:\Apps\SuperNova\supernova.exe",
                resolved_exe_path=r"C:\Apps\SuperNova\supernova.exe",
                process_name="supernova.exe",
                source="start_menu",
            )
        ]
    )

    ctrl = Win32Controller(memory=store)
    ctrl.list_windows = MagicMock(return_value=[])
    ctrl._get_active_hwnd = MagicMock(return_value=0)

    # Low-confidence loose substring ("nova") MUST NOT blindly launch SuperNova Photo Studio Pro!
    with patch("app.win32_controller.resolve_app_executable", return_value=None), patch(
        "app.win32_controller.resolve_start_menu_shortcut", return_value=None
    ), patch("app.win32_controller.resolve_installed_app_aumid", return_value=None), patch(
        "app.win32_controller.search_installed_apps", return_value=[]
    ), patch("app.win32_controller.subprocess.Popen") as mock_popen, patch(
        "app.win32_controller.shell32.ShellExecuteW"
    ) as mock_shell:
        res_low = ctrl.launch_app(LaunchAppArgs(target="nova", wait_for_window=False))
        res_unknown = ctrl.launch_app(LaunchAppArgs(target="HallucinatedAppXYZ", wait_for_window=False))

    mock_popen.assert_not_called()
    mock_shell.assert_not_called()

    assert res_low["launched"] is False
    assert res_low["verified"] is False
    assert res_low["claim_done_allowed"] is False
    assert res_low["low_confidence"] is True
    assert res_low["candidates"][0]["display_name"] == "SuperNova Photo Studio Pro"

    assert res_unknown["launched"] is False
    assert res_unknown["verified"] is False
    assert res_unknown["claim_done_allowed"] is False
    assert res_unknown["status"] == "not_found"

    # Effect broker MUST reduce both to ok=False
    ok_low, err_low = reduce_direct_tool_result("launch_app", res_low)
    ok_unk, err_unk = reduce_direct_tool_result("launch_app", res_unknown)
    assert ok_low is False and err_low
    assert ok_unk is False and err_unk
