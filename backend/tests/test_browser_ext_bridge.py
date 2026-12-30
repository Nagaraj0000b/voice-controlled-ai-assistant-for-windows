"""Tests for v1.1.0 MV3 Browser Companion Extension bridge (auth, RPC, Privacy Shield, fallback)."""

from __future__ import annotations

import threading
import time
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
import pytest

from app.browser_ext_bridge import BrowserExtensionBridge
from app.main import app, runtime
from app.privacy_shield import PrivacyShield


def test_browser_ext_token_auth_and_privacy_blocking(tmp_path) -> None:
    """Pairing tokens validate in constant time and Privacy Shield blocks forbidden URLs."""
    shield = PrivacyShield()
    bridge = BrowserExtensionBridge(privacy_shield=shield, token_path=tmp_path / "ext_token.dpapi")
    tok = bridge.get_pairing_token()
    assert len(tok) >= 24
    assert bridge.verify_token(tok) is True
    assert bridge.verify_token("wrong-token") is False

    new_tok = bridge.rotate_token()
    assert new_tok != tok
    assert bridge.verify_token(tok) is False
    assert bridge.verify_token(new_tok) is True

    with pytest.raises(ValueError, match="Privacy Shield"):
        bridge._assert_url_allowed("https://vault.bitwarden.com/login")


def test_browser_ext_ws_rejects_bad_token_and_completes_rpc_round_trip() -> None:
    """`/ws/browser-ext` rejects bad tokens (4401) and executes authenticated tab/DOM RPCs."""
    import os
    auth_headers = {"X-Pill-Capability": os.environ["PILL_BRIDGE_CAPABILITY"]}
    with TestClient(app, headers=auth_headers) as client:
        # 1. Invalid token must be rejected cleanly
        with client.websocket_connect("/ws/browser-ext") as bad_ws:
            bad_ws.send_json({"type": "hello", "token": "bad-token-value-1234567890", "browser": "chrome"})
            ack = bad_ws.receive_json()
            assert ack["ok"] is False
            with pytest.raises(WebSocketDisconnect):
                bad_ws.receive_json()

        # 2. Fetch real pairing token via authenticated localhost status endpoint
        st_resp = client.get("/api/browser-ext/status")
        assert st_resp.status_code == 200
        token = st_resp.json()["pairing_token"]

        # 3. Connect with valid pairing token & verify list_tabs + dom_click RPC round-trip
        with client.websocket_connect("/ws/browser-ext") as ext_ws:
            ext_ws.send_json({"type": "hello", "token": token, "browser": "chrome", "tab_count": 2})
            ack = ext_ws.receive_json()
            assert ack["ok"] is True
            assert runtime.browser_ext.is_connected is True

            result_holder: dict = {}

            def _caller() -> None:
                result_holder["tabs"] = runtime.browser_ext.list_tabs_sync()

            t = threading.Thread(target=_caller, daemon=True)
            t.start()

            rpc = ext_ws.receive_json()
            assert rpc["type"] == "rpc" and rpc["op"] == "list_tabs"
            ext_ws.send_json(
                {
                    "type": "rpc_result",
                    "id": rpc["id"],
                    "ok": True,
                    "tabs": [
                        {"tab_id": 11, "window_id": 1, "title": "YouTube", "url": "https://www.youtube.com/", "active": True},
                        {"tab_id": 12, "window_id": 1, "title": "Bitwarden", "url": "https://vault.bitwarden.com/", "active": False},
                    ],
                }
            )
            t.join(timeout=3.0)
            assert result_holder["tabs"]["ok"] is True
            assert result_holder["tabs"]["via"] == "extension"
            # Blocked domain URL is redacted before returning to the model!
            tabs = result_holder["tabs"]["tabs"]
            assert tabs[0]["url"] == "https://www.youtube.com/"
            assert tabs[1]["url"] == "[BLOCKED]"
            assert tabs[1]["blocked"] is True

        # Wait briefly for disconnect detach
        for _ in range(10):
            if not runtime.browser_ext.is_connected:
                break
            time.sleep(0.05)
        assert runtime.browser_ext.is_connected is False


