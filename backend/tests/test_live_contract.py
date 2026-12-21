"""Phase 4 & 6 tests: Control v2 event sequencing, gap snapshot replay, steering, and 15-min task checkpoints."""

from __future__ import annotations

from app.events import RunEventHub
from app.task_store import TaskCheckpointStore


def test_event_hub_sequencing_replay_and_gap_snapshot() -> None:
    hub = RunEventHub()
    hub.open_run(owner_id="o1", request_id="q1", run_id="r1", task_id="t1")

    for i in range(1, 270):
        ev = hub.append("r1", {"type": "computer_use_progress", "detail": f"step {i}"}, state="observing")
        assert ev["v"] == 2 and ev["seq"] == i

    # Recent after_seq -> returns exact delta events
    rep = hub.replay_or_snapshot(owner_id="o1", run_id="r1", after_seq=265)
    assert rep["type"] == "run_replay" and [e["seq"] for e in rep["events"]] == [266, 267, 268, 269]

    # Old after_seq (rolled off 256-event ring) -> returns canonical run_snapshot!
    snap = hub.replay_or_snapshot(owner_id="o1", run_id="r1", after_seq=5)
    assert snap["type"] == "run_snapshot" and snap["found"] is True and snap["last_seq"] == 269

    # Foreign owner rejected
    forbid = hub.replay_or_snapshot(owner_id="o2", run_id="r1", after_seq=265)
    assert forbid["found"] is False and forbid["error"] == "forbidden_owner"


def test_task_checkpoint_store_continuity_and_forget() -> None:
    store = TaskCheckpointStore(ttl_seconds=900.0)
    cp = store.create(owner_id="o1", goal="Draw elephant in Paint", target_binding={"hwnd": 42})
    store.update("o1", cp.task_id, verified_fact="Drew body and ear", verified_stroke_ids=["body", "ear"])

    compat = store.resolve_compatible("o1", active_hwnd=42)
    assert len(compat) == 1 and compat[0].verified_stroke_ids == ["body", "ear"]
    assert store.get("o2", cp.task_id) is None

    assert store.forget("o1", cp.task_id) == 1
    assert store.get("o1", cp.task_id) is None
