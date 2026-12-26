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


def test_event_hub_after_seq_zero_rollover_and_desync_cursor_return_snapshot() -> None:
    hub = RunEventHub(max_events_per_run=16, debug_mode=True)
    hub.open_run(owner_id="o1", request_id="q1", run_id="r1", task_id="t1")

    for i in range(1, 25):
        hub.append(
            "r1",
            {"type": "progress", "i": i},
            state="acting",
            pending_approval={"confirm_id": "c1"} if i == 24 else None,
        )

    # Ring buffer holds seq 9..24; after_seq=0 MUST return run_snapshot (not drop 1..8!)
    snap0 = hub.replay_or_snapshot(owner_id="o1", run_id="r1", after_seq=0)
    assert snap0["type"] == "run_snapshot"
    assert snap0["found"] is True
    assert snap0["last_seq"] == 24
    assert snap0["pending_approval"] == {"confirm_id": "c1"}

    # Negative cursor clamps safely to 0 -> also returns snapshot on rollover
    snap_neg = hub.replay_or_snapshot(owner_id="o1", run_id="r1", after_seq=-10)
    assert snap_neg["type"] == "run_snapshot" and snap_neg["last_seq"] == 24

    # Desynced future cursor (> last_seq) -> returns snapshot so client resyncs
    snap_future = hub.replay_or_snapshot(owner_id="o1", run_id="r1", after_seq=999)
    assert snap_future["type"] == "run_snapshot" and snap_future["last_seq"] == 24

    # Exact tail cursor -> O(1) empty replay
    caught_up = hub.replay_or_snapshot(owner_id="o1", run_id="r1", after_seq=24)
    assert caught_up["type"] == "run_replay" and caught_up["events"] == []

    # Exact contiguous boundary (after_seq=8 -> earliest buffered is 9) -> full delta 9..24
    boundary = hub.replay_or_snapshot(owner_id="o1", run_id="r1", after_seq=8)
    assert boundary["type"] == "run_replay"
    assert [e["seq"] for e in boundary["events"]] == list(range(9, 25))

    # Strict integer validation rejects bool
    try:
        hub.replay_or_snapshot(owner_id="o1", run_id="r1", after_seq=True)  # type: ignore[arg-type]
        assert False, "Expected ValueError for bool after_seq"
    except ValueError:
        pass


def test_event_hub_mutation_isolation_terminal_first_eviction_and_debug_report() -> None:
    hub = RunEventHub(max_runs=3, debug_mode=True)
    hub.open_run(owner_id="o1", request_id="q_active", run_id="r_active", task_id="t0")
    ev = hub.append("r_active", {"type": "step", "label": "orig"}, pending_approval={"confirm_id": "c1"})
    ev["label"] = "MUTATED_BY_CALLER"

    rep = hub.replay_or_snapshot(owner_id="o1", run_id="r_active", after_seq=0)
    assert rep["events"][0]["label"] == "orig"
    rep["events"][0]["label"] = "MUTATED_AGAIN"
    assert hub.replay_or_snapshot(owner_id="o1", run_id="r_active", after_seq=0)["events"][0]["label"] == "orig"

    # Fill to max_runs=3 with 2 terminal runs, then add a 4th -> must evict oldest terminal, NOT r_active!
    hub.open_run(owner_id="o1", request_id="q_d1", run_id="r_done1", task_id="t1")
    hub.append("r_done1", {"type": "done"}, state="succeeded", terminal_result={"ok": True})
    hub.open_run(owner_id="o1", request_id="q_d2", run_id="r_done2", task_id="t2")
    hub.append("r_done2", {"type": "done"}, state="succeeded", terminal_result={"ok": True})
    hub.open_run(owner_id="o1", request_id="q_new", run_id="r_new", task_id="t3")

    assert hub.replay_or_snapshot(owner_id="o1", run_id="r_active", after_seq=0)["found"] is True
    assert hub.replay_or_snapshot(owner_id="o1", run_id="r_done1", after_seq=0)["found"] is False
    assert hub.replay_or_snapshot(owner_id="o1", request_id="q_d1", after_seq=0)["found"] is False

    # Unknown run drop is tracked cleanly
    hub.append("nonexistent_run", {"type": "orphan"})
    snap = hub.debug_snapshot()
    assert snap["tracked_runs"] == 3
    assert snap["stats"]["runs_evicted"] == 1
    assert snap["stats"]["events_dropped_unknown_run"] == 1
    assert "[RunEventHub]" in hub.format_debug_report()


