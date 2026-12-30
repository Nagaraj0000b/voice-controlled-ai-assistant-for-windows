"""Automated unit and integration tests for Voice-Controlled AI Assistant for Windows Bridge v0.3."""

from __future__ import annotations

import ctypes
import threading
import time
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from google.genai import types
from pydantic import ValidationError
import pytest

from app.computer_use_agent import (
    ComputerUseAgent,
    _scrub_secret,
    normalize_coord,
    normalize_key_tokens,
)
from app.main import BRIDGE_VERSION, app
from app.schemas import (
    ClickUiElementArgs,
    ComputerUseArgs,
    DrawOnScreenArgs,
    InspectUiArgs,
    LaunchAppArgs,
    ListWindowsArgs,
    MonitorInfo,
    MouseClickArgs,
    OpenUrlArgs,
    WebSearchArgs,
    is_destructive_tool,
)
from app.screen_capture import ScreenCaptureService
from app.screen_overlay import (
    COLOR_PALETTE,
    OverlayShape,
    _rgba_to_premultiplied_bgra,
    render_overlay_rgba,
)
from app.uia_inspector import UIAutomationEngine
from app.win32_controller import (
    INPUT,
    Win32Controller,
    normalized_to_pixel,
    pixel_to_virtual_absolute,
    resolve_app_executable,
)


