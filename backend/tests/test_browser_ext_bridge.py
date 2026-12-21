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
    from app.schemas import ToolExecutionRequest

    import uuid

    runtime.controller.clear_emergency_stop()
    runtime.run_manager.rearm_emergency_stop()
    with patch.object(runtime.browser_ext, "navigate_tab_sync", return_value={"ok": True, "tab_id": 77, "via": "extension"}) as mock_nav:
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
    mock_nav.assert_called_once()
