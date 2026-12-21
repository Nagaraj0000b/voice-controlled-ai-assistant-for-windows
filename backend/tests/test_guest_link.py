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
