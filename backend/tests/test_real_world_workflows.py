from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import time

from PIL import Image

from app.browser_agent import BrowserResearchFinding, research_requirements, verified_research_finding
from app.effect_broker import reduce_direct_tool_result
from app.main import BridgeRuntime
from app.schemas import DrawInCanvasArgs, KeyboardTypeArgs, MonitorInfo, WindowInfo
from app.screen_overlay import OverlayShape, ScreenOverlayService
from app.win32_controller import Win32Controller


def window(hwnd, title, process, active=False):
    return WindowInfo(hwnd=hwnd, title=title, process_name=process, pid=3, is_active=active,
                      is_minimized=False, is_maximized=False, left=10, top=10, width=600, height=400)


def test_launch_wait_rejects_unrelated_new_window_and_selects_actual_app():
    ctrl = Win32Controller()
    unrelated = window(11, "Other application", "other.exe", True)
    expected = window(12, "Untitled - Notepad", "Notepad.exe", True)
    ctrl.list_windows = MagicMock(side_effect=[[unrelated], [unrelated, expected]])
    ctrl._get_active_hwnd = MagicMock(return_value=12)
    ctrl._force_foreground = MagicMock(return_value=True)
    result = ctrl._wait_for_launched_window(set(), 1, time.perf_counter(), target="notepad", resolved="notepad.exe")
    assert result.hwnd == expected.hwnd
    ctrl._force_foreground.assert_not_called()
    assert not reduce_direct_tool_result("launch_app", {"launched": True, "window_ready": False})[0]
    assert ctrl._launch_window_matches(window(3, "Calculator", "CalculatorApp.exe"), "calc", "calc.exe")


def test_targeted_text_is_only_complete_after_readback():
    ctrl = Win32Controller()
    target = window(12, "Untitled - Notepad", "notepad.exe", True)
    ctrl._resolve_window = MagicMock(return_value=target)
    ctrl.list_windows = MagicMock(return_value=[target])
    ctrl._get_active_hwnd = MagicMock(return_value=12)
    ctrl._get_window_title = MagicMock(return_value=target.title)
    ctrl._get_process_name = MagicMock(return_value="notepad.exe")
    ctrl.uia.read_focused_text = MagicMock(return_value="A test poem\r\nSecond line")
    with patch("app.win32_controller.user32.SendInput", return_value=40):
        result = ctrl.keyboard_type(KeyboardTypeArgs(text="A test poem\nSecond line", target_window="notepad"))
    assert result["verified"] is True
    ctrl.uia.read_focused_text.return_value = "unrelated"
    with patch("app.win32_controller.user32.SendInput", return_value=40):
        result = ctrl.keyboard_type(KeyboardTypeArgs(text="A test poem", target_window="notepad"))
    assert result["ok"] is False and result["status"] == "unverified"


def test_calculator_uses_deterministic_keys_and_verifies_result():
    ctrl = Win32Controller()
    ctrl.launch_app = MagicMock(return_value={"window_ready": True, "window": {"hwnd": 17}})
    ctrl._get_active_hwnd = MagicMock(return_value=17)
    ctrl.uia.read_named_control = MagicMock(return_value="Display is 17,945")
    with patch("app.win32_controller.user32.SendInput", return_value=2) as send:
        result = ctrl.calculator_compute("485 × 37")
    assert result["status"] == "verified" and result["result"] == "17945"
    assert send.call_count == 8


def test_paint_document_is_saved_and_opened_in_paint(tmp_path, monkeypatch):
    runtime = BridgeRuntime.__new__(BridgeRuntime)
    runtime.controller = MagicMock()
    runtime.controller.launch_app.return_value = {"window_ready": True, "window": {"hwnd": 7}}
    monkeypatch.setattr("app.main.default_appdata_dir", lambda: tmp_path)
    monkeypatch.setattr("app.main.render_plan_to_image", lambda *_a, **_kw: Image.new("RGB", (320, 240), "red"))
    result = runtime._open_rendered_paint_document(SimpleNamespace(subject="House", shapes=[1]), DrawInCanvasArgs(subject="House"), {})
    assert result["status"] == "verified"
    with Image.open(result["artwork_path"]) as actual:
        assert actual.getpixel((10, 10)) == (255, 0, 0)
    launch = runtime.controller.launch_app.call_args.args[0]
    assert launch.target == "paint" and launch.args == [result["artwork_path"]]
    runtime.controller.keyboard_hotkey.assert_not_called()


