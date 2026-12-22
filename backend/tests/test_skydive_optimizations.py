"""Offline regression & unit tests for v1.5.0 Skydive + Structured-UIA optimizations."""

from __future__ import annotations

import base64
import io
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app.computer_use_agent import ComputerUseAgent
from app.input_arbiter import InputArbiter, WM_KEYDOWN, WM_LBUTTONDOWN
from app.input_guard import ElevatedWindowBlockedError, InputGuard
from app.main import app, runtime
from app.providers import (
    ProviderCall,
    ProviderProfile,
    ProviderTurn,
    clear_pooled_clients,
    create_provider,
    get_pooled_genai_client,
)
from app.providers.generate_cu import GenerateContentComputerUseProvider
from app.schemas import DrawOnScreenArgs, MonitorInfo, ScreenStreamConfig
from app.screen_capture import CaptureFenceError, ScreenCaptureService, _downscale_box
from app.screen_overlay import OverlayShape, ScreenOverlayService
from app.structured_uia import compute_uia_diff, format_uia_context_lines, render_set_of_marks
from app.uia_inspector import (
    UIA_IS_INVOKE_PATTERN_AVAILABLE_PROPERTY_ID,
    UIA_IS_VALUE_PATTERN_AVAILABLE_PROPERTY_ID,
    UIAutomationEngine,
)
from app.win32_controller import Win32Controller


