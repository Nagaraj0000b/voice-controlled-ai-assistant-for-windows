"""Tests for v1.0.0 harness fixes: cancel ProviderDiagnostic, arbiter preemption, WCAG overlay, REST APIs, & honest drawing."""

from __future__ import annotations

import base64
import io
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app.ai_drawing_engine import generate_drawing_plan
from app.computer_use_agent import ComputerUseAgent
from app.input_arbiter import WM_KEYDOWN, InputArbiter
from app.main import BRIDGE_VERSION, app, runtime
from app.providers.base import ProviderCall, ProviderTurn
from app.schemas import BrowserTaskArgs, MonitorInfo
from app.screen_overlay import (
    OverlayShape,
    ensure_wcag_aa_text_color,
    render_overlay_rgba,
    wcag_contrast_ratio,
)
from app.win32_controller import Win32Controller


def _png_bytes(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 180), color).save(buf, format="PNG")
    return buf.getvalue()


def test_mid_flight_http_cancel_does_not_raise_name_error(monkeypatch) -> None:
    """Regression test: cancelling while provider.start() blocks must return truthful 'cancelled', not NameError."""
    gate = threading.Event()

    class _SlowProvider:
        route_name = "generate_cu"
        api_version = "v1"

        def start(self, **_kwargs):
            gate.wait(timeout=5.0)
            return ProviderTurn(provider="generate_cu", model="m", opaque_cursor=None, status="completed", calls=[])

        def close(self) -> None:
            gate.set()

    monkeypatch.setattr("app.computer_use_agent.create_provider", lambda *_a, **_kw: _SlowProvider())
    ctrl = MagicMock()
    ctrl._abort_event = threading.Event()
    ctrl.input_guard = None
    ctrl.overlay = MagicMock()
    ctrl.screen.get_monitor.return_value = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
    png_b64 = base64.b64encode(_png_bytes((20, 20, 20))).decode("ascii")
    ctrl.screen.capture_jpeg = MagicMock(return_value=SimpleNamespace(base64_jpeg=png_b64, width=320, height=180))
    ctrl._get_active_hwnd.return_value = 100
    ctrl._get_window_title.return_value = "Desktop"
    ctrl.inspect_ui.return_value = {"elements": []}

    cancel_ev = threading.Event()
    timer = threading.Timer(0.12, cancel_ev.set)
    timer.start()
    try:
        agent = ComputerUseAgent(ctrl)
        outcome = agent.run(goal="Open Settings", api_key="AIzaSyTestKey1234567890", cancel_event=cancel_ev)
    finally:
        timer.cancel()
        gate.set()

    assert outcome.state == "cancelled"
    assert outcome.stopped_reason == "cancelled"
    assert outcome.ok is False


def test_computer_use_pauses_on_arbiter_preemption_and_skips_stale_batch(monkeypatch) -> None:
    """When the user physically types mid-batch, CU yields, waits for resume, and skips stale coordinates."""
    img1 = _png_bytes((10, 10, 10))
    img2 = _png_bytes((200, 200, 200))

    class _TwoTurnProvider:
        route_name = "generate_cu"
        api_version = "v1"

        def __init__(self) -> None:
            self.calls_seen: list[list[str]] = []

        def start(self, **_kwargs) -> ProviderTurn:
            return ProviderTurn(
                provider="generate_cu",
                model="gemini-3.5-flash-lite",
                opaque_cursor=None,
                status="requires_action",
                calls=[ProviderCall(ordinal=0, provider_id="c1", name="click", args={"x": 500, "y": 500})],
            )

        def advance(self, *, ordered_results, **_kwargs) -> ProviderTurn:
            self.calls_seen.append([r.status for r in ordered_results])
            return ProviderTurn(
                provider="generate_cu",
                model="gemini-3.5-flash-lite",
                opaque_cursor=None,
                status="completed",
                public_text="Observed updated state.",
                calls=[],
            )

        def close(self) -> None:
            pass

    prov = _TwoTurnProvider()
    monkeypatch.setattr("app.computer_use_agent.create_provider", lambda *_a, **_kw: prov)

    arb = InputArbiter()
    ctrl = MagicMock()
    ctrl._abort_event = threading.Event()
    ctrl.input_guard = MagicMock()
    ctrl.overlay = MagicMock()
    ctrl.screen.get_monitor.return_value = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
    ctrl.screen.capture_jpeg = MagicMock(
        return_value=SimpleNamespace(base64_jpeg=base64.b64encode(img1).decode("ascii"), width=320, height=180)
    )
    ctrl._get_active_hwnd.return_value = 0
    ctrl._get_window_title.return_value = "Desktop"
    ctrl.inspect_ui.return_value = {"elements": []}

    phases: list[str] = []

    def _on_step(ev: dict) -> None:
        phases.append(str(ev.get("phase")))
        if ev.get("phase") == "thinking" and ev.get("turn") == 1:
            # Simulate human typing right before action batch executes
            arb.process_key_event(msg=WM_KEYDOWN, vk_code=0x41, flags=0)
            threading.Timer(0.08, lambda: arb.resume("user_done")).start()

    agent = ComputerUseAgent(ctrl)
    agent.run(goal="Test preemption", api_key="AIzaSyTestKey1234567890", arbiter=arb, on_step=_on_step)

    assert "preempted" in phases
    assert ctrl.mouse_click.call_count == 0  # Stale click was skipped, NOT blindly clicked!
    assert prov.calls_seen and prov.calls_seen[0] == ["skipped_stale"]
    assert ctrl.overlay.clear_agent_cursor.called


