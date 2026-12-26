"""Unit tests for hardened browser_targets.py and browser_driver.py (v1.17.21)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.browser_driver import MAX_FRAMES_PER_PAGE, ManagedBrowserDriver, _validate_start_url
from app.browser_targets import FillAction, WaitForAction, WebActArgs


def test_start_url_validation_and_fill_nul_rejection() -> None:
    assert _validate_start_url("https://example.com/app") == "https://example.com/app"
    for bad in (
        "javascript:alert(1)",
        "file:///C:/Windows/win.ini",
        "chrome://settings",
        "https://example.com/\r\nX-Inject: 1",
        "   ",
    ):
        with pytest.raises(ValueError):
            _validate_start_url(bad)

    with pytest.raises(ValueError, match="NUL"):
        FillAction._reject_nul_bytes("hello\x00world")


def test_managed_browser_driver_frame_eviction_selection_and_telemetry() -> None:
    drv = ManagedBrowserDriver(profile_dir=Path("unused"))
    page, locator = MagicMock(), MagicMock()
    page.get_by_role.return_value = locator
    locator.count.return_value = 1
    locator.nth.return_value = locator
    locator.inner_text.return_value = "  Active\nTab  "
    locator.get_attribute.side_effect = lambda attr: "false" if attr == "aria-selected" else None
    locator.is_visible.return_value = True
    locator.is_enabled.return_value = True
    locator.bounding_box.return_value = {"x": 10, "y": 20, "width": 100, "height": 32}
    page.url = "https://example.invalid/"
    drv._pages["pg_1"] = page

    # Enumerate more than MAX_FRAMES_PER_PAGE frames: oldest frame MUST be evicted
    frames = []
    for _ in range(MAX_FRAMES_PER_PAGE + 2):
        fid, nodes = drv.enumerate_visible_nodes("pg_1")
        frames.append((fid, nodes))

    oldest_fid, oldest_nodes = frames[0]
    latest_fid, latest_nodes = frames[-1]
    assert len(drv._frame_nodes) == MAX_FRAMES_PER_PAGE
    assert latest_nodes[0].name == "Active Tab"  # whitespace collapsed cleanly

    # Stale evicted frame is rejected
    with pytest.raises(ValueError, match="stale"):
        drv.execute_web_act(
            WebActArgs(
                page_id="pg_1",
                frame_id=oldest_fid,
                action=WaitForAction(op="wait_for", target_id=oldest_nodes[0].target_id, state="selected"),
            )
        )

    # Unselected tab must NOT report verified (Sol regression contract)
    tab = next(n for n in latest_nodes if n.role == "tab")
    res = drv.execute_web_act(
        WebActArgs(
            page_id="pg_1",
            frame_id=latest_fid,
            action=WaitForAction(op="wait_for", target_id=tab.target_id, state="selected"),
        )
    )
    assert res["status"] == "unverified"

    snap = drv.debug_snapshot()
    assert snap["tracked_frames"] == MAX_FRAMES_PER_PAGE
    assert snap["stale_rejections"] == 1
    assert snap["actions_unverified"] == 1
    assert "ManagedBrowserDriver" in drv.format_debug_report()
