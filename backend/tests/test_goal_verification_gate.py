"""Tests for Hybrid 2-Tier Goal Verification, 1-shot safe recovery, and Anti-Lying Truth Gate (v1.10.0)."""

from __future__ import annotations

import base64
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PIL import Image

from app.computer_use_agent import ComputerUseAgent
from app.goal_verifier import VisualGoalJudgment, build_truth_gate, is_destructive_or_submit_goal
from app.providers.base import ProviderCall, ProviderTurn, ProviderUsage
from app.win32_controller import Win32Controller


def _mock_controller() -> Win32Controller:
    ctrl = Win32Controller()
    counter = {"n": 0}

    def fake_rgb(**_kwargs):
        return Image.new("RGB", (320, 180), ((counter["n"] * 70) % 255,) * 3)

    def fake_capture(**_kwargs):
        buf = BytesIO()
        fake_rgb().save(buf, format="PNG")
        return SimpleNamespace(base64_jpeg=base64.b64encode(buf.getvalue()).decode("ascii"), width=320, height=180, capture_ms=10.0)

    def fake_click(*_args, **_kwargs):
        counter["n"] += 1
        return {"clicked": True, "pixel_x": 500, "pixel_y": 500}

    def fake_hotkey(*_args, **_kwargs):
        counter["n"] += 1
        return {"pressed": ["ctrl", "s"]}

    ctrl.screen.capture_jpeg = MagicMock(side_effect=fake_capture)  # type: ignore[method-assign]
    ctrl.screen.capture_rgb_image = MagicMock(side_effect=fake_rgb)  # type: ignore[method-assign]
    ctrl.independent_pointer_action = MagicMock(return_value=None)  # type: ignore[method-assign]
    ctrl.uia.element_from_point = MagicMock(return_value=None)  # type: ignore[method-assign]
    ctrl.uia.inspect_hwnds = MagicMock(return_value=[])  # type: ignore[method-assign]
    ctrl.mouse_click = MagicMock(side_effect=fake_click)  # type: ignore[method-assign]
    ctrl.keyboard_hotkey = MagicMock(side_effect=fake_hotkey)  # type: ignore[method-assign]
    ctrl.release_all_modifiers = MagicMock()  # type: ignore[method-assign]
    ctrl._get_active_hwnd = MagicMock(return_value=0)  # type: ignore[method-assign]
    ctrl._get_window_title = MagicMock(return_value="Editor")  # type: ignore[method-assign]
    ctrl.list_windows = MagicMock(return_value=[])  # type: ignore[method-assign]
    return ctrl


def _fake_provider(turns: list[ProviderTurn]) -> MagicMock:
    prov = MagicMock()
    prov.route_name = "generate_cu"
    prov.api_version = "v1"
    it = iter(turns)
    prov.start.side_effect = lambda **_kw: next(it)
    prov.advance.side_effect = lambda **_kw: next(it)
    return prov


def test_truth_gate_and_destructive_detector() -> None:
    gate_ok = build_truth_gate(verified=True, state="succeeded", observed_evidence="File saved.")
    assert gate_ok["verified"] is True
    assert gate_ok["claim_done_allowed"] is True

    gate_partial = build_truth_gate(verified=True, state="partial", observed_evidence="Dialog still open.")
    assert gate_partial["verified"] is False
    assert gate_partial["claim_done_allowed"] is False

    assert is_destructive_or_submit_goal("Send email to boss") is True
    assert is_destructive_or_submit_goal("Delete all old downloads") is True
    assert is_destructive_or_submit_goal("Switch Notepad to dark theme") is False


