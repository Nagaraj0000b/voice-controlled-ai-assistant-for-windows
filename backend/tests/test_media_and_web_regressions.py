"""Regression tests for media transport keys, web navigation under Foreground Lock, and error-lesson hygiene."""

from __future__ import annotations

import uuid
from unittest.mock import patch

from app.experience_learner import classify_tool_error_lesson
from app.main import runtime
from app.schemas import (
    KeyboardHotkeyArgs,
    MediaControlArgs,
    OpenUrlArgs,
    ToolExecutionRequest,
    WindowInfo,
)
from app.win32_controller import (
    APPCOMMAND_MEDIA_NEXTTRACK,
    HWND_BROADCAST,
    WM_APPCOMMAND,
    Win32Controller,
)


def _browser_win(hwnd: int = 101, proc: str = "chrome.exe", title: str = "YouTube - Google Chrome") -> WindowInfo:
    return WindowInfo(
        hwnd=hwnd,
        title=title,
        process_name=proc,
        pid=400 + hwnd,
        is_active=False,
        is_minimized=True,
        is_maximized=False,
        left=-32000,
        top=-32000,
        width=160,
        height=28,
    )


def test_media_control_bypasses_elevation_check_and_uses_scancode() -> None:
    """Global media keys bypass UIPI focus blocking and include hardware scan codes."""
    ctrl = Win32Controller()
    captured: list[tuple[int, int, int]] = []

    def fake_send_input(_n: int, ptr, _sz: int) -> int:
        ki = ptr._obj.ki
        captured.append((int(ki.wVk), int(ki.wScan), int(ki.dwFlags)))
        return 1

    with (
        patch.object(ctrl, "_get_active_hwnd", return_value=999),
        patch.object(ctrl, "_assert_not_elevated_target", side_effect=AssertionError("must not check elevation for global media key")),
        patch("app.win32_controller.user32.MapVirtualKeyW", return_value=0x19),
        patch("app.win32_controller.user32.SendInput", side_effect=fake_send_input),
        patch.object(ctrl, "_get_audio_state", return_value=(50, False)),
    ):
        res = ctrl.media_control(MediaControlArgs(action="next_track"))

    assert res["method"] == "send_input"
    assert res["action"] == "next_track"
    assert captured[0][0] == 0xB0  # VK_MEDIA_NEXT_TRACK
    assert captured[0][1] == 0x19  # hardware scan code
    assert captured[1][0] == 0xB0
    assert captured[1][1] == 0x19


def test_media_control_falls_back_to_wm_appcommand_when_sendinput_blocked() -> None:
    """When SendInput returns 0 for a media key, media_control falls back to WM_APPCOMMAND."""
    ctrl = Win32Controller()
    with (
        patch.object(ctrl, "_get_active_hwnd", return_value=0),
        patch("app.win32_controller.user32.MapVirtualKeyW", return_value=0x19),
        patch("app.win32_controller.user32.SendInput", return_value=0),
        patch("app.win32_controller.user32.SendMessageTimeoutW", return_value=1) as mock_bcast,
        patch.object(ctrl, "_get_audio_state", return_value=(50, False)),
    ):
        res = ctrl.media_control(MediaControlArgs(action="next_track"))

    assert res["method"] == "wm_appcommand"
    args = mock_bcast.call_args.args
    assert args[0] == HWND_BROADCAST
    assert args[1] == WM_APPCOMMAND
    assert args[3] == (APPCOMMAND_MEDIA_NEXTTRACK << 16)


def test_non_media_hotkey_still_checks_elevated_target() -> None:
    """Regular keyboard shortcuts must still fail fast when targeting an elevated window."""
    ctrl = Win32Controller()
    with (
        patch.object(ctrl, "_get_active_hwnd", return_value=999),
        patch.object(ctrl, "_assert_not_elevated_target", side_effect=RuntimeError("elevated blocked")) as mock_elev,
    ):
        try:
            ctrl.keyboard_hotkey(KeyboardHotkeyArgs(keys=["ctrl", "v"]))
            assert False, "expected RuntimeError"
        except RuntimeError as exc:
            assert "elevated blocked" in str(exc)
    mock_elev.assert_called_once_with(hwnd=999)


