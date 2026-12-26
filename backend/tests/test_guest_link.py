"""Sol Delivery 6 tests: Guest PC worker HMAC pairing, 1s lease watchdog expiry, and idempotent journaling."""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker.executor import GuestExecutor
from worker.session import GuestSession, sign_guest_message
from worker.watchdog import LeaseWatchdog
from app.guest_link import GuestLink


def test_guest_hmac_verification_and_monotonic_sequence() -> None:
    secret = b"0123456789abcdef0123456789abcdef"
    sess = GuestSession(worker_id="guest_pc_1", shared_secret=secret)

    msg1 = {"v": 1, "type": "heartbeat", "worker_id": "guest_pc_1", "seq": 1}
    msg1["hmac"] = sign_guest_message(secret, msg1)
    assert sess.verify_incoming(msg1) == (True, "ok")

    # Replay of seq 1 MUST fail
    assert sess.verify_incoming(msg1) == (False, "stale_sequence")

    # Tampered HMAC MUST fail
    bad = {"v": 1, "type": "heartbeat", "worker_id": "guest_pc_1", "seq": 2, "hmac": "deadbeef" * 8}
    assert sess.verify_incoming(bad) == (False, "invalid_hmac")


def test_guest_watchdog_expires_and_executor_caches_duplicate_receipts() -> None:
    secret = b"0123456789abcdef0123456789abcdef"
    sess = GuestSession(worker_id="guest_pc_1", shared_secret=secret)
    expired_gens: list[int] = []
    wd = LeaseWatchdog(ttl_seconds=0.25, on_expire=expired_gens.append)
    calls: list[str] = []
    ex = GuestExecutor(
        session=sess,
        watchdog=wd,
        perform_fn=lambda op, _args: (calls.append(op) or {"status": "issued", "detail": "done"}),
    )

    # Without active lease -> rejected
    r0 = ex.execute_action(generation=1, action_id="a0", op="click", args={"x": 10})
    assert r0["status"] == "rejected" and r0["reason"] == "lease_expired_or_revoked"

    # Grant lease -> execute once -> duplicate returns cached receipt without re-executing!
    wd.grant(generation=1, ttl_seconds=0.25)
    r1 = ex.execute_action(generation=1, action_id="a1", op="click", args={"x": 10})
    r1_dup = ex.execute_action(generation=1, action_id="a1", op="click", args={"x": 10})
    assert r1["status"] == "issued"
    assert r1_dup["reason"] == "duplicate_cached_receipt"
    assert len(calls) == 1

    # Payload conflict on same action_id -> rejected
    r_conf = ex.execute_action(generation=1, action_id="a1", op="click", args={"x": 999})
    assert r_conf["status"] == "rejected" and r_conf["reason"] == "action_id_payload_conflict"

    # Wait for 0.25s lease expiry -> watchdog fences input automatically
    wd.start()
    try:
        time.sleep(0.35)
        assert wd.is_valid(1) is False
        assert 1 in expired_gens
    finally:
        wd.stop()

    # Unpaired GuestLink reports is_paired=False cleanly
    assert GuestLink().is_paired is False


def test_guest_session_strict_secret_version_seq_and_bounded_journal() -> None:
    secret = b"0123456789abcdef0123456789abcdef"

    # Weak secret or empty worker_id rejected at construction
    for wid, sec in (("", secret), ("guest_1", b"short"), ("guest_1", b"")):
        try:
            GuestSession(worker_id=wid, shared_secret=sec)
            assert False, f"Expected ValueError for {(wid, len(sec))}"
        except ValueError:
            pass

    sess = GuestSession(worker_id="guest_pc_1", shared_secret=secret, max_journal_entries=3, debug_mode=True)
    assert sess.verify_incoming("not-a-dict") == (False, "malformed_message")  # type: ignore[arg-type]

    bad_ver = {"v": 2, "type": "heartbeat", "worker_id": "guest_pc_1", "seq": 1}
    bad_ver["hmac"] = sign_guest_message(secret, bad_ver)
    assert sess.verify_incoming(bad_ver) == (False, "unsupported_version")

    bool_seq = {"v": 1, "type": "heartbeat", "worker_id": "guest_pc_1", "seq": True}
    bool_seq["hmac"] = sign_guest_message(secret, bool_seq)
    assert sess.verify_incoming(bool_seq) == (False, "invalid_sequence")

    # Journal FIFO eviction respects max_journal_entries=3
    for i in range(5):
        st, _ = sess.check_or_prepare_action(f"act_{i}", {"i": i})
        assert st == "prepared"
    snap = sess.debug_snapshot()
    assert snap["journal_size"] == 3
    assert snap["stats"]["journal_evicted"] == 2
    assert "[GuestSession]" in sess.format_debug_report()


