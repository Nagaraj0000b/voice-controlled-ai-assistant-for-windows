"""Unit tests for hardened computer_use_agent.py helpers, cancel wakeups, and telemetry (v1.17.25)."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app import computer_use_agent as cua


def test_normalize_coord_and_key_tokens_edge_cases() -> None:
    assert cua.normalize_coord(float("nan"), 1920) == 500
    assert cua.normalize_coord(float("inf"), 1920) == 500
    assert cua.normalize_coord(True, 1920) == 500
    assert cua.normalize_coord(500, 1920) == 500
    assert cua.normalize_coord(1920, 1920) == 1000

    assert cua.normalize_key_tokens("Ctrl++") == ["ctrl", "plus"]
    assert cua.normalize_key_tokens("+") == ["plus"]
    assert cua.normalize_key_tokens("Ctrl+Shift+L") == ["ctrl", "shift", "l"]


def test_interruptible_sleep_wakes_immediately_and_emit_step_isolates_errors() -> None:
    ctrl = MagicMock()
    ctrl._abort_event = threading.Event()
    agent = cua.ComputerUseAgent(ctrl)

    # Cancel wakes _interruptible_sleep immediately instead of waiting full duration
    cancel = threading.Event()
    t = threading.Timer(0.015, cancel.set)
    t.start()
    try:
        t0 = time.perf_counter()
        ok = agent._interruptible_sleep(1.5, cancel)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
    finally:
        t.cancel()
        t.join()
    assert ok is False and elapsed_ms < 200.0

    # Broken on_step callback must NOT raise into the execution loop
    def _broken_cb(_payload):
        raise RuntimeError("ws disconnected")

    agent._emit_step(_broken_cb, {"phase": "thinking"})
    assert agent.debug_snapshot()["stats"]["step_callback_errors"] == 1
    assert "ComputerUseAgent" in agent.format_debug_report()


def test_sol_regression_invariants_and_route_health_snapshot() -> None:
    cua.clear_route_health_cache()
    cua._mark_route_unhealthy("generate", cua.DEFAULT_COMPUTER_USE_MODEL, "provider_5xx")
    health = cua.route_health_snapshot()
    assert f"generate:{cua.DEFAULT_COMPUTER_USE_MODEL}" in health
    cua.clear_route_health_cache()
    assert cua.route_health_snapshot() == {}

    # Sol regression checks: cancel between focus and typing + no standalone mouse_down
    ctrl = MagicMock()
    ctrl._abort_event = threading.Event()
    cancel = threading.Event()
    ctrl.mouse_click.side_effect = lambda *a, **kw: cancel.set()
    agent = cua.ComputerUseAgent(ctrl)
    monitor = SimpleNamespace(index=1, left=0, top=0, width=1920, height=1080)

    agent._execute_action("type_text_at", {"text": "fixture", "x": 250, "y": 250}, monitor, cancel)
    assert not ctrl.keyboard_type.called

    agent._execute_action("mouse_down", {"x": 250, "y": 250}, monitor, threading.Event())
    assert not ctrl.mouse_button_hold.called