def test_web_search_same_tab_uses_extension_when_connected() -> None:
    """When extension is connected, `web_search(same_tab=True)` routes through `navigate_tab_sync`."""
    from app.schemas import ToolExecutionRequest, WindowInfo

    import uuid

    runtime.controller.clear_emergency_stop()
    runtime.run_manager.rearm_emergency_stop()
    chrome_win = WindowInfo(
        hwnd=401,
        title="YouTube - Google Chrome",
        process_name="chrome.exe",
        pid=1234,
        is_active=True,
        is_minimized=False,
        is_maximized=True,
        left=0,
        top=0,
        width=1920,
        height=1080,
    )
    with patch.object(runtime.browser_ext, "navigate_tab_sync", return_value={"ok": True, "tab_id": 77, "window_id": 12, "via": "extension"}) as mock_nav:
        with patch.object(runtime.browser_ext, "status", return_value={"connected": True, "browser": "chrome", "tab_count": 2}):
            with patch.object(runtime.controller, "_focus_open_browser", return_value=chrome_win):
                with patch.object(type(runtime.browser_ext), "is_connected", new_callable=lambda: property(lambda _self: True)):
                    res = runtime.execute_tool_sync(
                        ToolExecutionRequest(
                            request_id=f"req_ext_ws_{uuid.uuid4().hex[:8]}",
                            tool_name="web_search",
                            args={"query": "lofi beats", "engine": "youtube", "same_tab": True},
                        )
                    )
    assert res.ok is True
    assert res.data["via"] == "extension"
    assert res.data["same_tab"] is True
    assert res.data["tab_id"] == 77
    assert res.data["window_id"] == 12
    assert res.data["window_ready"] is True
    assert res.data["focus_acquired"] is True
    mock_nav.assert_called_once()


def test_rank_browser_candidates_prefers_title_hint_over_active_same_domain_window() -> None:
    """`title_hint` prevents a generic URL token like `youtube` from raising the active home window."""
    from app.schemas import WindowInfo
    from app.win32_controller import Win32Controller

    ctrl = Win32Controller()
    home_active = WindowInfo(
        hwnd=199062,
        title="YouTube - Google Chrome",
        process_name="chrome.exe",
        pid=100,
        is_active=True,
        is_minimized=False,
        is_maximized=True,
        left=0,
        top=0,
        width=1920,
        height=1080,
    )
    music_inactive = WindowInfo(
        hwnd=200100,
        title="Ringa Ringa - YouTube Music - Google Chrome",
        process_name="chrome.exe",
        pid=100,
        is_active=False,
        is_minimized=False,
        is_maximized=False,
        left=40,
        top=40,
        width=1280,
        height=800,
    )
    with patch.object(ctrl, "list_windows", return_value=[home_active, music_inactive]):
        ranked = ctrl._rank_browser_candidates(
            "chrome",
            url_hint="https://music.youtube.com/watch?v=abc",
            title_hint="Ringa Ringa - YouTube Music",
        )
    assert ranked[0].hwnd == 200100
    assert ranked[1].hwnd == 199062


def test_browser_tabs_switch_forwards_title_hint_and_reports_cloaked_window_honestly() -> None:
    """`browser_tabs(switch)` forwards `title_hint` and `open_url` fails truthfully when only cloaked windows exist."""
    from app.schemas import ToolExecutionRequest, WindowInfo

    import uuid

    runtime.controller.clear_emergency_stop()
    runtime.run_manager.rearm_emergency_stop()
    cloaked_win = WindowInfo(
        hwnd=300555,
        title="YouTube Music - Google Chrome",
        process_name="chrome.exe",
        pid=200,
        is_active=False,
        is_minimized=False,
        is_maximized=True,
        left=0,
        top=0,
        width=1920,
        height=1080,
    )

    with (
        patch.object(type(runtime.browser_ext), "is_connected", new_callable=lambda: property(lambda _s: True)),
        patch.object(runtime.browser_ext, "status", return_value={"connected": True, "browser": "chrome", "tab_count": 5}),
        patch.object(
            runtime.browser_ext,
            "switch_tab_sync",
            return_value={
                "ok": True,
                "tab_id": 1859136400,
                "window_id": 99,
                "title": "Ringa Ringa - YouTube Music",
                "url": "https://music.youtube.com/watch?v=xyz",
                "via": "extension",
            },
        ),
        patch.object(
            runtime.browser_ext,
            "navigate_tab_sync",
            return_value={"ok": True, "tab_id": 1859136401, "window_id": 99, "title": "", "via": "extension"},
        ),
        patch.object(runtime.controller, "_focus_open_browser", return_value=None) as mock_focus,
        patch.object(runtime.controller, "_find_open_browser_window", return_value=None),
        patch.object(runtime.controller, "list_cloaked_browser_windows", return_value=[cloaked_win]),
        patch.object(runtime.controller, "list_windows", return_value=[]),
        patch.object(runtime.controller, "_get_audio_state", return_value=(50, False)),
    ):
        r_switch = runtime.execute_tool_sync(
            ToolExecutionRequest(
                request_id=f"req_sw_cloaked_{uuid.uuid4().hex[:8]}",
                tool_name="browser_tabs",
                args={"action": "switch", "tab_id": 1859136400},
            )
        )
        r_open = runtime.execute_tool_sync(
            ToolExecutionRequest(
                request_id=f"req_open_cloaked_{uuid.uuid4().hex[:8]}",
                tool_name="open_url",
                args={"url": "https://www.youtube.com"},
            )
        )
        r_list = runtime.execute_tool_sync(
            ToolExecutionRequest(
                request_id=f"req_list_cloaked_{uuid.uuid4().hex[:8]}",
                tool_name="list_windows",
                args={},
            )
        )

    assert mock_focus.call_args_list[0].kwargs.get("title_hint") == "Ringa Ringa - YouTube Music"
    assert r_switch.data["focus_acquired"] is False
    assert r_switch.data["window_ready"] is False
    assert r_switch.data["cloaked_window_count"] == 1
    assert "Virtual Desktop" in r_switch.data["focus_warning"]

    assert r_open.ok is False
    assert r_open.data["window_ready"] is False
    assert r_open.data["cloaked_window_count"] == 1

    assert r_list.ok is True
    assert r_list.data["cloaked_browser_windows"] == 1
    assert "chrome IS running with 5 open tab(s)" in r_list.data["browser_ext_note"]