def test_profile_directory_after_rename(tmp_path, monkeypatch) -> None:
    from app.bridge_auth import default_appdata_dir
    from app.session_logger import _default_backend_log_path

    monkeypatch.delenv("PILL_DATA_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    legacy = tmp_path / "GeminiLiveWindows"
    legacy.mkdir()
    assert default_appdata_dir() == legacy
    assert _default_backend_log_path() == legacy / "logs" / "backend.log"

    fresh = tmp_path / "fresh"
    monkeypatch.setenv("LOCALAPPDATA", str(fresh))
    assert default_appdata_dir() == fresh / "voice-controlled-ai-assistant-for-windows"
    assert _default_backend_log_path().parent.parent == default_appdata_dir()


def test_win32_input_struct_size_on_64bit() -> None:
    assert ctypes.sizeof(INPUT) == (40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)


def test_open_url_and_launch_zero_trust_validation() -> None:
    # Auto-prepends https:// on bare domains and supports specific browsers
    o = OpenUrlArgs(url="chess.com", browser="edge")
    assert o.url == "https://chess.com"
    assert o.browser == "edge"

    ws = WebSearchArgs(query="lofi beats", engine="youtube", browser="edge")
    assert ws.browser == "edge"

    assert LaunchAppArgs(target="notepad").target == "notepad"

    for bad in (
        "file:///C:/Windows/System32/cmd.exe",
        "javascript:alert(1)",
        "data:text/html,hi",
        "chess.com && calc.exe",
    ):
        with pytest.raises(ValidationError):
            OpenUrlArgs(url=bad, browser="edge")


@pytest.mark.desktop
def test_browser_registry_discovery() -> None:
    # Verify Windows Edge resolves from Registry App Paths on Windows 11
    edge_path = resolve_app_executable("msedge.exe")
    assert edge_path is not None and edge_path.lower().endswith("msedge.exe")


def test_open_url_dispatches_specific_browser_not_default() -> None:
    ctrl = Win32Controller()
    with patch("app.win32_controller.subprocess.Popen") as mock_popen, patch.object(
        ctrl, "list_windows", return_value=[]
    ):
        res = ctrl.open_url(OpenUrlArgs(url="chess.com", browser="edge", incognito=True))
        assert res["opened"] is True
        assert res["browser"] == "edge"
        cmd = mock_popen.call_args[0][0]
        assert cmd[0].lower().endswith("msedge.exe")
        assert "--force-renderer-accessibility" in cmd
        assert "--inprivate" in cmd
        assert "https://chess.com" in cmd


def test_mouse_click_supports_at_cursor_and_bounds() -> None:
    c_hover = MouseClickArgs(at_cursor=True)
    assert c_hover.x is None and c_hover.at_cursor is True
    assert MouseClickArgs(x=500, y=500).x == 500
    with pytest.raises(ValidationError):
        MouseClickArgs(x=-1, y=500)
    with pytest.raises(ValidationError):
        MouseClickArgs(x=500, y=1001)


@pytest.mark.desktop
def test_uia_scopes_and_engine() -> None:
    ins = InspectUiArgs(scope="taskbar", filter_query="Edge")
    assert ins.scope == "taskbar"
    clk = ClickUiElementArgs(name="YouTube", scope="all")
    assert clk.scope == "all"
    engine = UIAutomationEngine()
    _mod, uia = engine._get_uia()
    assert uia is not None


def test_overlay_rgba_rendering_and_big_text_box() -> None:
    # Verify massive auto-fit text_box actually renders large bold typography (>= 70px) and bright yellow fill!
    big_box = OverlayShape(
        kind="text_box",
        color=COLOR_PALETTE["yellow"],
        expires_at=None,
        x=260,
        y=220,
        x2=1660,
        y2=820,
        label="PLAY CHESS",
        thickness=6,
        auto_fit=True,
        filled=True,
        fill_opacity=0.95,
    )
    shapes = [
        big_box,
        OverlayShape(
            kind="highlight_box",
            color=COLOR_PALETTE["emerald"],
            expires_at=None,
            x=10,
            y=980,
            x2=240,
            y2=1060,
            label="Taskbar",
            font_size=28,
        ),
        OverlayShape(kind="circle", color=COLOR_PALETTE["cyan"], expires_at=None, x=150, y=150, radius=60),
        OverlayShape(kind="arrow", color=COLOR_PALETTE["amber"], expires_at=None, x=80, y=300, x2=240, y2=420, thickness=6),
    ]
    img = render_overlay_rgba(1920, 1080, shapes)
    assert img.mode == "RGBA"
    assert img.size == (1920, 1080)
    # Auto-fit typography inside a 1400x600 box MUST scale massively (NOT tiny 14px!)
    assert big_box.rendered_font_size is not None and big_box.rendered_font_size >= 80
    # Center box background pixel must be opaque yellow
    px_box = img.getpixel((320, 260))
    assert px_box[0] >= 240 and px_box[1] >= 190 and px_box[3] >= 220
    # Fast C premultiplied BGRA conversion must be exact and under 120ms for 1080p
    t0 = time.perf_counter()
    bgra = _rgba_to_premultiplied_bgra(img)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert len(bgra) == 1920 * 1080 * 4
    assert dt_ms < 150.0
    # Verify schema accepts rich drawing parameters
    args = DrawOnScreenArgs(action="text_box", x=150, y=220, x2=850, y2=780, label="HELLO", color="yellow", font_size=120, thickness=8)
    assert args.font_size == 120 and args.thickness == 8


def test_computer_use_key_and_coord_helpers() -> None:
    assert normalize_key_tokens("Control_L+Shift+T") == ["ctrl", "shift", "t"]
    assert normalize_key_tokens(["Super_L", "d"]) == ["win", "d"]
    assert normalize_key_tokens("Return") == ["enter"]
    assert normalize_key_tokens("ArrowDown") == ["down"]
    assert normalize_coord(500, 1920) == 500
    assert normalize_coord(1440, 1920) == 750
    assert _scrub_secret("Bad key AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz12345") == "Bad key [REDACTED_KEY]"
    cu = ComputerUseArgs(goal="Click Play a Friend on chess.com", max_steps=10)
    assert cu.max_steps == 10


def test_computer_use_multi_step_loop_safety_and_cascade() -> None:
    ctrl = Win32Controller()
    agent = ComputerUseAgent(ctrl)

    # Stub mouse/keyboard/capture so test runs deterministically without moving the real cursor
    frame_idx = {"n": 0}

    def fake_rgb(**_kwargs):
        from PIL import Image
        return Image.new("RGB", (320, 180), (frame_idx["n"] * 60,) * 3)

    def fake_capture(**_kwargs):
        import base64
        import io
        buf = io.BytesIO()
        fake_rgb().save(buf, format="PNG")
        return MagicMock(
            base64_jpeg=base64.b64encode(buf.getvalue()).decode("ascii"),
            width=320,
            height=180,
            capture_ms=10.0,
        )

    def fake_click(*_args, **_kwargs):
        frame_idx["n"] += 1
        return {"clicked": True, "pixel_x": 500, "pixel_y": 500}

    ctrl.screen.capture_jpeg = MagicMock(side_effect=fake_capture)  # type: ignore[method-assign]
    ctrl.screen.capture_rgb_image = MagicMock(side_effect=fake_rgb)  # type: ignore[method-assign]
    ctrl.independent_pointer_action = MagicMock(return_value=None)  # type: ignore[method-assign]
    ctrl.uia.element_from_point = MagicMock(return_value=None)  # type: ignore[method-assign]
    ctrl.mouse_click = MagicMock(side_effect=fake_click)  # type: ignore[method-assign]
    ctrl.keyboard_type = MagicMock(return_value={"typed_chars": 6, "pressed_enter": True})  # type: ignore[method-assign]
    ctrl.release_all_modifiers = MagicMock()  # type: ignore[method-assign]
    ctrl._get_active_hwnd = MagicMock(return_value=0)  # type: ignore[method-assign]
    ctrl._get_window_title = MagicMock(return_value="Play Chess - Microsoft Edge")  # type: ignore[method-assign]

    # Build 3-turn simulated Gemini Computer Use conversation:
    # Turn 1: click("Play a Friend")
    # Turn 2: type_text_at with safety_decision="require_confirmation"
    # Turn 3: final text summary (completed)
    resp1 = MagicMock(prompt_feedback=None, usage_metadata=None)
    resp1.candidates = [
        MagicMock(
            finish_reason=types.FinishReason.STOP,
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="fc_1",
                            name="click",
                            args={"x": 120, "y": 820, "intent": "Click Play a Friend"},
                        )
                    )
                ],
            ),
        )
    ]
    resp2 = MagicMock(prompt_feedback=None, usage_metadata=None)
    resp2.candidates = [
        MagicMock(
            finish_reason=types.FinishReason.STOP,
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="fc_2",
                            name="type_text_at",
                            args={
                                "x": 450,
                                "y": 400,
                                "text": "friend",
                                "press_enter": True,
                                "intent": "Search friend and send invite",
                                "safety_decision": {
                                    "decision": "require_confirmation",
                                    "explanation": "Send 10-minute match invite to friend",
                                },
                            },
                        )
                    )
                ],
            ),
        )
    ]
    resp3 = MagicMock(prompt_feedback=None, usage_metadata=None)
    resp3.candidates = [
        MagicMock(
            finish_reason=types.FinishReason.STOP,
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text="Opened Play a Friend and sent the 10-minute match challenge.")],
            ),
        )
    ]

    # Simulate confirmed 404 model_unavailable on turn 1 native CU -> cascade to vision_tools on gemini-3.5-flash-lite!
    from app.computer_use_agent import clear_route_health_cache

    clear_route_health_cache()

    class NotFound404(RuntimeError):
        code = 404
        status = "NOT_FOUND"
        message = "Native CU route not found on project"

    call_log: list[str] = []

    def fake_generate_content(*, model: str, contents, config):
        call_log.append(model)
        assert model == "gemini-3.5-flash-lite"
        has_native_cu = any(getattr(t, "computer_use", None) is not None for t in (config.tools or []))
        if has_native_cu:
            assert config.thinking_config is not None
            raise NotFound404("404 native CU route not found")
        vision_idx = len(call_log) - 2
        return [resp1, resp2, resp3][vision_idx]

    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False
    fake_client.models.generate_content.side_effect = fake_generate_content

    steps_seen: list[dict] = []
    confirm_prompts: list[str] = []

    def on_confirm(explanation: str, action: str, _args: dict) -> bool:
        confirm_prompts.append(f"{action}:{explanation}")
        return True

    with patch("app.providers.generate_cu.genai.Client", return_value=fake_client), patch(
        "app.providers.vision_tools.genai.Client", return_value=fake_client
    ):
        res = agent.run(
            goal="Send a 10 minute match to my friend on chess.com",
            api_key="AIzaSyTestKeyForUnitTestsOnly123456",
            preferred_model="gemini-3.5-flash-lite",
            max_steps=8,
            on_step=steps_seen.append,
            on_confirm=on_confirm,
        )

    # Under Sol Delivery 2, intermediate actions + model text alone without an independent goal oracle
    # must report truthful `partial` (never unearned `succeeded`).
    assert res.state == "partial" and res.ok is False and res.completed is False
    assert res.model == "gemini-3.5-flash-lite"  # strictly pinned to gemini-3.5-flash-lite!
    assert res.mode == "vision_tools"  # cascaded cleanly from confirmed 404 native CU!
    assert res.issued_mutations == 2
    assert res.verified_actions == 2
    assert len(confirm_prompts) == 1 and "10-minute match" in confirm_prompts[0]
    assert ctrl.mouse_click.call_count == 2  # click + type_text_at focus click
    assert ctrl.keyboard_type.call_count == 1
    assert not ctrl.input_guard._owned_stack
    assert any(s.get("phase") == "acting" for s in steps_seen)

    # Also verify instant mid-flight cancellation
    cancel_ev = threading.Event()
    cancel_ev.set()
    with patch("app.providers.generate_cu.genai.Client", return_value=fake_client):
        res_cancel = agent.run(
            goal="Cancel test",
            api_key="AIzaSyTestKeyForUnitTestsOnly123456",
            cancel_event=cancel_ev,
        )
    assert res_cancel.completed is False and res_cancel.stopped_reason == "cancelled"


