"""Phase 1 tests: exclusive mutation lease, scoped owner cancel, SQLite action ledger, strict approvals, and stop fencing."""

from __future__ import annotations

from pathlib import Path
import threading
import time

from app.input_guard import InputFenceRevokedError, InputGuard, split_utf16_safe_chunks
from app.run_manager import ActionLedger, RunManager


def test_single_owner_mutation_lease_and_scoped_disconnect(tmp_path: Path) -> None:
    guard = InputGuard()
    ledger = ActionLedger(tmp_path / "runs.sqlite3")
    mgr = RunManager(input_guard=guard, ledger=ledger)

    # Owner A reserves the exclusive desktop mutation lease
    lease_a, err_a, dup_a = mgr.reserve_mutation(
        owner_id="owner_A", request_id="req_1", tool_name="computer_use", args_payload={"goal": "open friends"}
    )
    assert lease_a is not None and err_a is None and dup_a is None

    # Owner B attempting concurrent mutation gets `busy`
    lease_b, err_b, _ = mgr.reserve_mutation(
        owner_id="owner_B", request_id="req_2", tool_name="mouse_click", args_payload={"x": 100, "y": 100}
    )
    assert lease_b is None and err_b == "busy"

    # Owner B CANNOT cancel Owner A's run (neither explicitly nor by disconnecting!)
    ok_cancel, reason = mgr.cancel_run("owner_B", run_id=lease_a.run_id)
    assert ok_cancel is False and reason == "forbidden_owner"
    assert mgr.cancel_owner_disconnect("owner_B") is False
    assert lease_a.cancel_event.is_set() is False

    # Owner A CAN cancel its own run cleanly
    ok_cancel_a, reason_a = mgr.cancel_run("owner_A", run_id=lease_a.run_id, revision=1)
    assert ok_cancel_a is True and reason_a == "accepted"
    assert lease_a.cancel_event.is_set() is True

    # Finalize via single CAS transition
    assert mgr.finalize_lease(lease_a.run_id, status="cancelled", terminal_result={"state": "cancelled"}) is True
    assert mgr.finalize_lease(lease_a.run_id, status="succeeded", terminal_result={"state": "succeeded"}) is False


def test_strict_boolean_bound_confirmations_and_emergency_rearm(tmp_path: Path) -> None:
    guard = InputGuard()
    mgr = RunManager(input_guard=guard, ledger=ActionLedger(tmp_path / "runs.sqlite3"))

    lease, _, _ = mgr.reserve_mutation(
        owner_id="owner_A", request_id="req_c1", tool_name="computer_use", args_payload={"goal": "invite"}
    )
    assert lease is not None
    conf = mgr.create_confirmation(
        owner_id="owner_A", run_id=lease.run_id, revision=1, action_digest="abc", ttl_seconds=10.0
    )

    # Non-boolean string `"false"` MUST BE REJECTED!
    ok_str, r_str = mgr.resolve_confirmation(owner_id="owner_A", confirm_id=conf.confirm_id, approved="false")
    assert ok_str is False and r_str == "non_boolean_approval"

    # Foreign owner MUST BE REJECTED!
    ok_for, r_for = mgr.resolve_confirmation(owner_id="owner_B", confirm_id=conf.confirm_id, approved=True)
    assert ok_for is False and r_for == "forbidden_owner"

    # Stale revision MUST BE REJECTED!
    ok_rev, r_rev = mgr.resolve_confirmation(owner_id="owner_A", confirm_id=conf.confirm_id, approved=True, revision=99)
    assert ok_rev is False and r_rev == "stale_revision"

    # Valid strict boolean resolves once; second attempt rejected (single-use)
    ok_yes, r_yes = mgr.resolve_confirmation(owner_id="owner_A", confirm_id=conf.confirm_id, approved=True, revision=1)
    assert ok_yes is True and r_yes == "approved"
    ok_dup, r_dup = mgr.resolve_confirmation(owner_id="owner_A", confirm_id=conf.confirm_id, approved=False, revision=1)
    assert ok_dup is False and r_dup == "already_resolved"

    mgr.finalize_lease(lease.run_id, status="succeeded", terminal_result={"state": "succeeded"})

    # Emergency stop latches until explicit re-arm!
    es = mgr.emergency_stop_global()
    assert es["emergency"] is True
    l_blocked, err_es, _ = mgr.reserve_mutation(
        owner_id="owner_A", request_id="req_after_es", tool_name="mouse_click", args_payload={"x": 10, "y": 10}
    )
    assert l_blocked is None and err_es == "emergency_stopped"

    # Re-arming explicitly unlocks new runs
    mgr.rearm_emergency_stop()
    l_ok, err_ok, _ = mgr.reserve_mutation(
        owner_id="owner_A", request_id="req_after_rearm", tool_name="mouse_click", args_payload={"x": 10, "y": 10}
    )
    assert l_ok is not None and err_ok is None
    mgr.finalize_lease(l_ok.run_id, status="succeeded", terminal_result={"state": "succeeded"})


def test_sqlite_ledger_idempotency_conflict_and_crash_reconcile(tmp_path: Path) -> None:
    db = tmp_path / "runs.sqlite3"
    ledger = ActionLedger(db)

    status, _ = ledger.register_request("o1", "req_same", "digest_1", "run_1")
    assert status == "new"
    # Same request_id + DIFFERENT payload digest -> conflict!
    status_conflict, _ = ledger.register_request("o1", "req_same", "digest_DIFFERENT", "run_2")
    assert status_conflict == "conflict"
    # Same request_id + SAME digest -> duplicate!
    status_dup, _ = ledger.register_request("o1", "req_same", "digest_1", "run_3")
    assert status_dup == "duplicate"

    # Persist prepared action before injection, simulate crash, reload ledger -> reconciled to `unknown`!
    ledger.record_action_prepared(
        owner_id="o1",
        request_id="req_same",
        revision=1,
        turn=1,
        ordinal=0,
        provider_call_id="fc_1",
        action_kind="click",
        target_fingerprint="hwnd:123",
    )
    restarted = ActionLedger(db)
    rows = restarted.get_actions("o1", "req_same")
    assert len(rows) == 1 and rows[0]["status"] == "unknown"


def test_input_guard_generation_fence_and_surrogate_safe_chunking() -> None:
    guard = InputGuard()
    gen = guard.acquire_generation()
    guard.assert_valid(gen)
    guard.revoke(emergency=False)
    try:
        guard.assert_valid(gen)
        assert False, "Expected InputFenceRevokedError"
    except InputFenceRevokedError:
        pass

    # Emoji / surrogate-pair text must never be split mid-codepoint!
    text = "Hello 🚀🌍✨" * 20
    chunks = split_utf16_safe_chunks(text, max_chars=12)
    assert "".join(chunks) == text
    assert all(len(c.encode("utf-16-le")) // 2 <= 12 for c in chunks)