def test_browser_ext_ws_records_ext_version_and_sanitized_logs() -> None:
    """`/ws/browser-ext` stores `ext_version` and relays bounded sanitized `recent_logs` + live `ext_log`."""
    import os

    auth_headers = {"X-Pill-Capability": os.environ["PILL_BRIDGE_CAPABILITY"]}
    with TestClient(app, headers=auth_headers) as client:
        token = client.get("/api/browser-ext/status").json()["pairing_token"]
        with client.websocket_connect("/ws/browser-ext") as ext_ws:
            ext_ws.send_json(
                {
                    "type": "hello",
                    "token": token,
                    "browser": "chrome",
                    "tab_count": 3,
                    "ext_version": "1.1.1",
                    "recent_logs": [
                        {
                            "level": "debug",
                            "event": "bridge_offline",
                            "data": {"port": 8765, "attempt": 2, "retry_in_s": 60},
                        }
                    ],
                }
            )
            ack = ext_ws.receive_json()
            assert ack["ok"] is True
            assert runtime.browser_ext.status()["ext_version"] == "1.1.1"
            ext_ws.send_json(
                {
                    "type": "ext_log",
                    "level": "warn",
                    "event": "focus_window_error",
                    "data": {"window_id": 7, "error": "Window not found"},
                }
            )
            # Ping round-trip ensures ext_log above was processed before assertions.
            ext_ws.send_json({"type": "ping", "ts": 123})
            assert ext_ws.receive_json()["type"] == "pong"

        bundle = runtime.session_log.build_bundle(
            runtime_snapshot={"browser_ext": runtime.browser_ext.status()}
        )
        md = bundle["content"]
        assert "ext_version=1.1.1" in md
        assert "ext_bridge_offline" in md
        assert "ext_focus_window_error" in md


def test_browser_tabs_switch_detects_mismatched_window_and_rescues_hidden_tab() -> None:
    """When Win32 only sees an unrelated `New Tab` window, `browser_tabs(switch)` adopts the hidden tab into a visible window."""
    import uuid
    from app.schemas import ToolExecutionRequest, WindowInfo

    runtime.controller.clear_emergency_stop()
    runtime.run_manager.rearm_emergency_stop()
    wrong_win = WindowInfo(
        hwnd=501,
        title="New Tab - Google Chrome",
        process_name="chrome.exe",
        pid=200,
        is_active=True,
        is_minimized=False,
        is_maximized=True,
        left=0,
        top=0,
        width=1920,
        height=1080,
    )
    rescued_win = WindowInfo(
        hwnd=502,
        title="YouTube Music - Google Chrome",
        process_name="chrome.exe",
        pid=200,
        is_active=True,
        is_minimized=False,
        is_maximized=False,
        left=80,
        top=80,
        width=1280,
        height=800,
    )

    def _fake_switch(*, tab_id=None, query=None, adopt_new_window=False):
        if adopt_new_window:
            return {
                "ok": True,
                "tab_id": 1859136795,
                "window_id": 888,
                "title": "YouTube Music",
                "url": "https://music.youtube.com/",
                "adopted_window": True,
                "via": "extension",
            }
        return {
            "ok": True,
            "tab_id": 1859136795,
            "window_id": 777,
            "title": "YouTube Music",
            "url": "https://music.youtube.com/",
            "via": "extension",
        }

    with (
        patch.object(type(runtime.browser_ext), "is_connected", new_callable=lambda: property(lambda _s: True)),
        patch.object(runtime.browser_ext, "status", return_value={"connected": True, "browser": "chrome", "tab_count": 9}),
        patch.object(runtime.browser_ext, "switch_tab_sync", side_effect=_fake_switch) as mock_switch,
        patch.object(runtime.controller, "_focus_open_browser", side_effect=[wrong_win, wrong_win, wrong_win, rescued_win]),
        patch("app.main.time.sleep", return_value=None),
    ):
        res = runtime.execute_tool_sync(
            ToolExecutionRequest(
                request_id=f"req_sw_rescue_{uuid.uuid4().hex[:8]}",
                tool_name="browser_tabs",
                args={"action": "switch", "tab_id": 1859136795},
            )
        )

    assert res.ok is True
    assert res.data["window_ready"] is True
    assert res.data["focus_acquired"] is True
    assert res.data["adopted_window"] is True
    assert res.data["window_id"] == 888
    assert res.data["focused_window"] == "YouTube Music - Google Chrome"
    assert mock_switch.call_count == 2
    assert mock_switch.call_args_list[1].kwargs.get("adopt_new_window") is True