def test_open_url_tolerates_foreground_lock_when_browser_exists() -> None:
    """If ShellExecuteW succeeded and a browser exists, Foreground Lock degrades to focus_warning, not ok=False."""
    ctrl = Win32Controller()
    win = _browser_win()
    with (
        patch.object(ctrl, "detect_default_browser", return_value="edge"),
        patch("app.win32_controller.shell32.ShellExecuteW", return_value=42),
        patch.object(ctrl, "_wait_for_browser_window", return_value=None),
        patch.object(ctrl, "_find_open_browser_window", return_value=win),
    ):
        res = ctrl.open_url(OpenUrlArgs(url="https://example.com", browser="default"))

    assert res["opened"] is True
    assert res["window_ready"] is True
    assert res["focus_acquired"] is False
    assert "Foreground Lock" in res["focus_warning"]
    assert res["focused_window"] == win.title


def test_open_url_reports_not_ready_when_no_browser_window_exists() -> None:
    """If no browser window exists at all after launch, window_ready stays truthfully False."""
    ctrl = Win32Controller()
    with (
        patch.object(ctrl, "detect_default_browser", return_value="chrome"),
        patch("app.win32_controller.shell32.ShellExecuteW", return_value=42),
        patch.object(ctrl, "_wait_for_browser_window", return_value=None),
        patch.object(ctrl, "_find_open_browser_window", return_value=None),
    ):
        res = ctrl.open_url(OpenUrlArgs(url="https://example.com", browser="default"))

    assert res["opened"] is True
    assert res["window_ready"] is False


def test_web_search_uses_extension_for_new_tab_and_maps_engine() -> None:
    """web_search uses the connected MV3 extension even when same_tab=False and supports maps/perplexity."""
    runtime.controller.clear_emergency_stop()
    runtime.run_manager.rearm_emergency_stop()
    win = _browser_win(title="coffee near me - Google Maps - Google Chrome")
    seen: list[tuple[str, bool]] = []

    def fake_nav(
        url: str,
        *,
        same_tab: bool = True,
        tab_id=None,
        force_new_window: bool = False,
        preferred_window_title=None,
    ):
        seen.append((url, same_tab))
        return {"ok": True, "tab_id": 42, "title": "coffee near me - Google Maps", "via": "extension"}

    with (
        patch.object(type(runtime.browser_ext), "is_connected", new_callable=lambda: property(lambda _s: True)),
        patch.object(runtime.browser_ext, "status", return_value={"connected": True, "browser": "chrome", "tab_count": 2}),
        patch.object(runtime.browser_ext, "navigate_tab_sync", side_effect=fake_nav),
        patch.object(runtime.controller, "_find_open_browser_window", return_value=win),
        patch.object(runtime.controller, "_focus_open_browser", return_value=win),
    ):
        res = runtime.execute_tool_sync(
            ToolExecutionRequest(
                request_id=f"req_ws_maps_{uuid.uuid4().hex[:8]}",
                tool_name="web_search",
                args={"query": "coffee near me", "engine": "maps", "same_tab": False},
            )
        )

    assert res.ok is True
    assert res.data["via"] == "extension"
    assert res.data["window_ready"] is True
    assert seen and seen[0][0].startswith("https://www.google.com/maps/search/")
    assert seen[0][1] is False


def test_transient_foreground_lock_errors_never_poison_memory() -> None:
    """Transient Foreground Lock and lease-cancellation messages must not persist as ErrorLessons."""
    samples = [
        "Launch was requested, but the intended foreground window is not ready. Check existing windows before retrying.",
        "The intended window could not be brought to the foreground.",
        "Desktop input lease revoked.",
        "Desktop lease rejected (cancelled_before_accept).",
    ]
    for msg in samples:
        assert classify_tool_error_lesson("open_url", {"url": "https://google.com"}, msg, app_process="chrome.exe") is None