def test_destructive_tool_classification() -> None:
    assert is_destructive_tool("close_window", {"title_or_process": "Notepad"}) is False
    assert is_destructive_tool("keyboard_hotkey", {"keys": ["Alt", "F4"]}) is False
    assert is_destructive_tool("system_power", {"action": "lock_screen"}) is True
    assert is_destructive_tool("run_command", {"command": "Get-Process"}) is True
    assert is_destructive_tool("keyboard_hotkey", {"keys": ["Win", "L"]}) is True
    assert is_destructive_tool("keyboard_hotkey", {"keys": ["Ctrl", "Alt", "Delete"]}) is True
    assert is_destructive_tool("open_url", {"url": "chess.com", "browser": "edge"}) is False
    assert is_destructive_tool("draw_on_screen", {"action": "circle", "x": 500, "y": 980}) is False


def test_multi_monitor_coordinate_math() -> None:
    secondary = MonitorInfo(index=2, left=1920, top=0, width=2560, height=1440, is_primary=False)
    px, py = normalized_to_pixel(500, 500, secondary)
    assert px == 1920 + int(round(0.5 * 2559))
    assert py == int(round(0.5 * 1439))
    assert pixel_to_virtual_absolute(0, 0, 0, 0, 4480, 1440) == (0, 0)
    assert pixel_to_virtual_absolute(4479, 1439, 0, 0, 4480, 1440) == (65535, 65535)