def test_open_url_cleans_up_orphaned_hidden_tab_when_no_visible_window_appears() -> None:
    """`open_url` closes a newly created hidden tab when rescue cannot produce a visible window on the current desktop."""
    import uuid
    from app.schemas import ToolExecutionRequest

    runtime.controller.clear_emergency_stop()
    runtime.run_manager.rearm_emergency_stop()

    with (
        patch.object(type(runtime.browser_ext), "is_connected", new_callable=lambda: property(lambda _s: True)),
        patch.object(runtime.browser_ext, "status", return_value={"connected": True, "browser": "chrome", "tab_count": 1}),
        patch.object(
            runtime.browser_ext,
            "navigate_tab_sync",
            return_value={"ok": True, "tab_id": 1859136795, "window_id": 777, "title": "", "via": "extension"},
        ),
        patch.object(
            runtime.browser_ext,
            "switch_tab_sync",
            return_value={"ok": False, "error": "cannot adopt"},
        ),
        patch.object(runtime.browser_ext, "close_tab_sync", return_value={"ok": True}) as mock_close,
        patch.object(runtime.controller, "_focus_open_browser", return_value=None),
        patch.object(runtime.controller, "_find_open_browser_window", return_value=None),
        patch.object(runtime.controller, "list_cloaked_browser_windows", return_value=[]),
    ):
        res = runtime.execute_tool_sync(
            ToolExecutionRequest(
                request_id=f"req_open_orphan_{uuid.uuid4().hex[:8]}",
                tool_name="open_url",
                args={"url": "https://music.youtube.com/", "same_tab": False},
            )
        )

    assert res.ok is False
    assert res.data["window_ready"] is False
    assert res.data["orphan_tab_cleaned"] is True
    mock_close.assert_called_once_with(tab_id=1859136795)


def test_wait_for_browser_window_skips_placeholder_title_until_navigation_commits() -> None:
    """`_wait_for_browser_window` does not immediately accept cold-boot `Untitled - Google Chrome` when a URL hint is present."""
    from app.schemas import WindowInfo

    blank_win = WindowInfo(
        hwnd=601,
        title="Untitled - Google Chrome",
        process_name="chrome.exe",
        pid=300,
        is_active=True,
        is_minimized=False,
        is_maximized=False,
        left=0,
        top=0,
        width=1280,
        height=800,
    )
    loaded_win = WindowInfo(
        hwnd=601,
        title="YouTube Music - Google Chrome",
        process_name="chrome.exe",
        pid=300,
        is_active=True,
        is_minimized=False,
        is_maximized=False,
        left=0,
        top=0,
        width=1280,
        height=800,
    )

    with (
        patch.object(
            runtime.controller,
            "_focus_open_browser",
            side_effect=[blank_win, blank_win, loaded_win],
        ),
        patch("app.win32_controller.time.sleep", return_value=None),
    ):
        found = runtime.controller._wait_for_browser_window(
            "chrome",
            timeout_s=2.0,
            url_hint="https://music.youtube.com/",
        )

    assert found is not None
    assert found.title == "YouTube Music - Google Chrome"


