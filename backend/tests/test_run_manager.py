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


def test_finalize_lease_recovers_from_revoke_exception(tmp_path: Path) -> None:
    guard = InputGuard()
    mgr = RunManager(input_guard=guard, ledger=ActionLedger(tmp_path / "revoke_err.sqlite3"), debug_mode=True)

    lease, err, _ = mgr.reserve_mutation(
        owner_id="owner_A", request_id="req_r1", tool_name="mouse_click", args_payload={"x": 1, "y": 2}
    )
    assert lease is not None and err is None

    orig_revoke = guard.revoke

    def _boom(*, emergency: bool = False, expected_gen: int | None = None):
        raise RuntimeError("simulated win32 SendInput error")

    guard.revoke = _boom  # type: ignore[method-assign]
    try:
        assert mgr.finalize_lease(lease.run_id, status="failed", terminal_result={"state": "failed"}) is True
    finally:
        guard.revoke = orig_revoke  # type: ignore[method-assign]

    # Active & revoking slots MUST be cleared — no permanent busy deadlock!
    assert mgr.get_active() is None
    snap = mgr.debug_snapshot()
    assert snap["revoking_run_id"] is None
    assert snap["stats"]["revoke_errors"] == 1
    assert any(ev["event"] == "revoke_error" for ev in snap["recent_events"])

    lease2, err2, _ = mgr.reserve_mutation(
        owner_id="owner_A", request_id="req_r2", tool_name="mouse_click", args_payload={"x": 3, "y": 4}
    )
    assert lease2 is not None and err2 is None
    assert mgr.finalize_lease(lease2.run_id, status="succeeded", terminal_result={"state": "succeeded"}) is True


def test_wait_for_cancelling_release_waits_for_revocation_and_wakes_fast(tmp_path: Path) -> None:
    guard = InputGuard()
    mgr = RunManager(input_guard=guard, ledger=ActionLedger(tmp_path / "wake.sqlite3"), debug_mode=True)

    lease, err, _ = mgr.reserve_mutation(
        owner_id="owner_A", request_id="req_w1", tool_name="computer_use", args_payload={"goal": "step1"}
    )
    assert lease is not None and err is None
    ok, _ = mgr.cancel_run("owner_A", run_id=lease.run_id)
    assert ok is True

    revoke_entered = threading.Event()
    allow_revoke_finish = threading.Event()
    orig_revoke = guard.revoke

    def _delayed_revoke(*, emergency: bool = False, expected_gen: int | None = None):
        revoke_entered.set()
        allow_revoke_finish.wait(timeout=2.0)
        return orig_revoke(emergency=emergency, expected_gen=expected_gen)

    guard.revoke = _delayed_revoke  # type: ignore[method-assign]
    t_fin = threading.Thread(
        target=mgr.finalize_lease,
        args=(lease.run_id,),
        kwargs={"status": "cancelled", "terminal_result": {"state": "cancelled"}},
        daemon=True,
    )
    t_fin.start()
    assert revoke_entered.wait(timeout=1.0)

    # While revoke is still in-flight, waiter MUST stay blocked until revocation finishes.
    wait_done = threading.Event()
    wait_res: list[bool] = []

    def _waiter() -> None:
        wait_res.append(mgr.wait_for_cancelling_release("owner_A", timeout_s=1.0))
        wait_done.set()

    t_wait = threading.Thread(target=_waiter, daemon=True)
    t_wait.start()
    assert wait_done.wait(timeout=0.05) is False

    t_release = time.perf_counter()
    allow_revoke_finish.set()
    assert wait_done.wait(timeout=1.0) is True
    wake_ms = (time.perf_counter() - t_release) * 1000.0
    t_fin.join(timeout=1.0)
    guard.revoke = orig_revoke  # type: ignore[method-assign]

    assert wait_res == [True]
    # Condition-variable wakeup avoids the old 20ms sleep polling tail
    assert wake_ms < 100.0

    # Immediate re-reservation MUST succeed (never spurious "busy"!)
    lease2, err2, _ = mgr.reserve_mutation(
        owner_id="owner_A", request_id="req_w2", tool_name="computer_use", args_payload={"goal": "step2"}
    )
    assert lease2 is not None and err2 is None
    mgr.finalize_lease(lease2.run_id, status="succeeded", terminal_result={"state": "succeeded"})


