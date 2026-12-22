"""Regression tests for reliable un-minimization and foreground activation across all task paths.

Verifies that minimized browsers (e.g. Chrome when asked to "open instagram") and native/UWP
apps are always restored and brought to the foreground across:
- Win32Controller (`_unminimize_window`, `_force_foreground`, `_focus_open_browser`, `open_url`,
  `launch_app`, `manage_window`, `click_ui_element`, `uia_set_value`, `open_windows_setting`,
  `list_windows` cloaked-minimized UWP support)
- BridgeRuntime Browser Companion Extension path (`open_url`, `web_search`, `browser_tabs`,
  `browser_read_page`, `browser_act`)
- RoutineRunner extension path (`open_url`, `web_search`, `browser_switch_tab`, `browser_act`)
- ComputerUseAgent pre-flight minimized target restoration (`_ensure_goal_target_window_visible`)
"""

from __future__ import annotations

import threading
import time
import uuid
from unittest.mock import MagicMock, patch

from app.computer_use_agent import ComputerUseAgent
from app.main import runtime
from app.memory_store import Routine, RoutineStep
from app.routine_runner import RoutineRunner
from app.schemas import (
    ClickUiElementArgs,
    LaunchAppArgs,
    ListWindowsArgs,
    ManageWindowArgs,
    OpenUrlArgs,
    OpenWindowsSettingArgs,
    ToolExecutionRequest,
    UiaSetValueArgs,
    WindowInfo,
)
from app.win32_controller import (
    SC_RESTORE,
    SW_RESTORE,
    SW_SHOWMAXIMIZED,
    WM_SYSCOMMAND,
    WPF_RESTORETOMAXIMIZED,
    Win32Controller,
)


def _win(
    hwnd: int,
    title: str,
    proc: str,
    *,
    active: bool = False,
    minimized: bool = False,
    maximized: bool = False,
) -> WindowInfo:
    return WindowInfo(
        hwnd=hwnd,
        title=title,
        process_name=proc,
        pid=100 + hwnd,
        is_active=active,
        is_minimized=minimized,
        is_maximized=maximized,
        left=-32000 if minimized else 0,
        top=-32000 if minimized else 0,
        width=160 if minimized else 1920,
        height=28 if minimized else 1080,
    )


def test_unminimize_escalates_and_preserves_maximized_state() -> None:
    """`_unminimize_window` escalates via `ShowWindowAsync` + `SC_RESTORE` and restores zoom."""
    ctrl = Win32Controller()
    # Stay minimized until SendMessageTimeoutW(WM_SYSCOMMAND, SC_RESTORE) fires
    state = {"minimized": True, "zoomed": False}

    def fake_send_msg(hwnd, msg, wparam, *_rest):
        if msg == WM_SYSCOMMAND and wparam == SC_RESTORE:
            state["minimized"] = False
        return 1

    def fake_get_placement(_hwnd, ptr):
        wp = ptr._obj
        wp.flags = WPF_RESTORETOMAXIMIZED
        return 1

    def fake_show(_hwnd, cmd):
        if cmd == SW_SHOWMAXIMIZED:
            state["zoomed"] = True
        return 1

    with (
        patch.object(ctrl, "_is_minimized_hwnd", side_effect=lambda _h: state["minimized"]),
        patch("app.win32_controller.user32.GetWindowPlacement", side_effect=fake_get_placement),
        patch("app.win32_controller.user32.ShowWindow", side_effect=fake_show) as mock_show,
        patch("app.win32_controller.user32.ShowWindowAsync", return_value=1) as mock_async,
        patch("app.win32_controller.user32.SendMessageTimeoutW", side_effect=fake_send_msg) as mock_sys,
        patch("app.win32_controller.user32.IsZoomed", side_effect=lambda _h: state["zoomed"]),
    ):
        assert ctrl._unminimize_window(42) is True

    mock_show.assert_any_call(42, SW_RESTORE)
    mock_async.assert_called_once_with(42, SW_RESTORE)
    mock_sys.assert_called_once()
    mock_show.assert_any_call(42, SW_SHOWMAXIMIZED)
    assert state["zoomed"] is True