def test_open_url_forces_new_window_when_no_visible_desktop_browser_exists() -> None:
    """`open_url` passes `force_new_window=True` to the extension when no visible desktop browser window exists."""
    import uuid
    from app.schemas import ToolExecutionRequest, WindowInfo

    runtime.controller.clear_emergency_stop()
    runtime.run_manager.rearm_emergency_stop()
    new_win = WindowInfo(
        hwnd=602,
        title="YouTube Music - Google Chrome",
        process_name="chrome.exe",
        pid=301,
        is_active=True,
        is_minimized=False,
        is_maximized=False,
        left=40,
        top=40,
        width=1280,
        height=800,
    )

    with (
        patch.object(type(runtime.browser_ext), "is_connected", new_callable=lambda: property(lambda _s: True)),
        patch.object(runtime.browser_ext, "status", return_value={"connected": True, "browser": "chrome", "tab_count": 2}),
        patch.object(
            runtime.browser_ext,
            "navigate_tab_sync",
            return_value={
                "ok": True,
                "tab_id": 2001,
                "window_id": 901,
                "title": "YouTube Music",
                "load_status": "complete",
                "via": "extension",
            },
        ) as mock_nav,
        patch.object(runtime.controller, "_find_open_browser_window", return_value=None),
        patch.object(runtime.controller, "_focus_open_browser", return_value=new_win),
    ):
        res = runtime.execute_tool_sync(
            ToolExecutionRequest(
                request_id=f"req_open_force_win_{uuid.uuid4().hex[:8]}",
                tool_name="open_url",
                args={"url": "https://music.youtube.com/", "same_tab": False},
            )
        )

    assert res.ok is True
    assert res.data["window_ready"] is True
    assert mock_nav.call_args.kwargs.get("force_new_window") is True


def test_browser_tabs_list_annotates_missing_visible_desktop_window() -> None:
    """`browser_tabs(action='list')` sets `visible_desktop_window=False` and `visibility_note` when only hidden/ghost tabs exist."""
    import uuid
    from app.schemas import ToolExecutionRequest

    runtime.controller.clear_emergency_stop()
    runtime.run_manager.rearm_emergency_stop()

    with (
        patch.object(type(runtime.browser_ext), "is_connected", new_callable=lambda: property(lambda _s: True)),
        patch.object(runtime.browser_ext, "status", return_value={"connected": True, "browser": "chrome", "tab_count": 1}),
        patch.object(
            runtime.browser_ext,
            "list_tabs_sync",
            return_value={
                "ok": True,
                "tabs": [
                    {
                        "id": 101,
                        "window_id": 50,
                        "title": "YouTube Music",
                        "url": "https://music.youtube.com/",
                        "window_state": "normal",
                        "window_focused": False,
                    }
                ],
                "count": 1,
                "via": "extension",
            },
        ),
        patch.object(runtime.controller, "_find_open_browser_window", return_value=None),
    ):
        res = runtime.execute_tool_sync(
            ToolExecutionRequest(
                request_id=f"req_list_hidden_{uuid.uuid4().hex[:8]}",
                tool_name="browser_tabs",
                args={"action": "list"},
            )
        )

    assert res.ok is True
    assert res.data["visible_desktop_window"] is False
    assert "No visible desktop browser window" in res.data["visibility_note"]


def test_win32_open_url_rejects_unresolved_placeholder_title() -> None:
    """`Win32Controller.open_url` sets `window_ready=False` if the window stays on `Untitled - Google Chrome`."""
    from app.schemas import OpenUrlArgs, WindowInfo
    from app.win32_controller import Win32Controller

    ctrl = Win32Controller()
    blank_win = WindowInfo(
        hwnd=701,
        title="Untitled - Google Chrome",
        process_name="chrome.exe",
        pid=401,
        is_active=True,
        is_minimized=False,
        is_maximized=True,
        left=0,
        top=0,
        width=1920,
        height=1080,
    )
    with (
        patch.object(ctrl, "detect_default_browser", return_value="chrome"),
        patch("app.win32_controller.shell32.ShellExecuteW", return_value=42),
        patch.object(ctrl, "_wait_for_browser_window", return_value=blank_win),
        patch.object(ctrl, "list_cloaked_browser_windows", return_value=[]),
    ):
        res = ctrl.open_url(OpenUrlArgs(url="https://net11.cc/", browser="default"))

    assert res["opened"] is True
    assert res["window_ready"] is False
    assert res["navigation_state"] == "loading"
    assert "placeholder" in res["focus_warning"].lower()


