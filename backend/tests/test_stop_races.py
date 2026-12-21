"""Sol Delivery 1 & 5 stop-race tests: pre-accept tombstones, generation-scoped revoke, and HWND-strict checkpoints."""

from __future__ import annotations

from pathlib import Path

from app.input_guard import InputGuard
from app.run_manager import ActionLedger, RunManager
from app.task_store import TaskCheckpointStore


def test_cancel_before_accept_tombstone_prevents_late_execution(tmp_path: Path) -> None:
    mgr = RunManager(input_guard=InputGuard(), ledger=ActionLedger(tmp_path / "tomb.sqlite3"))
    ok, reason = mgr.cancel_run("owner1", request_id="early_req_1")
    assert ok is True and reason == "tombstone_recorded"

    lease, err, _ = mgr.reserve_mutation(
        owner_id="owner1", request_id="early_req_1", tool_name="computer_use", args_payload={"goal": "x"}
    )
    assert lease is None and err == "cancelled_before_accept"


def test_stale_generation_revoke_never_touches_newer_run() -> None:
    guard = InputGuard()
    g1 = guard.acquire_generation()
    g2 = guard.acquire_generation()
    res = guard.revoke(emergency=False, expected_gen=g1)
    assert res["revoked"] is False and res.get("stale_generation") is True
    # Generation g2 MUST still be valid!
    guard.assert_valid(g2)


def test_task_store_strict_hwnd_matching_never_returns_unrelated_tasks() -> None:
    store = TaskCheckpointStore(ttl_seconds=300.0)
    cp1 = store.create(owner_id="owner1", goal="Draw elephant", target_binding={"hwnd": 111})
    assert len(store.resolve_compatible("owner1", active_hwnd=111)) == 1
    assert store.resolve_compatible("owner1", active_hwnd=111)[0].task_id == cp1.task_id
    # Different active window MUST return empty list (never unrelated tasks!)
    assert store.resolve_compatible("owner1", active_hwnd=999) == []