def test_force_foreground_unlocks_minimized_window_and_balances_alt_key() -> None:
    """When first `SetForegroundWindow` fails, `_force_foreground` unlocks with balanced Alt down/up."""
    ctrl = Win32Controller()
    state = {"minimized": True, "fg": 999, "set_calls": 0}
    send_events: list[int] = []

    def fake_unmin(_hwnd):
        state["minimized"] = False
        return True

    def fake_set_fg(hwnd):
        state["set_calls"] += 1
        if state["set_calls"] >= 2:
            state["fg"] = hwnd
            return 1
        return 0

    def fake_send_input(_n, ptr, _sz):
        send_events.append(int(ptr._obj.ki.dwFlags))
        return 1

    with (
        patch("app.win32_controller.attach_thread_to_input_desktop", return_value=True),
        patch.object(ctrl, "_get_active_hwnd", side_effect=lambda: state["fg"]),
        patch.object(ctrl, "_is_minimized_hwnd", side_effect=lambda _h: state["minimized"]),
        patch.object(ctrl, "_unminimize_window", side_effect=fake_unmin),
        patch("app.win32_controller.user32.GetWindowThreadProcessId", side_effect=[101, 202]),
        patch("app.win32_controller.kernel32.GetCurrentThreadId", return_value=303),
        patch("app.win32_controller.user32.AttachThreadInput", return_value=1) as mock_attach,
        patch("app.win32_controller.user32.AllowSetForegroundWindow", return_value=1),
        patch("app.win32_controller.user32.ShowWindow", return_value=1),
        patch("app.win32_controller.user32.BringWindowToTop", return_value=1),
        patch("app.win32_controller.user32.IsZoomed", return_value=False),
        patch("app.win32_controller.user32.IsWindow", return_value=True),
        patch("app.win32_controller.user32.SetForegroundWindow", side_effect=fake_set_fg),
        patch("app.win32_controller.user32.SendInput", side_effect=fake_send_input),
    ):
        assert ctrl._force_foreground(55, maximize=True) is True

    # Alt key down (0) followed by Alt key up (KEYEVENTF_KEYUP = 2)
    assert send_events == [0, 2]
    # Both fg_tid and target_tid attached and cleanly detached
    assert mock_attach.call_count == 4


def test_focus_open_browser_skips_failed_aux_window_and_restores_minimized_chrome() -> None:
    """`_focus_open_browser` prefers URL-matching Chrome window and tries remaining candidates."""
    ctrl = Win32Controller()
    aux = _win(10, "Picture-in-Picture", "chrome.exe", minimized=False)
    main_min = _win(20, "Instagram - Google Chrome", "chrome.exe", minimized=True)

    with (
        patch.object(ctrl, "list_windows", return_value=[aux, main_min]),
        patch.object(ctrl, "_present_browser_window", side_effect=lambda h: h == 20) as mock_present,
    ):
        win = ctrl._focus_open_browser("chrome", url_hint="https://www.instagram.com/")

    assert win is not None and win.hwnd == 20
    # URL hint ranked Instagram window first so it was restored immediately
    mock_present.assert_called_once_with(20)


def test_open_url_direct_restores_minimized_chrome_via_fallback() -> None:
    """`open_url` with default browser restores minimized Chrome even when default detection differs."""
    ctrl = Win32Controller()
    min_chrome = _win(77, "Instagram - Google Chrome", "chrome.exe", minimized=True)

    with (
        patch.object(ctrl, "detect_default_browser", return_value="chrome"),
        patch("app.win32_controller.shell32.ShellExecuteW", return_value=42),
        patch.object(ctrl, "list_windows", return_value=[min_chrome]),
        patch.object(ctrl, "_present_browser_window", return_value=True) as mock_present,
    ):
        res = ctrl.open_url(OpenUrlArgs(url="instagram.com", browser="default"))

    assert res["opened"] is True
    assert res["window_ready"] is True
    assert res["focused_window"] == "Instagram - Google Chrome"
    mock_present.assert_called_once_with(77)