def test_open_url_extension_adopts_tab_when_visible_window_title_mismatches() -> None:
    """`open_url` via extension verifies tab-to-window match and adopts a tab trapped in a hidden window."""
    import uuid
    from app.schemas import ToolExecutionRequest, WindowInfo

    runtime.controller.clear_emergency_stop()
    runtime.run_manager.rearm_emergency_stop()
    wrong_win = WindowInfo(
        hwnd=702,
        title="Home - NetMirror - Google Chrome",
        process_name="chrome.exe",
        pid=402,
        is_active=True,
        is_minimized=False,
        is_maximized=True,
        left=0,
        top=0,
        width=1920,
        height=1080,
    )
    adopted_win = WindowInfo(
        hwnd=703,
        title="YouTube Music - Google Chrome",
        process_name="chrome.exe",
        pid=402,
        is_active=True,
        is_minimized=False,
        is_maximized=True,
        left=0,
        top=0,
        width=1920,
        height=1080,
    )

    with (
        patch.object(type(runtime.browser_ext), "is_connected", new_callable=lambda: property(lambda _s: True)),
        patch.object(runtime.browser_ext, "status", return_value={"connected": True, "browser": "chrome", "tab_count": 3}),
        patch.object(runtime.controller, "_find_open_browser_window", return_value=wrong_win),
        patch.object(
            runtime.browser_ext,
            "navigate_tab_sync",
            return_value={
                "ok": True,
                "tab_id": 3001,
                "window_id": 100,
                "title": "YouTube Music",
                "load_status": "complete",
                "via": "extension",
            },
        ),
        patch.object(
            runtime.browser_ext,
            "switch_tab_sync",
            return_value={
                "ok": True,
                "tab_id": 3001,
                "window_id": 200,
                "title": "YouTube Music",
                "adopted_window": True,
                "via": "extension",
            },
        ) as mock_adopt,
        patch.object(runtime.controller, "_focus_open_browser", side_effect=[wrong_win, wrong_win, wrong_win, adopted_win]),
        patch("app.main.time.sleep", return_value=None),
    ):
        res = runtime.execute_tool_sync(
            ToolExecutionRequest(
                request_id=f"req_open_adopt_{uuid.uuid4().hex[:8]}",
                tool_name="open_url",
                args={"url": "https://music.youtube.com/", "same_tab": False},
            )
        )

    assert res.ok is True
    assert res.data["window_ready"] is True
    assert res.data["adopted_window"] is True
    assert res.data["focused_window"] == "YouTube Music - Google Chrome"
    mock_adopt.assert_called_once_with(tab_id=3001, adopt_new_window=True)


def test_window_matches_tab_hint_rejects_placeholder_titles() -> None:
    """`_window_matches_tab_hint` never treats `Untitled - Google Chrome` as a verified tab match."""
    assert runtime._window_matches_tab_hint(
        "Untitled - Google Chrome",
        title_hint="Untitled",
        url_hint="https://net11.cc/",
    ) is False
    assert runtime._window_matches_tab_hint(
        "Home - NetMirror - Google Chrome",
        title_hint="Home - NetMirror",
        url_hint="https://net11.cc/",
    ) is True


def test_window_matches_tab_hint_distinguishes_youtube_from_youtube_music() -> None:
    """Single-word brand title 'YouTube' must never falsely match 'YouTube Music' in either direction."""
    assert runtime._window_matches_tab_hint(
        "YouTube Music - Google Chrome",
        title_hint="YouTube",
        url_hint="https://www.youtube.com/",
    ) is False
    assert runtime._window_matches_tab_hint(
        "(1) YouTube - Google Chrome",
        title_hint="YouTube Music",
        url_hint="https://music.youtube.com/",
    ) is False
    assert runtime._window_matches_tab_hint(
        "(1) YouTube - Google Chrome",
        title_hint="music.youtube.com",
        url_hint="https://music.youtube.com/",
    ) is False
    assert runtime._window_matches_tab_hint(
        "(3) YouTube - Google Chrome",
        title_hint="YouTube",
        url_hint="https://www.youtube.com/",
    ) is True
    assert runtime._window_matches_tab_hint(
        "YouTube Music - Google Chrome",
        title_hint="YouTube Music",
        url_hint="https://music.youtube.com/",
    ) is True