def test_reserve_mutation_handles_concurrent_cancel_and_estop_during_db_io(tmp_path: Path) -> None:
    guard = InputGuard()
    ledger = ActionLedger(tmp_path / "mid_io.sqlite3", debug_mode=True)
    mgr = RunManager(input_guard=guard, ledger=ledger, debug_mode=True)

    # Case 1: Pre-accept cancel arrives while SQLite register_request is in flight
    orig_reg = ledger.register_request

    def _reg_with_concurrent_cancel(owner_id: str, request_id: str, digest: str, run_id: str):
        res = orig_reg(owner_id, request_id, digest, run_id)
        # Cancel runs while reserve_mutation is outside self._lock — must not deadlock!
        ok_c, reason_c = mgr.cancel_run(owner_id, request_id=request_id)
        assert ok_c is True and reason_c == "tombstone_recorded"
        return res

    ledger.register_request = _reg_with_concurrent_cancel  # type: ignore[method-assign]
    try:
        lease, err, _ = mgr.reserve_mutation(
            owner_id="owner_A", request_id="req_race_cancel", tool_name="mouse_click", args_payload={"x": 5}
        )
    finally:
        ledger.register_request = orig_reg  # type: ignore[method-assign]

    assert lease is None and err == "cancelled_before_accept"
    assert mgr.get_active() is None
    req_row = ledger.get_request("owner_A", "req_race_cancel")
    assert req_row is not None and req_row["status"] == "cancelled_before_accept"

    # Case 2: Emergency stop fires while SQLite register_request is in flight
    def _reg_with_concurrent_estop(owner_id: str, request_id: str, digest: str, run_id: str):
        res = orig_reg(owner_id, request_id, digest, run_id)
        mgr.emergency_stop_global()
        return res

    ledger.register_request = _reg_with_concurrent_estop  # type: ignore[method-assign]
    try:
        lease_e, err_e, _ = mgr.reserve_mutation(
            owner_id="owner_A", request_id="req_race_estop", tool_name="mouse_click", args_payload={"x": 6}
        )
    finally:
        ledger.register_request = orig_reg  # type: ignore[method-assign]

    assert lease_e is None and err_e == "emergency_stopped"
    req_row_e = ledger.get_request("owner_A", "req_race_estop")
    assert req_row_e is not None and req_row_e["status"] == "emergency_stopped"
    mgr.rearm_emergency_stop()


def test_expired_tombstone_does_not_block_reservation(tmp_path: Path) -> None:
    mgr = RunManager(input_guard=InputGuard(), ledger=ActionLedger(tmp_path / "tomb_ttl.sqlite3"))
    ok, reason = mgr.cancel_run("owner_A", request_id="req_old_tomb")
    assert ok is True and reason == "tombstone_recorded"

    # Backdate tombstone past TOMBSTONE_TTL_S
    mgr._cancelled_tombstones[("owner_A", "req_old_tomb")] = time.monotonic() - (mgr.TOMBSTONE_TTL_S + 5.0)

    lease, err, _ = mgr.reserve_mutation(
        owner_id="owner_A", request_id="req_old_tomb", tool_name="focus_window", args_payload={"title": "Paint"}
    )
    assert lease is not None and err is None
    mgr.finalize_lease(lease.run_id, status="succeeded", terminal_result={"state": "succeeded"})


def test_bump_revision_releases_lock_during_revoke_and_serializes_concurrent_steers(tmp_path: Path) -> None:
    guard = InputGuard()
    mgr = RunManager(input_guard=guard, ledger=ActionLedger(tmp_path / "steer.sqlite3"), debug_mode=True)

    lease, err, _ = mgr.reserve_mutation(
        owner_id="owner_A", request_id="req_steer", tool_name="computer_use", args_payload={"goal": "draw"}
    )
    assert lease is not None and err is None

    revoke_entered = threading.Event()
    allow_revoke = threading.Event()
    orig_revoke = guard.revoke

    def _pausing_revoke(*, emergency: bool = False, expected_gen: int | None = None):
        revoke_entered.set()
        allow_revoke.wait(timeout=2.0)
        return orig_revoke(emergency=emergency, expected_gen=expected_gen)

    guard.revoke = _pausing_revoke  # type: ignore[method-assign]
    results: list[tuple[int | None, str | None]] = []

    def _steer() -> None:
        results.append(mgr.bump_revision("owner_A", lease.run_id))

    t1 = threading.Thread(target=_steer, daemon=True)
    t1.start()
    assert revoke_entered.wait(timeout=1.0)

    # Manager lock MUST NOT be held during input_guard.revoke()!
    assert mgr.get_active() is lease
    snap = mgr.debug_snapshot()
    assert snap["active"]["revision"] == 2

    # Launch a second overlapping steer while the first is still mid-revoke
    t2 = threading.Thread(target=_steer, daemon=True)
    t2.start()
    allow_revoke.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    guard.revoke = orig_revoke  # type: ignore[method-assign]

    revs = sorted(r for r, e in results if e is None and r is not None)
    assert revs == [2, 3]
    assert lease.revision == 3
    # Final lease generation MUST match InputGuard's active generation (no clobbering!)
    guard.assert_valid(lease.generation)
    mgr.finalize_lease(lease.run_id, status="succeeded", terminal_result={"state": "succeeded"})