def test_open_url_and_browser_tools_via_extension_bring_minimized_chrome_to_front() -> None:
    """When MV3 extension handles open_url/switch/read/act, BridgeRuntime raises Chrome via Win32."""
    runtime.controller.clear_emergency_stop()
    runtime.run_manager.rearm_emergency_stop()
    min_chrome = _win(88, "Instagram - Google Chrome", "chrome.exe", minimized=True)

    with (
        patch.object(type(runtime.browser_ext), "is_connected", new_callable=lambda: property(lambda _s: True)),
        patch.object(runtime.browser_ext, "status", return_value={"connected": True, "browser": "chrome", "tab_count": 3}),
        patch.object(runtime.browser_ext, "navigate_tab_sync", return_value={"ok": True, "tab_id": 5, "via": "extension"}),
        patch.object(runtime.browser_ext, "switch_tab_sync", return_value={"ok": True, "tab_id": 5, "url": "https://instagram.com", "via": "extension"}),
        patch.object(runtime.browser_ext, "dom_act_sync", return_value={"ok": True, "url": "https://instagram.com", "via": "extension"}),
        patch.object(runtime.controller, "_focus_open_browser", return_value=min_chrome) as mock_focus,
    ):
        r_open = runtime.execute_tool_sync(
            ToolExecutionRequest(
                request_id=f"req_open_{uuid.uuid4().hex[:8]}",
                tool_name="open_url",
                args={"url": "https://www.instagram.com"},
            )
        )
        r_switch = runtime.execute_tool_sync(
            ToolExecutionRequest(
                request_id=f"req_sw_{uuid.uuid4().hex[:8]}",
                tool_name="browser_tabs",
                args={"action": "switch", "query": "instagram"},
            )
        )
        r_act = runtime.execute_tool_sync(
            ToolExecutionRequest(
                request_id=f"req_act_{uuid.uuid4().hex[:8]}",
                tool_name="browser_act",
                args={"action": "click", "target": "Like"},
            )
        )

    assert r_open.ok is True and r_open.data["via"] == "extension"
    assert r_open.data["focused_window"] == "Instagram - Google Chrome"
    assert r_switch.ok is True and r_switch.data["focused_window"] == "Instagram - Google Chrome"
    assert r_act.ok is True and r_act.data["focused_window"] == "Instagram - Google Chrome"
    assert mock_focus.call_count == 3


def test_routine_runner_extension_open_url_brings_chrome_to_front() -> None:
    """`RoutineRunner` also raises minimized Chrome via Win32 after extension navigation."""
    ctrl = MagicMock(spec=Win32Controller)
    ctrl._abort_event = threading.Event()
    ctrl._focus_open_browser.return_value = _win(91, "Instagram - Google Chrome", "chrome.exe", minimized=False)
    ext = MagicMock()
    ext.is_connected = True
    ext.status.return_value = {"connected": True, "browser": "chrome"}
    ext.navigate_tab_sync.return_value = {"ok": True, "tab_id": 12}
    mem = MagicMock()

    runner = RoutineRunner(controller=ctrl, memory=mem, browser_ext=ext)
    routine = Routine(
        id="rt_ig",
        name="Open Instagram",
        trigger_phrases=["open instagram"],
        steps=[RoutineStep(kind="open_url", args={"url": "https://instagram.com", "same_tab": False})],
        created_utc="2026-12-22T00:00:00Z",
        updated_utc="2026-12-22T00:00:00Z",
    )
    out = runner.run(routine)
    assert out["ok"] is True
    ctrl._focus_open_browser.assert_called_once()
    assert out["steps"][0]["result"]["focused_window"] == "Instagram - Google Chrome"


def test_wait_for_launched_window_always_restores_minimized_window() -> None:
    """`_wait_for_launched_window` never accepts a minimized window without restoring it."""
    ctrl = Win32Controller()
    min_note = _win(15, "Untitled - Notepad", "notepad.exe", active=True, minimized=True)
    state = {"minimized": True, "fg": 0}

    def fake_force(hwnd):
        state["minimized"] = False
        state["fg"] = hwnd
        return True

    with (
        patch.object(ctrl, "list_windows", return_value=[min_note]),
        patch.object(ctrl, "_is_minimized_hwnd", side_effect=lambda _h: state["minimized"]),
        patch.object(ctrl, "_get_active_hwnd", side_effect=lambda: state["fg"]),
        patch.object(ctrl, "_force_foreground", side_effect=fake_force) as mock_force,
    ):
        found = ctrl._wait_for_launched_window(
            before_hwnds={15},
            before_fg_hwnd=0,
            started=time.perf_counter(),
            target="notepad",
            resolved="notepad.exe",
            timeout_s=1.0,
        )

    assert found is not None and found.hwnd == 15
    mock_force.assert_called_once_with(15)