def test_open_url_adopts_when_reused_window_did_not_match_visible_window() -> None:
    """When extension falls back to an unmatched background window (reused_window=True, matched_visible_window=False), backend must adopt rather than faking focus_acquired."""
    import uuid
    from app.schemas import ToolExecutionRequest, WindowInfo

    runtime.controller.clear_emergency_stop()
    runtime.run_manager.rearm_emergency_stop()
    yt_win = WindowInfo(
        hwnd=811,
        title="(1) YouTube - Google Chrome",
        process_name="chrome.exe",
        pid=500,
        is_active=True,
        is_minimized=False,
        is_maximized=True,
        left=0,
        top=0,
        width=1920,
        height=1080,
    )
    ytm_win = WindowInfo(
        hwnd=812,
        title="YouTube Music - Google Chrome",
        process_name="chrome.exe",
        pid=500,
        is_active=True,
        is_minimized=False,
        is_maximized=True,
        left=0,
        top=0,
        width=1920,
        height=1080,
    )

    with (
        patch.object(type(runtime.browser_ext), "is_connected", new_callable=lambda: property(lambda _s: True)),
        patch.object(runtime.browser_ext, "status", return_value={"connected": True, "browser": "chrome", "tab_count": 4}),
        patch.object(runtime.controller, "_find_open_browser_window", return_value=yt_win),
        patch.object(
            runtime.browser_ext,
            "navigate_tab_sync",
            return_value={
                "ok": True,
                "tab_id": 1859138000,
                "window_id": 1859137846,
                "title": "YouTube Music",
                "reused_window": True,
                "matched_visible_window": False,
                "load_status": "complete",
                "via": "extension",
            },
        ),
        patch.object(
            runtime.browser_ext,
            "switch_tab_sync",
            return_value={
                "ok": True,
                "tab_id": 1859138000,
                "window_id": 1859139001,
                "title": "YouTube Music",
                "adopted_window": True,
            },
        ) as mock_adopt,
        patch.object(runtime.controller, "_focus_open_browser", side_effect=[yt_win, yt_win, yt_win, ytm_win]),
        patch("app.main.time.sleep", return_value=None),
    ):
        res = runtime.execute_tool_sync(
            ToolExecutionRequest(
                request_id=f"req_open_unmatched_{uuid.uuid4().hex[:8]}",
                tool_name="open_url",
                args={"url": "https://music.youtube.com/", "same_tab": False},
            )
        )

    assert res.ok is True
    assert res.data["window_ready"] is True
    assert res.data["adopted_window"] is True
    assert res.data["focused_window"] == "YouTube Music - Google Chrome"
    mock_adopt.assert_called_once_with(tab_id=1859138000, adopt_new_window=True)



def test_open_url_reusing_visible_window_never_adopts_or_closes_tab_on_title_lag() -> None:
    """When extension places a new tab in the matched visible desktop window, title lag must never pop it into a new window or close it."""
    import uuid
    from app.schemas import ToolExecutionRequest, WindowInfo

    runtime.controller.clear_emergency_stop()
    runtime.run_manager.rearm_emergency_stop()
    visible_win = WindowInfo(
        hwnd=801,
        title="Legion Gaming Community - Google Chrome",
        process_name="chrome.exe",
        pid=500,
        is_active=True,
        is_minimized=False,
        is_maximized=True,
        left=0,
        top=0,
        width=1920,
        height=1080,
    )

    with (
        patch.object(type(runtime.browser_ext), "is_connected", new_callable=lambda: property(lambda _s: True)),
        patch.object(runtime.browser_ext, "status", return_value={"connected": True, "browser": "chrome", "tab_count": 4}),
        patch.object(runtime.controller, "_find_open_browser_window", return_value=visible_win),
        patch.object(
            runtime.browser_ext,
            "navigate_tab_sync",
            return_value={
                "ok": True,
                "tab_id": 4001,
                "window_id": 100,
                "title": "us.gamesplanet.com/account/login",
                "reused_window": True,
                "matched_visible_window": True,
                "load_status": "loading",
                "via": "extension",
            },
        ),
        patch.object(runtime.browser_ext, "switch_tab_sync") as mock_adopt,
        patch.object(runtime.browser_ext, "close_tab_sync") as mock_close,
        patch.object(runtime.controller, "_focus_open_browser", return_value=visible_win),
        patch("app.main.time.sleep", return_value=None),
    ):
        res = runtime.execute_tool_sync(
            ToolExecutionRequest(
                request_id=f"req_open_reuse_{uuid.uuid4().hex[:8]}",
                tool_name="open_url",
                args={"url": "https://us.gamesplanet.com/account/login", "same_tab": False},
            )
        )

    assert res.ok is True
    assert res.data["window_ready"] is True
    assert res.data["focus_acquired"] is True
    assert res.data["window_id"] == 100
    assert res.data.get("adopted_window") is not True
    assert res.data.get("tab_window_mismatch") is not True
    mock_adopt.assert_not_called()
    mock_close.assert_not_called()