def test_honest_drawing_planner_error_and_wcag_aa_overlay() -> None:
    # Live API failure MUST raise RuntimeError instead of silently drawing a hardcoded house!
    bad_client = MagicMock()
    bad_client.models.generate_content.side_effect = RuntimeError("429 RESOURCE_EXHAUSTED")
    with pytest.raises(RuntimeError, match="Drawing plan generation failed"):
        generate_drawing_plan("a sleek architecture diagram", api_key="AIzaSyTestKey1234567890", client=bad_client)

    # WCAG 2.1 AA contrast enforcement guarantees >= 4.5:1 text contrast on any background
    bg_light = (245, 245, 245)
    chosen, ratio = ensure_wcag_aa_text_color(bg_light, (230, 230, 230))
    assert ratio >= 4.5
    assert wcag_contrast_ratio(chosen, bg_light) >= 4.5

    # Ghost Agent Cursor renders cleanly without throwing and computes bounds/hover-X hitbox
    box = OverlayShape(
        kind="text_box",
        color=(34, 211, 238),
        expires_at=None,
        x=100,
        y=100,
        x2=500,
        y2=260,
        label="Step 1",
        shape_id="s1",
    )
    cursor = OverlayShape(
        kind="agent_cursor",
        color=(34, 211, 238),
        expires_at=None,
        x=600,
        y=400,
        label="Click Save",
    )
    img = render_overlay_rgba(1280, 720, [box], hovered_shape_id="s1", agent_cursor=cursor)
    assert img.size == (1280, 720)
    assert box.bounds_rel is not None
    assert box.dismiss_rect_rel is not None


def test_browser_task_defaults_visible_and_v100_rest_routes() -> None:
    bt = BrowserTaskArgs(goal="Open GitHub issues", url="github.com")
    assert bt.use_visible_browser is True
    assert bt.browser == "default"

    ctrl = Win32Controller()
    assert ctrl.detect_default_browser() in ("chrome", "edge", "brave", "firefox", "default")

    with TestClient(app) as client:
        h = client.get("/api/health")
        assert h.status_code == 200
        h_json = h.json()
        assert h_json["version"] == BRIDGE_VERSION == "1.0.0"
        assert "preferences" in h_json
        assert "memory_stats" in h_json
        assert "rea_tools" in h_json

        # Preferences round-trip
        p_resp = client.post("/api/preferences", json={"action_speed": "fast", "preferred_language_code": "en-US"})
        assert p_resp.status_code == 200
        assert p_resp.json()["preferences"]["action_speed"] == "fast"

        # Memory save + search + zero-secret rejection + delete
        bad_mem = client.post("/api/memory", json={"title": "Secret", "content": "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz12345"})
        assert bad_mem.status_code == 400

        good_mem = client.post("/api/memory", json={"title": "UnitTest Fact", "content": "Workspace uses pnpm and uv."})
        assert good_mem.status_code == 200
        mem_id = good_mem.json()["item"]["id"]

        listed = client.get("/api/memory", params={"q": "pnpm"})
        assert listed.status_code == 200
        assert any(it["id"] == mem_id for it in listed.json()["items"])

        deleted = client.delete(f"/api/memory/{mem_id}")
        assert deleted.status_code == 200 and deleted.json()["deleted"] is True

        diag = client.get("/api/diagnostics/rea")
        assert diag.status_code == 200
        assert diag.json()["tools"]["builtin_inspector_ready"] is True

        # Restore default action speed cleanly
        client.post("/api/preferences", json={"action_speed": "balanced"})
        _ = runtime


def test_same_tab_navigation_and_youtube_search_do_not_spawn_new_tab() -> None:
    """Verify `same_tab=True` focuses the open browser and uses Ctrl+L + Enter without launching a new tab."""
    from app.schemas import OpenUrlArgs, WebSearchArgs, WindowInfo

    ctrl = Win32Controller()
    fake_win = WindowInfo(
        hwnd=999,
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
    with patch.object(ctrl, "_focus_open_browser", return_value=fake_win), patch.object(
        ctrl, "keyboard_hotkey", return_value={"keys": ["ctrl", "l"]}
    ) as mock_hk, patch.object(
        ctrl, "keyboard_type", return_value={"typed_chars": 40, "pressed_enter": True}
    ) as mock_type, patch("app.win32_controller.subprocess.Popen") as mock_popen, patch(
        "app.win32_controller.shell32.ShellExecuteW"
    ) as mock_shell:
        res = ctrl.web_search(WebSearchArgs(query="lofi beats", engine="youtube", same_tab=True))
        assert res["same_tab"] is True
        assert res["opened"] is True
        assert "youtube.com/results?search_query=lofi+beats" in res["url"]
        mock_hk.assert_called_once()
        mock_type.assert_called_once()
        mock_popen.assert_not_called()
        mock_shell.assert_not_called()

        res2 = ctrl.open_url(OpenUrlArgs(url="github.com", same_tab=True))
        assert res2["same_tab"] is True
        mock_popen.assert_not_called()
        mock_shell.assert_not_called()