def test_task_store_clone_isolation_bounds_ttl_and_debug_report() -> None:
    import time

    for bad_ttl in (0, -10.0, float("nan"), float("inf")):
        try:
            TaskCheckpointStore(ttl_seconds=bad_ttl)
            assert False, f"Expected ValueError for ttl_seconds={bad_ttl}"
        except ValueError:
            pass

    store = TaskCheckpointStore(ttl_seconds=60.0, max_tasks=6, max_per_owner=3, debug_mode=True)
    cp = store.create(owner_id="o1", goal="Draw scene", target_binding={"hwnd": 77})
    # Mutating returned checkpoint MUST NOT corrupt store internals
    cp.verified_facts.append("CORRUPTED")
    cp.target_binding["hwnd"] = 0

    fresh = store.get("o1", cp.task_id)
    assert fresh is not None
    assert fresh.verified_facts == []
    assert fresh.target_binding["hwnd"] == 77

    # Update selected_options + deduplicated stroke IDs + bounded facts
    updated = store.update(
        "o1",
        cp.task_id,
        selected_options={"duration": "10 min", "color": "blue"},
        verified_stroke_ids=["s1", "s2", "s1", "s3", "s2"],
        revision=2,
    )
    assert updated is not None
    assert updated.selected_options == {"duration": "10 min", "color": "blue"}
    assert updated.verified_stroke_ids == ["s1", "s2", "s3"]
    assert updated.revision == 2

    # Per-owner cap (3) evicts oldest checkpoints cleanly
    ids = [cp.task_id]
    for i in range(4):
        c = store.create(owner_id="o1", goal=f"extra {i}", target_binding={"hwnd": 77})
        ids.append(c.task_id)
    assert len(store.resolve_compatible("o1", active_hwnd=77)) == 3
    assert store.get("o1", ids[0]) is None  # oldest evicted

    # TTL expiry pruning
    short_store = TaskCheckpointStore(ttl_seconds=0.03, debug_mode=True)
    short_cp = short_store.create(owner_id="o1", goal="ephemeral", target_binding={"hwnd": 1})
    time.sleep(0.05)
    assert short_store.get("o1", short_cp.task_id) is None
    assert short_store.debug_snapshot()["stats"]["expired_pruned"] >= 1

    # Owner-scoped bulk forget leaves other owners untouched
    store.create(owner_id="o2", goal="other owner", target_binding={"hwnd": 88})
    assert store.forget("o1") == 3
    assert store.resolve_compatible("o1") == []
    assert len(store.resolve_compatible("o2", active_hwnd=88)) == 1
    assert "[TaskCheckpointStore]" in store.format_debug_report()


def test_event_hub_and_task_store_multithreaded_stress() -> None:
    import threading

    hub = RunEventHub(max_runs=32, debug_mode=True)
    store = TaskCheckpointStore(ttl_seconds=300.0, max_tasks=64, max_per_owner=16, debug_mode=True)
    hub.open_run(owner_id="o_mt", request_id="q_mt", run_id="r_mt", task_id="t_mt")
    cp = store.create(owner_id="o_mt", goal="concurrent", target_binding={"hwnd": 555})

    errors: list[Exception] = []
    seqs: list[int] = []
    seq_lock = threading.Lock()

    def _worker(wid: int) -> None:
        try:
            for step in range(25):
                ev = hub.append("r_mt", {"type": "tick", "w": wid, "s": step})
                with seq_lock:
                    seqs.append(ev["seq"])
                hub.replay_or_snapshot(owner_id="o_mt", run_id="r_mt", after_seq=max(0, ev["seq"] - 3))
                store.update(
                    "o_mt",
                    cp.task_id,
                    verified_fact=f"w{wid}_s{step}",
                    verified_stroke_ids=[f"st_{wid}_{step}", f"shared_{step}"],
                )
                store.resolve_compatible("o_mt", active_hwnd=555)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,), daemon=True) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
        assert not t.is_alive()

    assert errors == []
    assert sorted(seqs) == list(range(1, 151))
    final_cp = store.get("o_mt", cp.task_id)
    assert final_cp is not None
    # 6*25 unique worker strokes + 25 unique shared strokes = 175 exact deduplicated IDs
    assert len(final_cp.verified_stroke_ids) == 175
    assert len(final_cp.verified_facts) == 64  # bounded to MAX_VERIFIED_FACTS