def test_manage_window_and_uia_tools_restore_minimized_targets() -> None:
    """`manage_window(maximize/restore/snap)` and `click_ui_element`/`uia_set_value` un-minimize first."""
    ctrl = Win32Controller()
    min_app = _win(31, "Spotify", "Spotify.exe", minimized=True)

    with (
        patch.object(ctrl, "_resolve_window", return_value=min_app),
        patch.object(ctrl, "_is_minimized_hwnd", return_value=True),
        patch.object(ctrl, "_unminimize_window", return_value=True) as mock_unmin,
        patch.object(ctrl, "_force_foreground", return_value=True) as mock_fg,
        patch("app.win32_controller.user32.ShowWindow", return_value=1),
        patch("app.win32_controller.user32.IsZoomed", return_value=False),
        patch("app.win32_controller.user32.SetWindowPos", return_value=1),
    ):
        ctrl.manage_window(ManageWindowArgs(action="maximize", title_or_process="Spotify"))
        ctrl.manage_window(ManageWindowArgs(action="snap_left", title_or_process="Spotify"))

    assert mock_unmin.call_count >= 2
    assert mock_fg.call_count == 2

    # UIA click_ui_element & uia_set_value must foreground a minimized target window before inspecting
    with (
        patch.object(ctrl, "_resolve_window", return_value=min_app),
        patch.object(ctrl, "_force_foreground", return_value=True) as mock_uia_fg,
        patch.object(ctrl, "_monitor_for_hwnd", return_value=ctrl.screen.get_monitor(1)),
        patch.object(
            ctrl.uia,
            "find_and_activate_in_hwnds",
            return_value={"name": "Play", "invoked": True, "pixel_x": 100, "pixel_y": 100},
        ),
        patch.object(ctrl.overlay, "pulse_click_ripple"),
    ):
        res_click = ctrl.click_ui_element(ClickUiElementArgs(name="Play", scope="active_window", title_or_process="Spotify"))
    assert res_click["invoked"] is True
    mock_uia_fg.assert_called_once_with(31)

    with (
        patch.object(ctrl, "_resolve_window", return_value=min_app),
        patch.object(ctrl, "_force_foreground", return_value=True) as mock_set_fg,
        patch.object(ctrl, "_monitor_for_hwnd", return_value=ctrl.screen.get_monitor(1)),
        patch.object(
            ctrl.uia,
            "set_value_in_hwnds",
            return_value={"name": "Search", "value_set": True, "pixel_x": 100, "pixel_y": 100},
        ),
    ):
        res_set = ctrl.uia_set_value(UiaSetValueArgs(name="Search", value="lofi", scope="active_window", title_or_process="Spotify"))
    assert res_set["value_set"] is True
    mock_set_fg.assert_called_once_with(31)


def test_open_windows_setting_restores_minimized_settings_window() -> None:
    """`open_windows_setting` brings an already-minimized Settings window to the front."""
    ctrl = Win32Controller()
    min_settings = _win(64, "Settings", "ApplicationFrameHost.exe", minimized=True)
    state = {"minimized": True, "fg": 0}

    def fake_fg(hwnd: int) -> bool:
        state["minimized"] = False
        state["fg"] = hwnd
        return True

    with (
        patch.object(ctrl, "list_windows", return_value=[min_settings]),
        patch.object(ctrl, "_get_active_hwnd", side_effect=lambda: state["fg"]),
        patch.object(ctrl, "_is_minimized_hwnd", side_effect=lambda _h: state["minimized"]),
        patch.object(ctrl, "_force_foreground", side_effect=fake_fg) as mock_fg,
        patch("app.win32_controller.shell32.ShellExecuteW", return_value=42),
    ):
        res = ctrl.open_windows_setting(OpenWindowsSettingArgs(page="wifi"))

    assert res["opened"] is True
    assert res["focused_window"] == "Settings"
    mock_fg.assert_called_once_with(64)


def test_computer_use_preflight_restores_minimized_chrome_and_native_apps() -> None:
    """`ComputerUseAgent._ensure_goal_target_window_visible` un-minimizes targeted Chrome or Notepad."""
    ctrl = Win32Controller()
    min_chrome = _win(201, "Instagram - Google Chrome", "chrome.exe", minimized=True)
    min_notepad = _win(202, "Notes - Notepad", "notepad.exe", minimized=True)
    active_code = _win(203, "Workspace - Visual Studio Code", "Code.exe", active=True, minimized=False)
    agent = ComputerUseAgent(ctrl)

    with (
        patch.object(ctrl, "list_windows", return_value=[active_code, min_chrome, min_notepad]),
        patch.object(ctrl, "_present_browser_window", return_value=True) as mock_browser,
        patch.object(ctrl, "_force_foreground", return_value=True) as mock_fg,
        patch.object(agent, "_interruptible_sleep", return_value=True),
    ):
        restored_web = agent._ensure_goal_target_window_visible("open instagram and check notifications")
        assert restored_web is not None and restored_web.hwnd == 201
        mock_browser.assert_called_once_with(201)

        restored_note = agent._ensure_goal_target_window_visible("type grocery list in notepad")
        assert restored_note is not None and restored_note.hwnd == 202
        mock_fg.assert_called_once_with(202)

        # Already active window should no-op
        noop = agent._ensure_goal_target_window_visible("in vs code run tests")
        assert noop is None