def test_ensure_extension_tab_visible_retries_before_adopting() -> None:
    """`_ensure_extension_tab_visible` polls briefly for Chrome's Win32 title to update before adopting."""
    from app.schemas import WindowInfo

    stale_win = WindowInfo(
        hwnd=901,
        title="New Tab - Google Chrome",
        process_name="chrome.exe",
        pid=600,
        is_active=True,
        is_minimized=False,
        is_maximized=True,
        left=0,
        top=0,
        width=1920,
        height=1080,
    )
    updated_win = WindowInfo(
        hwnd=901,
        title="Lenovo and Steam partnership - Google Search - Google Chrome",
        process_name="chrome.exe",
        pid=600,
        is_active=True,
        is_minimized=False,
        is_maximized=True,
        left=0,
        top=0,
        width=1920,
        height=1080,
    )

    with (
        patch.object(runtime.controller, "_focus_open_browser", side_effect=[stale_win, updated_win]),
        patch.object(runtime.browser_ext, "switch_tab_sync") as mock_adopt,
        patch("app.main.time.sleep", return_value=None),
    ):
        meta = runtime._ensure_extension_tab_visible(
            "chrome",
            tab_id=5001,
            url_hint="https://www.google.com/search?q=Lenovo",
            title_hint="Lenovo and Steam partnership - Google Search",
            verify_tab_match=True,
        )

    assert meta["window_ready"] is True
    assert meta["focus_acquired"] is True
    assert meta.get("adopted_window") is not True
    mock_adopt.assert_not_called()


def test_ensure_extension_tab_visible_retries_while_minimized_window_restores() -> None:
    """When a minimized Chrome window is still restoring (`window_ready=False, tab_window_mismatch=False`), retry instead of tearing the tab into a new window."""
    from app.schemas import WindowInfo

    restored_win = WindowInfo(
        hwnd=902,
        title="YouTube Music - Google Chrome",
        process_name="chrome.exe",
        pid=601,
        is_active=True,
        is_minimized=False,
        is_maximized=True,
        left=0,
        top=0,
        width=1920,
        height=1080,
    )

    with (
        patch.object(runtime.controller, "_focus_open_browser", side_effect=[None, restored_win]),
        patch.object(runtime.browser_ext, "switch_tab_sync") as mock_adopt,
        patch("app.main.time.sleep", return_value=None),
    ):
        meta = runtime._ensure_extension_tab_visible(
            "chrome",
            tab_id=5002,
            url_hint="https://music.youtube.com/",
            title_hint="YouTube Music",
            verify_tab_match=True,
        )

    assert meta["window_ready"] is True
    assert meta["focus_acquired"] is True
    assert meta.get("adopted_window") is not True
    mock_adopt.assert_not_called()


def test_launch_window_matches_ignores_own_overlay_windows() -> None:
    """The assistant's windows must never match a request to launch an app."""
    from app.schemas import WindowInfo
    from app.win32_controller import Win32Controller

    for title in (
        "Voice-Controlled AI Assistant for Windows",
        "Voice-Controlled AI Assistant for Windows Pill",
        "Voice-Controlled AI Assistant for Windows Dashboard",
        "Voice-Controlled AI Assistant for Windows Overlay",
        "Gemini Live", "Gemini Live Pill", "Gemini Live Dashboard",
    ):
        own_win = WindowInfo(
            hwnd=198492,
            title=title,
            process_name="electron.exe",
            pid=700,
            is_active=False,
            is_minimized=False,
            is_maximized=False,
            left=100,
            top=100,
            width=400,
            height=80,
        )
        assert Win32Controller._is_own_overlay_window(title) is True
        assert Win32Controller._launch_window_matches(own_win, title, title) is False


def test_resolve_app_executable_skips_cli_shims_for_bare_app_names() -> None:
    """Bare app names like 'Gemini' must skip npm/CLI `.cmd` shims on PATH so Start Menu / AppsFolder GUI apps resolve."""
    from app.win32_controller import resolve_app_executable

    def _fake_which(name: str) -> str | None:
        if name.lower() == "gemini":
            return r"C:\Users\nagga\AppData\Roaming\npm\Gemini.CMD"
        return None

    with patch("app.win32_controller.shutil.which", side_effect=_fake_which):
        assert resolve_app_executable("Gemini") is None

    with patch(
        "app.win32_controller.shutil.which",
        return_value=r"C:\Users\nagga\AppData\Roaming\npm\Gemini.CMD",
    ):
        assert resolve_app_executable("Gemini.cmd") == r"C:\Users\nagga\AppData\Roaming\npm\Gemini.CMD"
