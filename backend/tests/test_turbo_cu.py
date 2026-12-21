"""Tests for v0.7.0 Turbo Adaptive Computer Use optimizations."""

from __future__ import annotations

import base64
import io
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

from PIL import Image

from app.computer_use_agent import ComputerUseAgent
from app.providers.base import ProviderCall, ProviderTurn, ProviderUsage
from app.providers.generate_cu import GenerateContentComputerUseProvider
from app.schemas import MonitorInfo


def _png_bytes(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 180), color).save(buf, format="PNG")
    return buf.getvalue()


def test_generate_cu_set_thinking_level_updates_config_in_place() -> None:
    fake_client = MagicMock()
    provider = GenerateContentComputerUseProvider(api_key="test-key-1234", client=fake_client)
    from google.genai import types
    from app.providers.base import ProviderProfile

    fake_reply = SimpleNamespace(
        prompt_feedback=None,
        usage_metadata=None,
        candidates=[
            SimpleNamespace(
                finish_reason="STOP",
                content=types.Content(role="model", parts=[types.Part.from_text(text="Waiting")]),
            )
        ],
    )
    fake_client.models.generate_content.return_value = fake_reply
    provider.start(
        goal="test",
        jpeg_bytes=_png_bytes((255, 255, 255)),
        profile=ProviderProfile(model="gemini-3.5-flash-lite", system_instruction="sys", thinking_level="low"),
        deadline_s=10.0,
    )
    assert provider._config is not None
    assert provider._config.thinking_config.thinking_level == types.ThinkingLevel.LOW
    hist_before = provider.history_length

    provider.set_thinking_level("medium")
    assert provider._config.thinking_config.thinking_level == types.ThinkingLevel.MEDIUM
    assert provider.history_length == hist_before


def test_turbo_cu_escalates_thinking_on_unverified_and_recovers(monkeypatch) -> None:
    thinking_changes: list[str] = []
    img_white = _png_bytes((255, 255, 255))
    img_blue = _png_bytes((40, 120, 240))

    class _FakeProvider:
        route_name = "generate_cu"
        api_version = "v1"

        def __init__(self) -> None:
            self.step = 0

        def set_thinking_level(self, lvl: str) -> None:
            thinking_changes.append(lvl)

        def start(self, **_kwargs) -> ProviderTurn:
            self.step += 1
            return ProviderTurn(
                provider="generate_cu",
                model="gemini-3.5-flash-lite",
                opaque_cursor=None,
                status="requires_action",
                calls=[ProviderCall(ordinal=0, provider_id="c1", name="click", args={"x": 500, "y": 500})],
                usage=ProviderUsage(input_tokens=1000, cached_tokens=400, output_tokens=50, thinking_tokens=20),
                duration_ms=420.0,
            )

        def advance(self, **_kwargs) -> ProviderTurn:
            self.step += 1
            if self.step == 2:
                return ProviderTurn(
                    provider="generate_cu",
                    model="gemini-3.5-flash-lite",
                    opaque_cursor=None,
                    status="requires_action",
                    calls=[ProviderCall(ordinal=0, provider_id="c2", name="click", args={"x": 600, "y": 600})],
                    usage=ProviderUsage(input_tokens=1200, cached_tokens=800, output_tokens=50, thinking_tokens=25),
                    duration_ms=390.0,
                )
            return ProviderTurn(
                provider="generate_cu",
                model="gemini-3.5-flash-lite",
                opaque_cursor=None,
                status="completed",
                public_text="Done",
                calls=[],
            )

        def close(self) -> None:
            pass

    monkeypatch.setattr("app.computer_use_agent.create_provider", lambda *_a, **_kw: _FakeProvider())

    state = {"clicks": 0}

    def _click_mock(*_a, **_kw):
        state["clicks"] += 1
        return {"pixel_x": 960, "pixel_y": 540}

    def _cap_mock(**_kw):
        # First click produces zero change (white->white => escalate to MEDIUM)
        # Second click produces visual change (white->blue => recover to LOW)
        b = img_blue if state["clicks"] >= 2 else img_white
        return SimpleNamespace(base64_jpeg=base64.b64encode(b).decode("ascii"), width=320, height=180)

    controller = MagicMock()
    controller._abort_event = threading.Event()
    controller.input_guard = None
    controller.screen.get_monitor.return_value = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
    controller.screen.capture_jpeg = MagicMock(side_effect=_cap_mock)
    controller._get_active_hwnd.return_value = 100
    controller._get_process_name.return_value = "notepad.exe"
    controller._get_window_title.return_value = "Untitled"
    controller.inspect_ui.return_value = {"elements": []}
    controller.mouse_click = MagicMock(side_effect=_click_mock)

    telemetry_events: list[dict] = []
    agent = ComputerUseAgent(controller)
    agent._run_with_route(
        route="generate",
        model="gemini-3.5-flash-lite",
        goal="Click button",
        api_key="test-key-1234",
        monitor=MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True),
        max_steps=5,
        allow_server_storage=False,
        safety_mode="auto",
        speed_mode="turbo",
        trace=MagicMock(run_id="r1", phase_totals_ms={}, logging_healthy=True),
        owner_id="o1",
        request_id="q1",
        revision=1,
        deadline_monotonic=1e12,
        checkpoint=None,
        cancel_event=None,
        on_step=lambda ev: telemetry_events.append(ev) if ev.get("phase") == "telemetry" else None,
        on_confirm=None,
        get_steer_instruction=None,
    )

    # First click had zero visual delta (white -> white) => escalated to MEDIUM!
    # Second click changed screen (white -> blue) => recovered back to turbo base (MINIMAL)!
    assert thinking_changes[0] == "medium"
    assert "minimal" in thinking_changes[1:]
    assert len(telemetry_events) >= 2
    assert telemetry_events[0]["cached_tokens"] == 400