def test_overlay_coalesces_and_clears_only_transient_feedback():
    overlay = ScreenOverlayService()
    overlay._hwnd = 1
    overlay._ensure_started = MagicMock()
    monitor = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
    with patch("app.screen_overlay.user32.PostMessageW", return_value=True) as post:
        for _ in range(12):
            overlay.set_agent_cursor(monitor, 100, 200)
        assert post.call_count == 1
        annotation = OverlayShape(kind="ripple", color=(1, 2, 3), expires_at=time.monotonic()+10)
        persistent = OverlayShape(kind="highlight_box", color=(1, 2, 3), expires_at=None)
        overlay._shapes.extend([annotation, persistent])
        overlay.clear_agent_cursor()
        assert overlay._agent_cursor is None and overlay._shapes == [persistent]


def test_research_needs_requested_count_and_actual_in_budget_source():
    count, budget = research_requirements("Find three laptops online under ₹60,000 and compare them")
    assert (count, budget) == (3, 60000)
    quote = "Fixture Laptop 16GB RAM ₹59,990"
    item = BrowserResearchFinding(name="Fixture Laptop", details="16GB RAM", quote=quote, price=59990)
    assert verified_research_finding(item, page_text=quote, url="https://example.test/item", budget=budget)
    assert not verified_research_finding(item, page_text=quote, url="https://www.google.com/search?q=laptops", budget=budget)
    assert not verified_research_finding(item, page_text="Fixture Laptop ₹79,990", url="https://example.test/item", budget=budget)


def test_launch_window_matches_calculator_plus_uwp_and_rejects_browser_tab():
    ctrl = Win32Controller()
    assert ctrl._launch_window_matches(window(1, "Calculator +", "ApplicationFrameHost.exe"), "calculator", "calc.exe")
    assert not ctrl._launch_window_matches(window(2, "Calculator + - Google Chrome", "chrome.exe"), "calculator", "calc.exe")


def test_targeted_text_falls_back_to_window_editor_only_when_focused_is_none():
    ctrl = Win32Controller()
    target = window(12, "Untitled - Notepad", "notepad.exe", True)
    ctrl._resolve_window = MagicMock(return_value=target)
    ctrl.list_windows = MagicMock(return_value=[target])
    ctrl._get_active_hwnd = MagicMock(return_value=12)
    ctrl._get_window_title = MagicMock(return_value=target.title)
    ctrl._get_process_name = MagicMock(return_value="notepad.exe")
    ctrl.uia.read_focused_text = MagicMock(return_value=None)
    ctrl.uia.read_window_editor_text = MagicMock(return_value="Line one\r\nLine two")
    with patch("app.win32_controller.user32.SendInput", return_value=36):
        result = ctrl.keyboard_type(KeyboardTypeArgs(text="Line one\nLine two", target_window="notepad"))
    assert result["verified"] is True
    ctrl.uia.read_window_editor_text.assert_called()

    ctrl.uia.read_window_editor_text.reset_mock()
    ctrl.uia.read_focused_text = MagicMock(return_value="unrelated")
    with patch("app.win32_controller.user32.SendInput", return_value=36):
        result2 = ctrl.keyboard_type(KeyboardTypeArgs(text="Line one", target_window="notepad"))
    assert result2["ok"] is False and result2["status"] == "unverified"
    ctrl.uia.read_window_editor_text.assert_not_called()


def test_calculator_falls_back_to_window_text_values_when_results_id_missing():
    ctrl = Win32Controller()
    ctrl.launch_app = MagicMock(return_value={"window_ready": True, "window": {"hwnd": 17, "title": "Calculator +"}})
    ctrl._get_active_hwnd = MagicMock(return_value=17)
    ctrl.uia.read_named_control = MagicMock(return_value=None)
    ctrl.uia.read_window_text_values = MagicMock(return_value=["485 × 37", "17,945"])
    with patch("app.win32_controller.user32.SendInput", return_value=2) as send:
        result = ctrl.calculator_compute("485 * 37")
    assert result["status"] == "verified" and result["result"] == "17945"
    assert send.call_count == 8
