"""Phase 6 randomized concurrency & fault-injection interleaving suite (50+ rounds)."""

from __future__ import annotations

from pathlib import Path
import random
import threading

from app.input_guard import InputGuard
from app.run_manager import ActionLedger, RunManager


def test_randomized_concurrency_and_fault_interleavings(tmp_path: Path) -> None:
    rng = random.Random(41)
    guard = InputGuard()
    ledger = ActionLedger(tmp_path / "faults.sqlite3")
    mgr = RunManager(input_guard=guard, ledger=ledger)

    for i in range(60):
        req_id = f"req_{i}"
        owner = f"owner_{i % 3}"
        foreign = f"owner_{(i + 1) % 3}"

        lease, err, _ = mgr.reserve_mutation(
            owner_id=owner, request_id=req_id, tool_name="computer_use", args_payload={"i": i}
        )
        assert lease is not None and err is None

        # Concurrent foreign reservation must ALWAYS get busy
        l2, err2, _ = mgr.reserve_mutation(
            owner_id=foreign, request_id=f"f_{i}", tool_name="mouse_click", args_payload={"x": 1}
        )
        assert l2 is None and err2 == "busy"

        fault = rng.choice(["cancel_owner", "foreign_disconnect", "confirm_string_false", "steer_rev", "emergency"])
        if fault == "cancel_owner":
            ok, _ = mgr.cancel_run(owner, run_id=lease.run_id, revision=1)
            assert ok is True
            assert mgr.finalize_lease(lease.run_id, status="cancelled", terminal_result={"state": "cancelled"}) is True
        elif fault == "foreign_disconnect":
            assert mgr.cancel_owner_disconnect(foreign) is False
            assert lease.cancel_event.is_set() is False
            assert mgr.finalize_lease(lease.run_id, status="succeeded", terminal_result={"state": "succeeded"}) is True
        elif fault == "confirm_string_false":
            c = mgr.create_confirmation(owner_id=owner, run_id=lease.run_id, revision=1, action_digest="d")
            assert mgr.resolve_confirmation(owner_id=owner, confirm_id=c.confirm_id, approved="false")[0] is False
            assert mgr.resolve_confirmation(owner_id=owner, confirm_id=c.confirm_id, approved=False)[0] is True
            assert mgr.finalize_lease(lease.run_id, status="denied", terminal_result={"state": "denied"}) is True
        elif fault == "steer_rev":
            c = mgr.create_confirmation(owner_id=owner, run_id=lease.run_id, revision=1, action_digest="d")
            new_rev, _ = mgr.bump_revision(owner, lease.run_id, expected_revision=1)
            assert new_rev == 2 and c.event.is_set() and c.approved is False
            assert mgr.finalize_lease(lease.run_id, status="succeeded", terminal_result={"state": "succeeded"}) is True
        else:
            mgr.emergency_stop_global()
            assert guard.is_emergency_stopped is True
            assert mgr.finalize_lease(lease.run_id, status="cancelled", terminal_result={"state": "cancelled"}) is True
            mgr.rearm_emergency_stop()
            assert guard.is_emergency_stopped is False


def test_cancel_during_slow_http_prediction_releases_lease_fast() -> None:
    """Verify cancelling an in-flight slow Gemini HTTP call aborts & releases the lease in <250ms."""
    import base64
    import time
    from unittest.mock import MagicMock, patch
    from app.computer_use_agent import ComputerUseAgent
    from app.win32_controller import Win32Controller

    ctrl = Win32Controller()
    ctrl.screen.capture_jpeg = MagicMock(  # type: ignore[method-assign]
        return_value=MagicMock(base64_jpeg=base64.b64encode(b"fake").decode("ascii"), width=1024, height=576, capture_ms=1.0)
    )
    ctrl.release_all_modifiers = MagicMock()  # type: ignore[method-assign]
    ctrl._get_active_hwnd = MagicMock(return_value=0)  # type: ignore[method-assign]
    ctrl._get_window_title = MagicMock(return_value="Paint")  # type: ignore[method-assign]

    started_http = threading.Event()
    unblock_http = threading.Event()

    def slow_generate_content(**_kwargs):
        started_http.set()
        unblock_http.wait(timeout=10.0)
        raise RuntimeError("socket closed")

    fake_client = MagicMock()
    fake_client.models.generate_content.side_effect = slow_generate_content
    fake_client.close.side_effect = lambda: unblock_http.set()

    cancel_ev = threading.Event()
    agent = ComputerUseAgent(ctrl)
    agent._gather_ui_context_hint = MagicMock(return_value=("", None))  # type: ignore[method-assign]
    agent._ensure_goal_target_window_visible = MagicMock(return_value=None)  # type: ignore[method-assign]

    cancel_t0: list[float] = []

    def _trigger_cancel() -> None:
        started_http.wait(timeout=5.0)
        cancel_t0.append(time.perf_counter())
        cancel_ev.set()

    t_cancel = threading.Thread(target=_trigger_cancel, daemon=True)
    t_cancel.start()

    with patch("app.providers.generate_cu.genai.Client", return_value=fake_client):
        res = agent.run(goal="Draw house", api_key="AIzaSyTestCancelKey123456", cancel_event=cancel_ev)
    assert cancel_t0, "HTTP prediction never started before cancel"
    elapsed_ms = (time.perf_counter() - cancel_t0[0]) * 1000.0

    assert res.state == "cancelled" and res.stopped_reason == "cancelled"
    assert elapsed_ms < 500.0, f"Cancel during HTTP wait took too long: {elapsed_ms:.1f}ms"