def test_cu_visual_verifier_triggers_one_safe_recovery_then_succeeds() -> None:
    ctrl = _mock_controller()
    agent = ComputerUseAgent(ctrl)

    turns = [
        # Turn 1: agent clicks once
        ProviderTurn(
            provider="generate_cu",
            model="gemini-3.5-flash-lite",
            opaque_cursor=None,
            status="requires_action",
            calls=[ProviderCall(ordinal=0, provider_id="c1", name="click_at", args={"x": 500, "y": 500})],
            public_text="",
            usage=ProviderUsage(),
        ),
        # Turn 2: agent prematurely claims done
        ProviderTurn(
            provider="generate_cu",
            model="gemini-3.5-flash-lite",
            opaque_cursor=None,
            status="completed",
            calls=[],
            public_text="Done, dark mode is enabled.",
            usage=ProviderUsage(),
        ),
        # Turn 3 (Recovery attempt 1/1): agent presses toggle hotkey
        ProviderTurn(
            provider="generate_cu",
            model="gemini-3.5-flash-lite",
            opaque_cursor=None,
            status="requires_action",
            calls=[ProviderCall(ordinal=0, provider_id="c2", name="key_combination", args={"keys": "Ctrl+S"})],
            public_text="",
            usage=ProviderUsage(),
        ),
        # Turn 4: agent finishes after recovery
        ProviderTurn(
            provider="generate_cu",
            model="gemini-3.5-flash-lite",
            opaque_cursor=None,
            status="completed",
            calls=[],
            public_text="Dark mode is now visibly active.",
            usage=ProviderUsage(),
        ),
    ]
    prov = _fake_provider(turns)

    judgments = iter(
        [
            VisualGoalJudgment(
                satisfied=False,
                confidence=0.9,
                observed_evidence="Theme toggle is still set to Light.",
                missing_steps=["Click the Dark theme option."],
            ),
            VisualGoalJudgment(
                satisfied=True,
                confidence=0.95,
                observed_evidence="Dark theme is visibly active on screen.",
                missing_steps=[],
            ),
        ]
    )

    with patch("app.computer_use_agent.create_provider", return_value=prov):
        out = agent.run(
            goal="Switch Editor to Dark theme",
            api_key="test-fake-key-12345678",
            max_steps=8,
            visual_judge_fn=lambda **_kw: next(judgments),
        )

    assert out.state == "succeeded"
    assert out.ok is True
    assert out.recovery_attempts == 1
    d = out.to_dict()
    assert d["truth_gate"]["verified"] is True
    assert d["truth_gate"]["claim_done_allowed"] is True
    assert "Dark theme is visibly active" in d["verification_evidence"]


def test_cu_visual_verifier_blocks_retry_on_destructive_goal_and_refuses_false_done() -> None:
    ctrl = _mock_controller()
    agent = ComputerUseAgent(ctrl)

    turns = [
        ProviderTurn(
            provider="generate_cu",
            model="gemini-3.5-flash-lite",
            opaque_cursor=None,
            status="requires_action",
            calls=[ProviderCall(ordinal=0, provider_id="c1", name="click_at", args={"x": 500, "y": 500})],
            public_text="",
            usage=ProviderUsage(),
        ),
        ProviderTurn(
            provider="generate_cu",
            model="gemini-3.5-flash-lite",
            opaque_cursor=None,
            status="completed",
            calls=[],
            public_text="Done, email sent!",
            usage=ProviderUsage(),
        ),
    ]
    prov = _fake_provider(turns)
    judge_calls = 0

    def _reject_judge(**_kw) -> VisualGoalJudgment:
        nonlocal judge_calls
        judge_calls += 1
        return VisualGoalJudgment(
            satisfied=False,
            confidence=0.88,
            observed_evidence="Compose window is still open; Sent confirmation not visible.",
            missing_steps=["Confirm whether the email was sent."],
        )

    with patch("app.computer_use_agent.create_provider", return_value=prov):
        out = agent.run(
            goal="Send email to Alex",
            api_key="test-fake-key-12345678",
            safety_mode="auto",
            max_steps=8,
            visual_judge_fn=_reject_judge,
        )

    # Destructive/submit goal MUST NOT auto-retry (avoid duplicate sends!) and MUST NOT claim done!
    assert judge_calls == 1
    assert out.recovery_attempts == 0
    assert out.state == "partial"
    assert out.ok is False
    assert out.stopped_reason == "goal_verification_failed"
    d = out.to_dict()
    assert d["claim_done_allowed"] is False
    assert d["truth_gate"]["claim_done_allowed"] is False
    assert "Compose window is still open" in d["summary"]