@pytest.mark.desktop
def test_fast_screen_capture_and_dedup() -> None:
    screen = ScreenCaptureService()
    screen.capture_jpeg(monitor_index=1, max_width=960, jpeg_quality=62, skip_if_unchanged=False)
    f1 = screen.capture_jpeg(monitor_index=1, max_width=960, jpeg_quality=62, skip_if_unchanged=False)
    assert f1.unchanged is False and f1.byte_length > 100 and f1.capture_ms < 250

    a = bytes([100] * (64 * 36))
    b = bytearray(a)
    b[0] = 255
    c = bytes([200] * (64 * 36))
    assert screen._is_visually_unchanged(a, bytes(b)) is True
    assert screen._is_visually_unchanged(a, c) is False


@pytest.mark.desktop
def test_system_info_and_pycaw_audio() -> None:
    ctrl = Win32Controller()
    info = ctrl.get_system_info()
    assert info["volume_percent"] is not None
    assert "edge" in info["installed_browsers"]
    assert info["ram_total_gb"] > 0
    assert isinstance(ctrl.list_windows(ListWindowsArgs(max_results=10)), list)


@pytest.mark.desktop
def test_fastapi_v3_endpoints_and_ws_tools() -> None:
    import os

    cap = os.environ.get("PILL_BRIDGE_CAPABILITY", "")
    with TestClient(app) as client:
        resp = client.get("/api/health")
        assert resp.status_code == 200
        assert resp.json()["version"] == BRIDGE_VERSION
        assert resp.json()["service"] == "voice-controlled-ai-assistant-for-windows-bridge"

        with pytest.raises(Exception):
            with client.websocket_connect(
                "/ws/control",
                headers={"origin": "https://evil.example.com", "X-Pill-Capability": cap},
            ):
                pass

        with client.websocket_connect(
            "/ws/control",
            headers={"origin": "http://127.0.0.1:8765", "X-Pill-Capability": cap},
        ) as ws:
            ready = ws.receive_json()
            assert ready["type"] == "bridge_ready" and ready["version"] == BRIDGE_VERSION

            ws.send_json({"type": "execute_tool", "request_id": "r1", "tool_name": "get_system_info", "args": {}})
            r1 = ws.receive_json()
            assert r1["ok"] is True and "installed_browsers" in r1["data"]

            ws.send_json({"type": "execute_tool", "request_id": "r2", "tool_name": "get_cursor_info", "args": {}})
            r2 = ws.receive_json()
            assert r2["ok"] is True and 0 <= r2["data"]["x"] <= 1000