def _png_bytes(color: tuple[int, int, int], size: tuple[int, int] = (320, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_screen_capture_vectorized_diff_downscale_and_fail_closed_fence() -> None:
    svc = ScreenCaptureService()
    blank = Image.new("L", (64, 36), 100)
    near_same = Image.new("L", (64, 36), 101)
    different = Image.new("L", (64, 36), 200)

    assert svc._is_visually_unchanged(blank.tobytes(), near_same.tobytes(), threshold=1.2) is True
    assert svc._is_visually_unchanged(blank.tobytes(), different.tobytes(), threshold=1.2) is False
    assert svc._is_visually_unchanged(blank, near_same, threshold=1.2) is True
    assert svc._is_visually_unchanged(blank, different, threshold=1.2) is False
    assert svc._is_visually_unchanged(None, blank.tobytes()) is False

    # 720p aspect-preserving downscale box
    tall = Image.new("RGB", (1200, 1600), (0, 0, 0))
    scaled = _downscale_box(tall, max_width=1280, max_height=720, resample=Image.Resampling.BILINEAR)
    assert scaled.height == 720 and scaled.width == 540

    # Monotonic frame fence & fail-closed after 3 consecutive failures
    s1, t1 = svc._record_capture_success()
    s2, t2 = svc._record_capture_success()
    assert s2 == s1 + 1 and t2 >= t1
    svc._record_capture_failure(RuntimeError("transient 1"))
    svc._record_capture_failure(RuntimeError("transient 2"))
    with pytest.raises(CaptureFenceError):
        svc._record_capture_failure(RuntimeError("persistent 3"))
    # Recovery clears streak
    s3, _t3 = svc._record_capture_success()
    assert s3 == s2 + 1
    svc._record_capture_failure(RuntimeError("transient after reset"))


def test_structured_uia_format_diff_and_set_of_marks() -> None:
    before = [
        {"name": "Save", "type": "button", "x": 100, "y": 50, "w": 60, "h": 30, "accelerator_key": "Ctrl+S", "automation_id": "btnSave"},
        {"name": "Cancel", "type": "button", "x": 200, "y": 50, "w": 60, "h": 30},
    ]
    after = [
        {"name": "Save", "type": "button", "x": 100, "y": 50, "w": 60, "h": 30, "accelerator_key": "Ctrl+S", "automation_id": "btnSave"},
        {"name": "Search", "type": "input", "x": 500, "y": 120, "w": 200, "h": 36, "value": "hello"},
    ]
    controls_line, shortcuts_line = format_uia_context_lines(before)
    assert "#1 Save [button @(100,50) Ctrl+S]" in controls_line
    assert "Shortcuts: Save=Ctrl+S" in shortcuts_line

    diff = compute_uia_diff(before, after)
    assert diff["added"] == ["Search [input]"]
    assert diff["removed"] == ["Cancel [button]"]
    assert diff["changed_count"] == 2
    assert "+1" in diff["summary"] and "-1" in diff["summary"]

    base_img = Image.new("RGB", (400, 300), (240, 240, 240))
    orig_bytes = base_img.tobytes()
    marked = render_set_of_marks(base_img, after)
    assert base_img.tobytes() == orig_bytes  # Original never mutated
    assert marked.tobytes() != orig_bytes


def test_uia_inspector_cache_request_and_fallback() -> None:
    engine = UIAutomationEngine()
    mon = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)

    fake_rect = SimpleNamespace(left=100, top=100, right=260, bottom=140)
    fake_el = MagicMock()
    fake_el.CachedName = "Submit"
    fake_el.CachedControlType = 50000
    fake_el.CachedBoundingRectangle = fake_rect
    fake_el.CachedAutomationId = "btnSubmit"
    fake_el.CachedAcceleratorKey = "Ctrl+Enter"
    fake_el.CachedAccessKey = ""
    fake_el.GetCachedPropertyValue.side_effect = lambda pid: pid in (
        UIA_IS_INVOKE_PATTERN_AVAILABLE_PROPERTY_ID,
        UIA_IS_VALUE_PATTERN_AVAILABLE_PROPERTY_ID,
    )
    fake_coll = MagicMock()
    fake_coll.Length = 1
    fake_coll.GetElement.return_value = fake_el

    fake_req = MagicMock()
    fake_root = MagicMock()
    fake_root.FindAllBuildCache.return_value = fake_coll
    fake_uia = MagicMock()
    fake_uia.CreateCacheRequest.return_value = fake_req
    fake_uia.ElementFromHandle.return_value = fake_root

    with patch.object(engine, "_get_uia", return_value=(MagicMock(), fake_uia)):
        items = engine.inspect_hwnds([("active_window", 42)], mon, include_metadata=True)
    assert len(items) == 1
    assert items[0]["element_id"] == "el_1"
    assert items[0]["name"] == "Submit"
    assert items[0]["accelerator_key"] == "Ctrl+Enter"
    assert items[0]["patterns"] == ["invoke", "value"]
    assert items[0]["pixel_bounds"] == [100, 100, 260, 140]
    assert fake_root.FindAllBuildCache.called

    # Fallback cleanly to FindAll when CreateCacheRequest raises
    fake_el.CurrentName = "OK"
    fake_el.CurrentControlType = 50000
    fake_el.CurrentBoundingRectangle = fake_rect
    fake_el.CurrentAutomationId = "btnOk"
    fake_el.CurrentAcceleratorKey = ""
    fake_el.CurrentAccessKey = ""
    fake_el.GetCurrentPattern.return_value = None
    fake_root.FindAll.return_value = fake_coll
    fake_uia.CreateCacheRequest.side_effect = RuntimeError("no cache")

    with patch.object(engine, "_get_uia", return_value=(MagicMock(), fake_uia)):
        fallback_items = engine.inspect_hwnds([("active_window", 42)], mon, include_metadata=True)
    assert len(fallback_items) == 1 and fallback_items[0]["name"] == "OK"


def test_input_guard_held_modifiers_and_fitts_pacing() -> None:
    guard = InputGuard()
    guard.record_owned_down("key", 0x11)
    guard.record_owned_down("mouse", "left")
    assert guard.get_held_modifiers() == ["key:ctrl", "mouse:left"]
    guard.record_owned_up("mouse", "left")
    assert guard.get_held_modifiers() == ["key:ctrl"]

    ctrl = Win32Controller()
    ctrl.set_action_speed("fast")
    assert ctrl._pacing_timings(1800.0) == (0.0, 0.006, 1)

    ctrl.set_action_speed("balanced")
    assert ctrl._pacing_timings(4.0)[0] == 0.0
    d_short = ctrl._pacing_timings(20.0)[0]
    d_mid = ctrl._pacing_timings(600.0)[0]
    d_long = ctrl._pacing_timings(1800.0)[0]
    assert 0.0 < d_short < d_mid < d_long <= 0.090

    ctrl.set_action_speed("deliberate")
    assert ctrl._pacing_timings(4.0)[0] == 0.0
    assert ctrl._pacing_timings(20.0)[0] < ctrl._pacing_timings(600.0)[0] < ctrl._pacing_timings(1800.0)[0]


def test_overlay_batch_erase_capture_exclusion_and_schema() -> None:
    svc = ScreenOverlayService()
    assert svc.capture_exclusion_status() == {"capture_excluded": False, "error": None}
    mon = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
    with patch.object(svc, "_ensure_started"), patch.object(svc, "_queue_redraw"):
        svc._hwnd = 0  # non-blocking path
        s1 = OverlayShape(kind="rectangle", color=(34, 197, 94), expires_at=None, x=10, y=10, x2=100, y2=100, shape_id="a1")
        s2 = OverlayShape(kind="circle", color=(59, 130, 246), expires_at=None, x=200, y=200, radius=30, shape_id="a2")
        res = svc.add_shapes(mon, [s1, s2], wait_for_paint=False)
        assert res["shape_ids"] == ["a1", "a2"]
        assert svc.active_count() == 2
        rem = svc.remove_shape("a1", wait_for_paint=False)
        assert rem["removed"] is True and svc.active_count() == 1
        assert svc.remove_shape("missing", wait_for_paint=False)["removed"] is False

    # Schema validation
    assert DrawOnScreenArgs(action="erase", shape_id="sh_1").action == "erase"
    assert DrawOnScreenArgs(action="batch", items=[{"action": "circle", "x": 100, "y": 100}]).action == "batch"
    ctrl = Win32Controller(overlay_service=svc)
    with pytest.raises(ValueError, match="Nested action"):
        ctrl.draw_on_screen(DrawOnScreenArgs(action="batch", items=[{"action": "batch"}]))
    with pytest.raises(ValueError, match="shape_id"):
        ctrl.draw_on_screen(DrawOnScreenArgs(action="erase"))

    assert ScreenStreamConfig(fps=4.0, adaptive_fps=True).fps == 4.0


def test_provider_client_pooling_and_media_resolution() -> None:
    clear_pooled_clients()
    try:
        c1 = get_pooled_genai_client("test-key-alpha-1234", api_version="v1")
        c2 = get_pooled_genai_client("test-key-alpha-1234", api_version="v1")
        c3 = get_pooled_genai_client("test-key-beta-5678", api_version="v1")
        assert c1 is c2
        assert c1 is not c3

        # Injected mock client is never pooled
        injected = MagicMock()
        prov = GenerateContentComputerUseProvider(api_key="test-key-alpha-1234", client=injected)
        assert prov._client is injected

        from google.genai import types
        injected.models.generate_content.return_value = SimpleNamespace(
            prompt_feedback=None,
            usage_metadata=None,
            candidates=[
                SimpleNamespace(
                    finish_reason="STOP",
                    content=types.Content(role="model", parts=[types.Part.from_text(text="ok")]),
                )
            ],
        )
        prov.start(
            goal="Check",
            jpeg_bytes=_png_bytes((10, 20, 30)),
            profile=ProviderProfile(
                model="gemini-3.5-flash-lite",
                system_instruction="sys",
                thinking_level="minimal",
                media_resolution="medium",
            ),
            deadline_s=5.0,
        )
        assert prov._config is not None
        assert prov._config.media_resolution == types.MediaResolution.MEDIA_RESOLUTION_MEDIUM

        p_pooled = create_provider("generate", api_key="test-key-alpha-1234")
        assert p_pooled._owns_client is False
        assert p_pooled._client is c1
    finally:
        clear_pooled_clients()


def test_cu_uipi_fail_fast_dedupe_mono_receipts_and_directive_steering(monkeypatch) -> None:
    img_a = _png_bytes((20, 20, 20))
    img_b = _png_bytes((40, 200, 80))

    # 1. UIPI fail-fast on elevated window
    class _ElevatedProv:
        route_name = "generate_cu"
        api_version = "v1"

        def start(self, **_kw) -> ProviderTurn:
            return ProviderTurn(
                provider="generate_cu",
                model="gemini-3.5-flash-lite",
                opaque_cursor=None,
                status="requires_action",
                calls=[ProviderCall(ordinal=0, provider_id="elev_1", name="click", args={"x": 500, "y": 500})],
            )

        def advance(self, **_kw) -> ProviderTurn:
            raise AssertionError("Should fail fast before Turn 2 on UIPI block")

        def close(self) -> None:
            pass

    monkeypatch.setattr("app.computer_use_agent.create_provider", lambda *_a, **_kw: _ElevatedProv())
    ctrl = MagicMock()
    ctrl._abort_event = threading.Event()
    ctrl.input_guard = InputGuard()
    ctrl.screen.get_monitor.return_value = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
    ctrl.screen.capture_jpeg = MagicMock(return_value=SimpleNamespace(base64_jpeg=base64.b64encode(img_a).decode("ascii"), width=320, height=180))
    ctrl._get_active_hwnd.return_value = 100
    ctrl._get_process_name.return_value = "taskmgr.exe"
    ctrl._get_window_title.return_value = "Task Manager"
    ctrl.inspect_ui.return_value = {"elements": []}
    ctrl.mouse_click.side_effect = ElevatedWindowBlockedError("An elevated (Administrator) window blocked input.")

    out_elev = ComputerUseAgent(ctrl)._run_with_route(
        route="generate",
        model="gemini-3.5-flash-lite",
        goal="Click Task Manager",
        api_key="test-key-1234",
        monitor=MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True),
        max_steps=5,
        allow_server_storage=False,
        safety_mode="auto",
        trace=MagicMock(run_id="r_elev", phase_totals_ms={}, logging_healthy=True),
        owner_id="o1",
        request_id="q_elev",
        revision=1,
        deadline_monotonic=1e12,
        checkpoint=None,
        cancel_event=None,
        on_step=None,
        on_confirm=None,
        get_steer_instruction=None,
    )
    assert out_elev.state == "needs_user"
    assert out_elev.stopped_reason == "elevated_window_blocked"

    # 2. Monotonic receipts + duplicate command_id dedupe + non-aborting Directive-ID steering
    advance_batches: list[list] = []

    class _SteerAndDedupeProv:
        route_name = "generate_cu"
        api_version = "v1"

        def __init__(self) -> None:
            self.turn = 0

        def start(self, **_kw) -> ProviderTurn:
            self.turn = 1
            return ProviderTurn(
                provider="generate_cu",
                model="gemini-3.5-flash-lite",
                opaque_cursor=None,
                status="requires_action",
                calls=[
                    ProviderCall(ordinal=0, provider_id="dup_1", name="click", args={"x": 400, "y": 400}),
                    ProviderCall(ordinal=1, provider_id="dup_1", name="click", args={"x": 400, "y": 400}),
                ],
            )

        def advance(self, **kw) -> ProviderTurn:
            self.turn += 1
            advance_batches.append(kw["ordered_results"])
            if self.turn == 2:
                return ProviderTurn(
                    provider="generate_cu",
                    model="gemini-3.5-flash-lite",
                    opaque_cursor=None,
                    status="requires_action",
                    calls=[
                        ProviderCall(ordinal=0, provider_id="steer_1", name="click", args={"x": 100, "y": 100}),
                        ProviderCall(ordinal=1, provider_id="steer_2", name="click", args={"x": 200, "y": 200}),
                    ],
                )
            return ProviderTurn(
                provider="generate_cu",
                model="gemini-3.5-flash-lite",
                opaque_cursor=None,
                status="completed",
                public_text="Done",
            )

        def close(self) -> None:
            pass

    monkeypatch.setattr("app.computer_use_agent.create_provider", lambda *_a, **_kw: _SteerAndDedupeProv())
    ctrl2 = MagicMock()
    ctrl2._abort_event = threading.Event()
    guard2 = InputGuard()
    guard2.record_owned_down("key", 0x10)
    ctrl2.input_guard = guard2
    ctrl2.screen.get_monitor.return_value = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
    frame_idx = {"n": 0}

    def _cap2(**_kw):
        frame_idx["n"] += 1
        data = img_b if frame_idx["n"] >= 2 else img_a
        return SimpleNamespace(base64_jpeg=base64.b64encode(data).decode("ascii"), width=320, height=180)

    ctrl2.screen.capture_jpeg = MagicMock(side_effect=_cap2)
    ctrl2._get_active_hwnd.return_value = 100
    ctrl2._get_process_name.return_value = "notepad.exe"
    ctrl2._get_window_title.return_value = "Notepad"
    ctrl2.inspect_ui.return_value = {"elements": []}
    ctrl2.mouse_click.return_value = {"pixel_x": 768, "pixel_y": 432}

    steer_queue = [None, None, "Switch to Settings instead"]

    def _pop_steer() -> str | None:
        return steer_queue.pop(0) if steer_queue else None

    ComputerUseAgent(ctrl2)._run_with_route(
        route="generate",
        model="gemini-3.5-flash-lite",
        goal="Test dedupe and steer",
        api_key="test-key-1234",
        monitor=MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True),
        max_steps=5,
        allow_server_storage=False,
        safety_mode="auto",
        trace=MagicMock(run_id="r_ds", phase_totals_ms={}, logging_healthy=True),
        owner_id="o1",
        request_id="q_ds",
        revision=1,
        deadline_monotonic=1e12,
        checkpoint=None,
        cancel_event=None,
        on_step=None,
        on_confirm=None,
        get_steer_instruction=_pop_steer,
    )

    assert len(advance_batches) == 2
    first_res, dup_res = advance_batches[0]
    assert first_res.observed["started_mono_us"] <= first_res.observed["finished_mono_us"]
    assert first_res.observed["held_modifiers"] == ["key:shift"]
    assert dup_res.status == "skipped_duplicate"

    steer_res, trailing_res = advance_batches[1]
    assert steer_res.status == "skipped_stale"
    assert steer_res.observed["reason"] == "directive_superseded"
    assert steer_res.observed["user_steering_update"] == "Switch to Settings instead"
    assert trailing_res.status == "skipped_stale"
    assert trailing_res.observed["reason"] == "directive_superseded"