def test_watchdog_monotonic_generation_no_downgrade_and_callback_resilience() -> None:
    import threading

    for bad_ttl in (0, -1.0, float("nan"), float("inf"), True):
        try:
            LeaseWatchdog(ttl_seconds=bad_ttl)  # type: ignore[arg-type]
            assert False, f"Expected ValueError for ttl={bad_ttl}"
        except ValueError:
            pass

    fired = threading.Event()
    fired_gens: list[int] = []

    def _flaky_on_expire(gen: int) -> None:
        fired_gens.append(gen)
        fired.set()
        if gen == 2:
            raise RuntimeError("simulated callback error")

    wd = LeaseWatchdog(ttl_seconds=0.25, on_expire=_flaky_on_expire, debug_mode=True)
    assert wd.grant(2, ttl_seconds=0.25) is True
    # Downgrade / replay of <= max_generation MUST be rejected!
    assert wd.grant(1, ttl_seconds=0.25) is False
    assert wd.grant(2, ttl_seconds=0.25) is False

    wd.start()
    try:
        t0 = time.perf_counter()
        assert fired.wait(timeout=0.75) is True
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.5
        assert fired_gens == [2]
        assert wd.is_valid(2) is False
        assert wd.renew(2) is False

        # Watchdog thread survived callback exception and still handles gen 3 cleanly!
        fired.clear()
        assert wd.grant(3, ttl_seconds=0.25) is True
        assert wd.revoke(3) is True
        assert wd.is_valid(3) is False
        assert wd.grant(3, ttl_seconds=0.25) is False  # revoked gen cannot be re-granted
    finally:
        wd.stop()

    snap = wd.debug_snapshot()
    assert snap["stats"]["rejected_stale_grants"] == 3
    assert snap["stats"]["callback_errors"] == 1
    assert "[LeaseWatchdog]" in wd.format_debug_report()


def test_guest_executor_serializes_concurrent_duplicates_and_handles_faults() -> None:
    import threading

    secret = b"0123456789abcdef0123456789abcdef"
    sess = GuestSession(worker_id="guest_pc_1", shared_secret=secret, debug_mode=True)
    wd = LeaseWatchdog(ttl_seconds=1.0, debug_mode=True)
    wd.grant(1, ttl_seconds=1.0)

    calls = 0

    def _slow_perform(op: str, args: dict) -> dict:
        nonlocal calls
        calls += 1
        time.sleep(0.04)
        return {"status": "issued", "detail": f"done:{op}"}

    ex = GuestExecutor(
        session=sess,
        watchdog=wd,
        perform_fn=_slow_perform,
        release_fn=lambda: (_ for _ in ()).throw(RuntimeError("release boom")),
    )

    results: list[dict] = []

    def _run() -> None:
        results.append(ex.execute_action(generation=1, action_id="dup_race", op="click", args={"x": 1}))

    t1 = threading.Thread(target=_run, daemon=True)
    t2 = threading.Thread(target=_run, daemon=True)
    t1.start()
    t2.start()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)

    assert calls == 1
    assert len(results) == 2
    assert all(r["status"] == "issued" for r in results)
    assert any(r.get("reason") == "duplicate_cached_receipt" for r in results)

    # Invalid payload and release_fn failure handled cleanly without crashing
    assert ex.execute_action(generation=1, action_id="", op="click", args={})["reason"] == "invalid_action_id"
    assert ex.execute_action(generation=1, action_id="a2", op="", args={})["reason"] == "invalid_action_payload"
    rel = ex.handle_lease_expired(1)
    assert rel["fenced"] is False and "release boom" in rel["error"]
    assert "[GuestExecutor]" in ex.format_debug_report()


def test_guest_link_thread_safe_signing_and_transport_failure_degradation() -> None:
    import asyncio
    import threading
    from app.surfaces.base import BoundAction, LeaseToken, Predicate, Receipt, Scope, SurfaceBinding

    secret = b"0123456789abcdef0123456789abcdef"

    class _FlakyTransport:
        def __init__(self) -> None:
            self.fail_next: Exception | None = None
            self.reply: object = {"frame_id": "f1", "width": 1280, "height": 720, "status": "issued", "outcome": "verified"}

        async def send(self, req: dict) -> object:
            if self.fail_next is not None:
                err = self.fail_next
                self.fail_next = None
                raise err
            return self.reply

    transport = _FlakyTransport()
    link = GuestLink(worker_id="guest_pc_1", shared_secret=secret, transport=transport, debug_mode=True)
    assert link.is_paired is True

    # 6 threads signing concurrently -> 150 strictly unique sequences 1..150
    seqs: list[int] = []
    lock = threading.Lock()

    def _signer(wid: int) -> None:
        for i in range(25):
            signed = link.sign({"type": "heartbeat", "w": wid, "i": i})
            with lock:
                seqs.append(signed["seq"])

    threads = [threading.Thread(target=_signer, args=(i,), daemon=True) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert sorted(seqs) == list(range(1, 151))

    binding = SurfaceBinding(surface_id="g1", kind="guest", isolation="independent", owner_id="o1", instance_epoch=1)

    async def _exercise_async() -> None:
        obs = await link.observe(binding, Scope())
        assert obs.frame_id == "f1"

        rec = await link.perform(
            binding,
            BoundAction(
                binding=binding,
                action_id="a1",
                frame_id="f1",
                op="click",
                target_id=None,
                args={"x": 10},
                expected_effect="pixel_change",
            ),
            LeaseToken(run_id="r1", revision=1, generation=1, owner_id="o1", deadline_monotonic=time.monotonic() + 10.0),
        )
        assert rec.status == "issued"

        # Transport error during verify marks disconnected and returns outcome="unknown" cleanly
        transport.fail_next = ConnectionResetError("peer reset")
        ev = await link.verify(binding, rec, Predicate(kind="pixel_change"))
        assert ev.outcome == "unknown"
        assert link.is_paired is False

        # Subsequent observe on disconnected link raises cleanly
        try:
            await link.observe(binding, Scope())
            assert False, "Expected RuntimeError on disconnected observe"
        except RuntimeError:
            pass

    asyncio.run(_exercise_async())
    snap = link.debug_snapshot()
    assert snap["stats"]["signed_messages"] == 153
    assert snap["stats"]["transport_errors"] == 1
    assert "[GuestLink]" in link.format_debug_report()