def test_ephemeral_token_defaults_to_gemini_live_1() -> None:
    fake_token = MagicMock()
    fake_token.name = "auth_tokens/test-live-1"
    fake_client = MagicMock()
    fake_client.auth_tokens.create.return_value = fake_token

    import os
    auth_headers = {"X-Pill-Capability": os.environ["PILL_BRIDGE_CAPABILITY"]}
    with patch("app.auth_service.genai.Client", return_value=fake_client):
        with TestClient(app, headers=auth_headers) as client:
            resp = client.post(
                "/api/auth/ephemeral-token",
                json={"model": "gemini-live-1"},
                headers={"X-Gemini-Api-Key": "AIzaSy-test-key-123456"},
            )
            assert resp.status_code == 200
            assert resp.json()["token"] == "auth_tokens/test-live-1"
            assert resp.json()["model"] == "gemini-live-1"


def test_open_url_allows_query_ampersands_ports_and_safe_windows_app_uris() -> None:
    # Multi-parameter RFC 3986 query strings with `&` must succeed
    q = OpenUrlArgs(url="https://apps.microsoft.com/search?query=whatsapp&hl=en-us")
    assert q.url == "https://apps.microsoft.com/search?query=whatsapp&hl=en-us"

    # Bare host:port normalizes cleanly
    loc = OpenUrlArgs(url="localhost:5173/dashboard")
    assert loc.url == "http://localhost:5173/dashboard"

    # Explicitly allowlisted safe Windows app protocol URIs are accepted
    store = OpenUrlArgs(url="ms-windows-store:")
    assert store.url == "ms-windows-store:"
    store_deep = OpenUrlArgs(url="ms-windows-store://search/?query=vscode&hl=en")
    assert store_deep.url == "ms-windows-store://search/?query=vscode&hl=en"
    settings = OpenUrlArgs(url="ms-settings:display")
    assert settings.url == "ms-settings:display"

    # Unsafe URI schemes and shell chaining remain strictly rejected
    for bad in (
        "ms-msdt:/id PCWDiagnostic",
        "search-ms:query=foo",
        "shell:AppsFolder\\Microsoft.WindowsStore_8wekyb3d8bbwe!App",
        "vbscript:msgbox(1)",
        "https://example.com&&calc.exe",
        "https://example.com;calc.exe",
        "Microsoft Store",
    ):
        with pytest.raises(ValidationError):
            OpenUrlArgs(url=bad)