def test_input_arbiter_last_physical_input_mono_us() -> None:
    arb = InputArbiter()
    arb.set_agent_active(True)
    arb.process_mouse_event(msg=WM_LBUTTONDOWN, x=10, y=10, flags=0, now_mono=12.5)
    assert arb.last_physical_input_mono_us == 12_500_000
    assert arb.get_state().last_physical_input_mono_us == 12_500_000
    arb.process_key_event(msg=WM_KEYDOWN, vk_code=65, flags=0, now_mono=13.25)
    assert arb.last_physical_input_mono_us == 13_250_000


def test_ws_disconnect_clears_overlay_and_releases_owned_inputs() -> None:
    import os

    with patch.object(runtime.overlay, "clear") as mock_clear, \
         patch.object(runtime.run_manager.input_guard, "release_all_owned") as mock_rel:
        with TestClient(app) as client:
            cap = os.environ["PILL_BRIDGE_CAPABILITY"]
            with client.websocket_connect(
                "/ws/control",
                headers={"origin": "http://127.0.0.1:8765", "X-Pill-Capability": cap},
            ) as ws:
                ready = ws.receive_json()
                assert ready["type"] == "bridge_ready"
                assert "overlay_capture_excluded" in ready
        assert mock_clear.called
        assert mock_rel.called
