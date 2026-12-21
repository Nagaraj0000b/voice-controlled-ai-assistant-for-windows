"""Regression coverage for independent cursor control and honest action receipts."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import threading
import queue
import ctypes
from ctypes import wintypes

import pytest

from app.computer_use_agent import ComputerUseAgent
from app.input_arbiter import InputArbiter, WM_KEYDOWN
from app.schemas import MonitorInfo
from app.uia_inspector import UIAutomationEngine


def test_independent_click_does_not_use_physical_cursor_during_user_input():
    ctrl = MagicMock()
    ctrl._abort_event = threading.Event()
    ctrl.independent_pointer_action.return_value = {
        "independent": True, "verified": True, "method": "uia_select", "pixel_x": 960, "pixel_y": 540,
    }
    arb = InputArbiter()
    arb.set_agent_active(True)
    arb.set_independent_mode(True)
    arb.process_key_event(msg=WM_KEYDOWN, vk_code=65, flags=0)
    monitor = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
    status, effect, result, _settle = ComputerUseAgent(ctrl)._execute_action(
        "click", {"x": 500, "y": 500}, monitor, threading.Event(), arbiter=arb,
    )
    assert (status, effect) == ("verified", "verified")
    assert result["independent"] is True
    ctrl.mouse_click.assert_not_called()
    ctrl.independent_pointer_action.assert_called_once_with(monitor, 960, 540, operation="click")


def test_uncertain_uia_effect_is_never_repeated_through_physical_cursor():
    ctrl = MagicMock()
    ctrl._abort_event = threading.Event()
    ctrl.independent_pointer_action.return_value = {"independent": True, "verified": False, "effect_unknown": True}
    mon = SimpleNamespace(index=1, left=-1920, top=0, width=1920, height=1080)
    status, effect, _, _ = ComputerUseAgent(ctrl)._execute_action("click", {"x": 500, "y": 500}, mon, None)
    assert (status, effect) == ("unverified", "unknown")
    ctrl.mouse_click.assert_not_called()


def test_unsupported_independent_action_defers_when_physical_user_is_busy():
    ctrl = MagicMock()
    ctrl._abort_event = threading.Event()
    ctrl.independent_pointer_action.return_value = None
    arb = InputArbiter()
    arb.set_agent_active(True)
    arb.process_key_event(msg=WM_KEYDOWN, vk_code=65, flags=0)
    mon = SimpleNamespace(index=1, left=0, top=0, width=1920, height=1080)
    status, effect, result, _ = ComputerUseAgent(ctrl)._execute_action(
        "click", {"x": 500, "y": 500}, mon, None, arbiter=arb,
    )
    assert (status, effect, result["status"]) == ("skipped_stale", "none", "physical_input_busy")
    ctrl.mouse_click.assert_not_called()


@pytest.mark.desktop
def test_native_uia_checkbox_and_edit_without_system_pointer_or_focus():
    """Operate real, disposable Win32 controls in a non-activating fixture window."""
    from app.win32_controller import Win32Controller, POINT, RECT
    from app.desktop_session import attach_thread_to_input_desktop

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                      ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                      wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    ready = queue.Queue()
    stopped = threading.Event()

    def fixture():
        attach_thread_to_input_desktop()
        # WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW, WS_POPUP | WS_CAPTION | WS_VISIBLE.
        hwnd = user32.CreateWindowExW(0x08000080, "STATIC", "Computer use test fixture", 0x90C00000,
                                     100, 160, 360, 170, None, None, None, None)
        if not hwnd:
            ready.put(None)
            return
        checkbox = user32.CreateWindowExW(0, "BUTTON", "Enable fixture option", 0x50000003,
                                         20, 20, 220, 30, hwnd, None, None, None)
        edit = user32.CreateWindowExW(0x200, "EDIT", "", 0x50810080,
                                     20, 65, 250, 30, hwnd, None, None, None)
        user32.SetWindowPos(hwnd, ctypes.c_void_p(-1), 100, 160, 360, 170, 0x0010 | 0x0040)
        ready.put((hwnd, checkbox, edit))
        msg = wintypes.MSG()
        try:
            while not stopped.is_set():
                if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                else:
                    stopped.wait(0.005)
        finally:
            user32.DestroyWindow(hwnd)

    thread = threading.Thread(target=fixture, daemon=True)
    thread.start()
    handles = ready.get(timeout=5)
    assert handles is not None
    fixture_hwnd, checkbox, edit = handles
    assert checkbox and edit
    controller = Win32Controller(uia_engine=UIAutomationEngine())
    controller.set_show_ghost_cursor(False)

    def point(hwnd):
        bounds = RECT()
        assert user32.GetWindowRect(hwnd, ctypes.byref(bounds))
        return ((bounds.left + bounds.right) // 2, (bounds.top + bounds.bottom) // 2)

    try:
        original = POINT()
        user32.GetCursorPos(ctypes.byref(original))
        foreground = user32.GetForegroundWindow()
        with patch("app.win32_controller.user32.SetCursorPos", side_effect=AssertionError("Host cursor input forbidden")) as cursor_input, \
             patch("app.win32_controller.user32.SendInput", side_effect=AssertionError("Host input forbidden")) as host_input:
            x, y = point(checkbox)
            monitor = controller._monitor_for_point(x, y)
            toggle = controller.independent_pointer_action(monitor, x, y, operation="click")
            assert toggle and toggle["independent"] and toggle["verified"]
            assert user32.SendMessageW(checkbox, 0x00F0, 0, 0) == 1  # BM_GETCHECK
            x, y = point(edit)
            value = controller.independent_pointer_action(monitor, x, y, operation="type", text="Independent fixture", replace=True)
            assert value and value["independent"] and value["verified"]
            cursor_input.assert_not_called()
            host_input.assert_not_called()
        buffer = ctypes.create_unicode_buffer(80)
        user32.SendMessageW(edit, 0x000D, 80, ctypes.addressof(buffer))  # WM_GETTEXT
        assert buffer.value == "Independent fixture"
        final = POINT()
        user32.GetCursorPos(ctypes.byref(final))
        # A real person may move the mouse or activate another app while the test
        # runs. The injection assertions establish independence in either case.
        assert (final.x, final.y) not in (point(checkbox), point(edit)) or (final.x, final.y) == (original.x, original.y)
        assert user32.GetForegroundWindow() != fixture_hwnd or foreground == fixture_hwnd
    finally:
        stopped.set()
        thread.join(timeout=3)