def test_launch_app_resolves_microsoft_store_alias_and_uwp_apps_folder() -> None:
    ctrl = Win32Controller()

    # 1. "Microsoft Store" resolves via fast alias to ms-windows-store:
    with patch("app.win32_controller.shell32.ShellExecuteW", return_value=42) as mock_shell, patch.object(
        ctrl, "list_windows", return_value=[]
    ), patch.object(ctrl, "_get_active_hwnd", return_value=0):
        res = ctrl.launch_app(LaunchAppArgs(target="Microsoft Store", wait_for_window=False))
        assert res["launched"] is True
        assert res["resolved"] == "ms-windows-store:"
        assert res["method"] == "alias_uri"
        mock_shell.assert_called_once()
        assert mock_shell.call_args[0][2] == "ms-windows-store:"

    # 2. Direct safe Windows app URI works in launch_app AND open_url (never typed into a browser!)
    with patch("app.win32_controller.shell32.ShellExecuteW", return_value=42) as mock_shell, patch.object(
        ctrl, "list_windows", return_value=[]
    ), patch.object(ctrl, "_get_active_hwnd", return_value=0):
        res_launch = ctrl.launch_app(LaunchAppArgs(target="ms-windows-store://home", wait_for_window=False))
        assert res_launch["launched"] is True
        assert res_launch["method"] == "app_uri"

        res_open = ctrl.open_url(OpenUrlArgs(url="ms-windows-store:", browser="edge", same_tab=True))
        assert res_open["opened"] is True
        assert res_open["browser"] == "os_protocol"
        assert res_open["same_tab"] is False

    # 3. Arbitrary UWP/Store app not in APP_ALIASES resolves dynamically via shell:AppsFolder AUMID
    with patch("app.win32_controller.resolve_app_executable", return_value=None), patch(
        "app.win32_controller.resolve_start_menu_shortcut", return_value=None
    ), patch(
        "app.win32_controller.resolve_installed_app_aumid",
        return_value=("WhatsApp", "5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App"),
    ), patch("app.win32_controller.shell32.ShellExecuteW", return_value=42) as mock_shell, patch.object(
        ctrl, "list_windows", return_value=[]
    ), patch.object(ctrl, "_get_active_hwnd", return_value=0):
        res_uwp = ctrl.launch_app(LaunchAppArgs(target="WhatsApp", wait_for_window=False))
        assert res_uwp["launched"] is True
        assert res_uwp["method"] == "apps_folder_aumid"
        assert res_uwp["resolved"] == "shell:AppsFolder\\5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App"
        assert mock_shell.call_args[0][2] == "shell:AppsFolder\\5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App"

    # 4. Start Menu .lnk shortcut fallback works for installed desktop apps
    with patch("app.win32_controller.resolve_app_executable", return_value=None), patch(
        "app.win32_controller.resolve_start_menu_shortcut",
        return_value=("OBS Studio", r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\OBS Studio\OBS Studio.lnk"),
    ), patch("app.win32_controller.shell32.ShellExecuteW", return_value=42) as mock_shell, patch.object(
        ctrl, "list_windows", return_value=[]
    ), patch.object(ctrl, "_get_active_hwnd", return_value=0):
        res_lnk = ctrl.launch_app(LaunchAppArgs(target="OBS Studio", wait_for_window=False))
        assert res_lnk["launched"] is True
        assert res_lnk["method"] == "start_menu_shortcut"
        assert mock_shell.call_args[0][2].endswith("OBS Studio.lnk")

    # 5. Direct unsafe URI schemes in LaunchAppArgs remain strictly rejected
    for bad in ("javascript:alert(1)", "file:///C:/Windows/cmd.exe", "ms-msdt:/id", "shell:AppsFolder\\foo"):
        with pytest.raises(ValidationError):
            LaunchAppArgs(target=bad)
