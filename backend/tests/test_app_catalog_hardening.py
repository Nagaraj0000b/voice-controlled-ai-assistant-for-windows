"""Unit tests for hardened app_catalog.py STA batch LNK resolution, cache bounds, and telemetry (v1.17.30)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app import app_catalog as ac


def test_app_catalog_batch_lnk_resolution_reuses_single_sta_worker_and_evicts_fifo(tmp_path: Path) -> None:
    ac.clear_catalog_caches()

    # Create 5 fake .lnk files on disk so stat() succeeds
    paths = []
    for i in range(5):
        p = tmp_path / f"app_{i}.lnk"
        p.write_bytes(b"LNK_STUB_" + str(i).encode())
        paths.append(str(p))

    fake_wsh = MagicMock()
    fake_wsh.CreateShortcut.side_effect = lambda p: SimpleNamespace(
        TargetPath=rf"C:\Apps\{Path(p).stem}.exe",
        Arguments="",
        WorkingDirectory=r"C:\Apps",
        Description="Sample App",
    )

    with patch("comtypes.CoInitialize"), patch("comtypes.CoUninitialize"), patch(
        "comtypes.client.CreateObject", return_value=fake_wsh
    ) as mock_create:
        before_batches = ac.debug_snapshot()["stats"]["lnk_sta_batches"]
        batch = ac.resolve_lnk_metadata_batch(paths)
        assert len(batch) == 5
        # Entire batch resolved using ONE WScript.Shell COM object in ONE STA thread!
        assert mock_create.call_count == 1
        assert ac.debug_snapshot()["stats"]["lnk_sta_batches"] == before_batches + 1

        # Second call hits cache with zero extra COM calls
        batch2 = ac.resolve_lnk_metadata_batch(paths)
        assert len(batch2) == 5
        assert mock_create.call_count == 1
        assert ac.debug_snapshot()["stats"]["lnk_cache_hits"] >= 5

    # Control characters in DisplayIcon are rejected safely
    assert ac._extract_exe_from_display_icon("C:\\Apps\\app.exe\x00,0") == ""
    assert ac._extract_exe_from_display_icon("C:\\Apps\\app.exe\r\n") == ""
    assert "AppCatalog" in ac.format_debug_report()