def test_wait_for_confirmation_atomic_cancel_prevents_split_brain_and_bounds_cache(tmp_path: Path) -> None:
    mgr = RunManager(input_guard=InputGuard(), ledger=ActionLedger(tmp_path / "conf.sqlite3"), debug_mode=True)
    lease, _, _ = mgr.reserve_mutation(
        owner_id="owner_A", request_id="req_cf", tool_name="run_command", args_payload={"cmd": "dir"}
    )
    assert lease is not None

    conf = mgr.create_confirmation(
        owner_id="owner_A", run_id=lease.run_id, revision=1, action_digest="d1", ttl_seconds=10.0
    )
    ext_cancel = threading.Event()
    ext_cancel.set()

    approved, reason = mgr.wait_for_confirmation(conf, ext_cancel)
    assert approved is False and reason == "cancelled"
    assert conf.event.is_set() and conf.approved is False
    # Late resolution after cancel MUST NOT succeed
    ok_late, r_late = mgr.resolve_confirmation(owner_id="owner_A", confirm_id=conf.confirm_id, approved=True)
    assert ok_late is False and r_late in ("unknown_confirm_id", "already_resolved")

    # Zero-polling expiry when cancel_event is None
    short_conf = mgr.create_confirmation(
        owner_id="owner_A", run_id=lease.run_id, revision=1, action_digest="d2", ttl_seconds=0.04
    )
    ok_exp, reason_exp = mgr.wait_for_confirmation(short_conf, None)
    assert ok_exp is False and reason_exp == "expired"

    # Confirmation cache respects MAX_PENDING_CONFIRMATIONS
    mgr.MAX_PENDING_CONFIRMATIONS = 4
    for i in range(7):
        mgr.create_confirmation(
            owner_id="owner_A", run_id=lease.run_id, revision=1, action_digest=f"x{i}", ttl_seconds=10.0
        )
    assert len(mgr._confirmations) <= 4
    mgr.finalize_lease(lease.run_id, status="succeeded", terminal_result={"state": "succeeded"})


def test_ledger_reconciliation_validation_partial_indexes_and_resilient_json(tmp_path: Path) -> None:
    db = tmp_path / "ledger_hardening.sqlite3"
    ledger = ActionLedger(db, debug_mode=True)

    # Partial indexes exist for O(inflight) startup reconciliation
    with ledger._connect() as conn:
        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    assert "idx_actions_inflight" in indexes
    assert "idx_requests_running" in indexes

    # Invalid action status rejected fast
    try:
        ledger.update_action_status(
            owner_id="o1", request_id="r1", revision=1, turn=1, ordinal=0, status="bogus_state"
        )
        assert False, "Expected ValueError for invalid action status"
    except ValueError:
        pass

    # Non-JSON-serializable values in finalize_request succeed via default=str
    assert ledger.register_request("o1", "req_path", "dig_p", "run_p") == ("new", None)
    ledger.finalize_request("o1", "req_path", "succeeded", {"path": tmp_path / "out.txt"})
    row = ledger.get_request("o1", "req_path")
    assert row is not None and row["status"] == "succeeded" and "out.txt" in row["result"]["path"]

    # Corrupt result_json falls back gracefully on duplicate check
    with ledger._connect() as conn:
        conn.execute("UPDATE requests SET result_json = '{not-json' WHERE owner_id='o1' AND request_id='req_path'")
    dup_status, dup_payload = ledger.register_request("o1", "req_path", "dig_p", "run_p2")
    assert dup_status == "duplicate" and dup_payload == {"status": "succeeded"}

    # Crash simulation: leave an unfinalized request + prepared action, reload ledger
    assert ledger.register_request("o1", "req_crash", "dig_c", "run_c") == ("new", None)
    ledger.record_action_prepared(
        owner_id="o1",
        request_id="req_crash",
        revision=1,
        turn=1,
        ordinal=0,
        provider_call_id="c1",
        action_kind="click",
        target_fingerprint="hwnd:99",
    )
    restarted = ActionLedger(db, debug_mode=True)
    crashed_req = restarted.get_request("o1", "req_crash")
    assert crashed_req is not None and crashed_req["status"] == "interrupted"
    assert restarted.get_actions("o1", "req_crash")[0]["status"] == "unknown"
    lsnap = restarted.debug_snapshot()
    assert lsnap["reconciled_actions"] == 1
    assert lsnap["reconciled_requests"] == 1


