"""Phase 0 tests: canonical truthful outcomes, failure modes, and allowlisted RunTrace logging."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import threading
from unittest.mock import MagicMock, patch

from google.genai import types

from app.computer_use_agent import ComputerUseAgent
from app.main import BridgeRuntime
from app.outcomes import extract_provider_diagnostic, scrub_sensitive_text
from app.schemas import ToolExecutionRequest
from app.trace import RunTrace, _JsonlLogSink
from app.win32_controller import Win32Controller


def _make_stub_controller(changing_frames: bool = True) -> Win32Controller:
    ctrl = Win32Controller()
    counter = {"n": 0}

    def fake_rgb(**_kwargs):
        from PIL import Image
        return Image.new("RGB", (320, 180), ((counter["n"] * 60 if changing_frames else 0),) * 3)

    def fake_capture(**_kwargs):
        import io
        buf = io.BytesIO()
        fake_rgb().save(buf, format="PNG")
        return MagicMock(base64_jpeg=base64.b64encode(buf.getvalue()).decode("ascii"), width=320, height=180, capture_ms=12.0)

    def fake_click(*_args, **_kwargs):
        counter["n"] += 1
        return {"clicked": True, "pixel_x": 720, "pixel_y": 405}

    ctrl.screen.capture_jpeg = MagicMock(side_effect=fake_capture)  # type: ignore[method-assign]
    ctrl.screen.capture_rgb_image = MagicMock(side_effect=fake_rgb)  # type: ignore[method-assign]
    ctrl.independent_pointer_action = MagicMock(return_value=None)  # type: ignore[method-assign]
    ctrl.uia.element_from_point = MagicMock(return_value=None)  # type: ignore[method-assign]
    ctrl.mouse_click = MagicMock(side_effect=fake_click)  # type: ignore[method-assign]
    ctrl.release_all_modifiers = MagicMock()  # type: ignore[method-assign]
    ctrl._get_active_hwnd = MagicMock(return_value=0)  # type: ignore[method-assign]
    ctrl._get_window_title = MagicMock(return_value="Fixture Window")  # type: ignore[method-assign]
    return ctrl


def _mk_reply(parts: list[types.Part], finish_reason: types.FinishReason = types.FinishReason.STOP) -> MagicMock:
    r = MagicMock()
    r.prompt_feedback = None
    r.usage_metadata = None
    r.candidates = [MagicMock(finish_reason=finish_reason, content=types.Content(role="model", parts=parts))]
    return r


def _mk_client(side_effect):
    client = MagicMock()
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    client.models.generate_content.side_effect = side_effect
    return client


def test_phase0_error_after_one_click_is_truthful_failure() -> None:
    ctrl = _make_stub_controller(changing_frames=True)
    agent = ComputerUseAgent(ctrl)

    class FakeApiError(RuntimeError):
        code = 429
        status = "RESOURCE_EXHAUSTED"
        message = "Rate limit hit for AIzaSySecretKey1234567890abcdef"
        response = MagicMock(status_code=429, headers={"retry-after": "15", "x-request-id": "req-abc-1"})

    turn1 = _mk_reply([types.Part(function_call=types.FunctionCall(id="c1", name="click", args={"x": 500, "y": 500, "intent": "Click button"}))])
    fake_client = _mk_client([turn1, FakeApiError("boom")])

    with patch("app.providers.generate_cu.genai.Client", return_value=fake_client):
        res = agent.run(goal="Draw elephant", api_key="AIzaSySecretKey1234567890abcdef")

    assert res.ok is False and res.completed is False
    assert res.state == "failed"
    assert res.issued_mutations == 1
    assert res.verified_actions == 1
    assert res.diagnostic is not None
    assert res.diagnostic.http_status == 429
    assert res.diagnostic.retry_after_ms == 15000
    assert res.diagnostic.request_id_from_provider == "req-abc-1"
    assert "AIzaSySecret" not in (res.safe_error or "")

    # Also verify BridgeRuntime returns ok=False and preserves data + error!
    rt = BridgeRuntime()
    rt.computer_use = agent
    fake_client2 = _mk_client([turn1, FakeApiError("boom")])
    with patch("app.providers.generate_cu.genai.Client", return_value=fake_client2):
        tool_res = rt.execute_computer_use_sync(
            ToolExecutionRequest(
                request_id="req1",
                tool_name="computer_use",
                args={"goal": "Draw elephant"},
                api_key="AIzaSySecretKey1234567890abcdef",
            )
        )
    assert tool_res.ok is False
    assert tool_res.error is not None and "AIzaSySecret" not in tool_res.error
    assert tool_res.data["state"] == "failed" and tool_res.data["completed"] is False
    assert tool_res.image_base64 is None  # no blind terminal frame forwarding


def test_phase0_empty_truncated_needs_user_denied_cancelled_and_unknown_action() -> None:
    # 1. Empty model output -> failed (NEVER succeeded!)
    ctrl = _make_stub_controller()
    agent = ComputerUseAgent(ctrl)
    with patch("app.providers.generate_cu.genai.Client", return_value=_mk_client([_mk_reply([types.Part.from_text(text="   ")])])):
        r_empty = agent.run(goal="Do something", api_key="AIzaSyUnitTestKey123456789")
    assert r_empty.ok is False and r_empty.state == "failed" and r_empty.stopped_reason == "empty_model_output"

    # 2. Truncated MAX_TOKENS output -> failed/partial
    with patch(
        "app.providers.generate_cu.genai.Client",
        return_value=_mk_client([_mk_reply([types.Part.from_text(text="Partial text")], finish_reason=types.FinishReason.MAX_TOKENS)]),
    ):
        r_trunc = agent.run(goal="Do something", api_key="AIzaSyUnitTestKey123456789")
    assert r_trunc.ok is False and r_trunc.stopped_reason == "truncated_output"

    # 3. Choice needed / login prompt -> needs_user
    with patch(
        "app.providers.generate_cu.genai.Client",
        return_value=_mk_client([_mk_reply([types.Part.from_text(text="Which friend would you like to challenge?")])]),
    ):
        r_choice = agent.run(goal="Send match", api_key="AIzaSyUnitTestKey123456789")
    assert r_choice.ok is False and r_choice.state == "needs_user"

    # 4. Unsupported call -> NOT counted as verified_action -> cannot blindly succeed!
    turn_bad = _mk_reply([types.Part(function_call=types.FunctionCall(id="c1", name="fly_to_mars", args={"x": 1}))])
    turn_end = _mk_reply([types.Part.from_text(text="Done flying to Mars.")])
    with patch("app.providers.generate_cu.genai.Client", return_value=_mk_client([turn_bad, turn_end])):
        r_unknown = agent.run(goal="Fly", api_key="AIzaSyUnitTestKey123456789")
    assert r_unknown.ok is False
    assert r_unknown.actions[0].status == "unknown_action"
    assert r_unknown.verified_actions == 0

    # 5. Denial on safety_decision -> denied
    turn_confirm = _mk_reply([
        types.Part(
            function_call=types.FunctionCall(
                id="c1",
                name="click",
                args={"x": 500, "y": 500, "safety_decision": {"decision": "require_confirmation", "explanation": "Send invite"}},
            )
        )
    ])
    with patch("app.providers.generate_cu.genai.Client", return_value=_mk_client([turn_confirm])):
        r_denied = agent.run(goal="Send invite", api_key="AIzaSyUnitTestKey123456789", on_confirm=lambda *_: False)
    assert r_denied.ok is False and r_denied.state == "denied"

    # 6. Cancellation -> cancelled
    cancel_ev = threading.Event()
    cancel_ev.set()
    with patch("app.providers.generate_cu.genai.Client", return_value=_mk_client([])):
        r_cancel = agent.run(goal="Cancel", api_key="AIzaSyUnitTestKey123456789", cancel_event=cancel_ev)
    assert r_cancel.ok is False and r_cancel.state == "cancelled"

    # 7. Intermediate action + STOP text without independent goal oracle -> truthful partial (no unearned success!)
    turn_ok = _mk_reply([types.Part(function_call=types.FunctionCall(id="c1", name="click", args={"x": 500, "y": 500}))])
    turn_done = _mk_reply([types.Part.from_text(text="Clicked the Play a Friend button.")])
    with patch("app.providers.generate_cu.genai.Client", return_value=_mk_client([turn_ok, turn_done])):
        r_ok = agent.run(goal="Click Play a Friend", api_key="AIzaSyUnitTestKey123456789")
    assert r_ok.state == "partial" and r_ok.ok is False and r_ok.verified_actions == 1


def test_phase0_trace_allowlist_and_secret_scrubbing(tmp_path: Path) -> None:
    log_path = tmp_path / "cu.jsonl"
    sink = _JsonlLogSink(log_path)
    trace = RunTrace(model="gemini-3.5-flash-lite", mode="native_computer_use", sink=sink, extra_secrets=("super-secret-token-xyz",))
    trace.emit(
        "response",
        turn=1,
        http_status=400,
        safe_message="Bad auth Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdef12345 and super-secret-token-xyz",
        # Disallowed fields MUST be dropped by allowlist!
        api_key="AIzaSyShouldNeverBeWritten123456",
        raw_prompt="my private banking password",
        base64="AAAA" * 30,
        window_title="My Secret Doc",
    )
    lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    obj = json.loads(lines[0])
    assert "api_key" not in obj and "raw_prompt" not in obj and "base64" not in obj and "window_title" not in obj
    assert "super-secret-token-xyz" not in obj["safe_message"]
    assert "eyJhbGci" not in obj["safe_message"]
    assert scrub_sensitive_text("https://api.example.com?key=abc123def&x=1").endswith("key=[REDACTED]&x=1")
    diag = extract_provider_diagnostic(TimeoutError("connect timed out"))
    assert diag.error_code == "timeout" and diag.retryable is True