def test_validation_and_debug_telemetry_snapshot_and_report(tmp_path: Path) -> None:
    mgr = RunManager(
        input_guard=InputGuard(),
        ledger=ActionLedger(tmp_path / "diag.sqlite3", debug_mode=True),
        debug_mode=True,
        max_debug_events=20,
    )

    for bad_deadline in (0, -5.0, float("nan"), float("inf")):
        try:
            mgr.reserve_mutation(
                owner_id="o1",
                request_id="bad_dl",
                tool_name="mouse_click",
                args_payload={},
                deadline_seconds=bad_deadline,
            )
            assert False, f"Expected ValueError for deadline_seconds={bad_deadline}"
        except ValueError:
            pass

    for bad_ttl in (0, -1.0, float("nan"), float("inf")):
        try:
            mgr.create_confirmation(
                owner_id="o1", run_id="r1", revision=1, action_digest="a", ttl_seconds=bad_ttl
            )
            assert False, f"Expected ValueError for ttl_seconds={bad_ttl}"
        except ValueError:
            pass

    lease, err, _ = mgr.reserve_mutation(
        owner_id="o1", request_id="req_diag", tool_name="computer_use", args_payload={"goal": "check"}
    )
    assert lease is not None and err is None

    snap = mgr.debug_snapshot()
    assert snap["debug_mode"] is True
    assert snap["active"]["run_id"] == lease.run_id
    assert snap["active"]["remaining_deadline_ms"] > 0
    assert snap["stats"]["leases_acquired"] == 1
    assert snap["ledger"]["ops"] >= 2

    report = mgr.format_debug_report()
    assert "[RunManager]" in report
    assert "ledger:" in report
    assert "recent_events:" in report

    mgr.finalize_lease(lease.run_id, status="succeeded", terminal_result={"state": "succeeded"})
    assert mgr.debug_snapshot()["stats"]["leases_finalized"] == 1


def test_multithreaded_lease_contention_stress(tmp_path: Path) -> None:
    guard = InputGuard()
    mgr = RunManager(input_guard=guard, ledger=ActionLedger(tmp_path / "stress.sqlite3"), debug_mode=True)
    active_count = 0
    max_concurrent = 0
    count_lock = threading.Lock()
    errors: list[Exception] = []

    def _worker(wid: int) -> None:
        nonlocal active_count, max_concurrent
        try:
            for step in range(10):
                req_id = f"w{wid}_s{step}"
                while True:
                    lease, err, _ = mgr.reserve_mutation(
                        owner_id=f"owner_{wid}",
                        request_id=req_id,
                        tool_name="mouse_click",
                        args_payload={"w": wid, "s": step},
                    )
                    if err == "busy":
                        time.sleep(0.001)
                        continue
                    assert lease is not None and err is None, f"Unexpected error: {err}"
                    with count_lock:
                        active_count += 1
                        if active_count > max_concurrent:
                            max_concurrent = active_count
                    time.sleep(0.001)
                    with count_lock:
                        active_count -= 1
                    assert mgr.finalize_lease(
                        lease.run_id, status="succeeded", terminal_result={"ok": True}
                    ) is True
                    break
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,), daemon=True) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
        assert not t.is_alive(), "Worker thread deadlocked"

    assert errors == []
    assert max_concurrent == 1
    assert mgr.get_active() is None
    snap = mgr.debug_snapshot()
    assert snap["stats"]["leases_acquired"] == 60
    assert snap["stats"]["leases_finalized"] == 60
    assert snap["stats"]["busy_rejections"] >= 1
