"""Guest session state, HMAC-SHA256 pairing verification, and idempotent action journal (Sol Delivery 6)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import os
import threading
import time
import uuid
from typing import Any

logger = logging.getLogger(__name__)

MIN_SHARED_SECRET_BYTES = 32
DEFAULT_MAX_JOURNAL_ENTRIES = 2048


def _is_guest_debug_enabled() -> bool:
    flag = os.environ.get("PILL_DEBUG_GUEST", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


@dataclass(frozen=True)
class GuestReceiptRecord:
    action_id: str
    payload_digest: str
    status: str
    detail: str


def sign_guest_message(secret: bytes, body: dict[str, Any]) -> str:
    if not isinstance(secret, (bytes, bytearray)) or len(secret) < MIN_SHARED_SECRET_BYTES:
        raise ValueError(f"Guest shared_secret must be at least {MIN_SHARED_SECRET_BYTES} bytes.")
    if not isinstance(body, dict):
        raise ValueError("Guest message body must be a dict.")
    canonical = json.dumps(
        {k: v for k, v in body.items() if k != "hmac"},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hmac.new(bytes(secret), canonical, hashlib.sha256).hexdigest()


def verify_guest_message(secret: bytes, body: dict[str, Any]) -> bool:
    if not isinstance(body, dict):
        return False
    provided = body.get("hmac")
    if not isinstance(provided, str) or len(provided) != 64:
        return False
    try:
        expected = sign_guest_message(secret, body)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(expected, provided)


class GuestSession:
    """Manages pinned pairing identity, monotonic sequence checks, and bounded idempotent receipts."""

    def __init__(
        self,
        *,
        worker_id: str,
        shared_secret: bytes,
        max_journal_entries: int = DEFAULT_MAX_JOURNAL_ENTRIES,
        debug_mode: bool | None = None,
        max_debug_events: int = 128,
    ) -> None:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be a non-empty string.")
        if not isinstance(shared_secret, (bytes, bytearray)) or len(shared_secret) < MIN_SHARED_SECRET_BYTES:
            raise ValueError(f"shared_secret must be at least {MIN_SHARED_SECRET_BYTES} bytes.")
        if max_journal_entries < 1:
            raise ValueError(f"max_journal_entries must be >= 1, got {max_journal_entries!r}")

        self.worker_id = worker_id.strip()
        self.session_id = f"gsess_{uuid.uuid4().hex[:12]}"
        self._secret = bytes(shared_secret)
        self._max_journal_entries = int(max_journal_entries)
        self._debug_mode = _is_guest_debug_enabled() if debug_mode is None else bool(debug_mode)
        self._lock = threading.Lock()
        self._last_seq = 0
        self._journal: dict[str, GuestReceiptRecord] = {}
        self._started = time.monotonic()
        self._trace: deque[dict[str, Any]] = deque(maxlen=max(16, int(max_debug_events)))
        self._stats: dict[str, int] = {
            "verified_ok": 0,
            "rejected_malformed": 0,
            "rejected_version": 0,
            "rejected_worker_id": 0,
            "rejected_hmac": 0,
            "rejected_stale_seq": 0,
            "journal_prepared": 0,
            "journal_duplicates": 0,
            "journal_conflicts": 0,
            "journal_evicted": 0,
        }

    def _trace_locked(self, kind: str, **detail: Any) -> None:
        if self._debug_mode:
            self._trace.append(
                {
                    "t_ms": round((time.monotonic() - self._started) * 1000.0, 3),
                    "kind": kind,
                    **({"detail": detail} if detail else {}),
                }
            )
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("guest_session.%s worker=%s %s", kind, self.worker_id, detail or "")

    def verify_incoming(self, msg: dict[str, Any]) -> tuple[bool, str]:
        if not isinstance(msg, dict):
            with self._lock:
                self._stats["rejected_malformed"] += 1
                self._trace_locked("rejected", reason="malformed_message")
            return False, "malformed_message"
        if msg.get("v") != 1:
            with self._lock:
                self._stats["rejected_version"] += 1
                self._trace_locked("rejected", reason="unsupported_version", v=msg.get("v"))
            return False, "unsupported_version"
        if msg.get("worker_id") != self.worker_id:
            with self._lock:
                self._stats["rejected_worker_id"] += 1
                self._trace_locked("rejected", reason="worker_id_mismatch")
            return False, "worker_id_mismatch"
        if not verify_guest_message(self._secret, msg):
            with self._lock:
                self._stats["rejected_hmac"] += 1
                self._trace_locked("rejected", reason="invalid_hmac")
            logger.warning("guest_session.invalid_hmac worker=%s", self.worker_id)
            return False, "invalid_hmac"
        raw_seq = msg.get("seq")
        if type(raw_seq) is not int or raw_seq <= 0:
            with self._lock:
                self._stats["rejected_malformed"] += 1
                self._trace_locked("rejected", reason="invalid_sequence")
            return False, "invalid_sequence"
        with self._lock:
            if raw_seq <= self._last_seq:
                self._stats["rejected_stale_seq"] += 1
                self._trace_locked("rejected", reason="stale_sequence", seq=raw_seq, last_seq=self._last_seq)
                return False, "stale_sequence"
            self._last_seq = raw_seq
            self._stats["verified_ok"] += 1
        return True, "ok"

    def check_or_prepare_action(self, action_id: str, payload: dict[str, Any]) -> tuple[str, GuestReceiptRecord | None]:
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest()[:32]
        with self._lock:
            existing = self._journal.get(action_id)
            if existing is not None:
                if existing.payload_digest != digest:
                    self._stats["journal_conflicts"] += 1
                    self._trace_locked("journal_conflict", action_id=action_id)
                    return "conflict", existing
                self._stats["journal_duplicates"] += 1
                return "duplicate", existing
            rec = GuestReceiptRecord(action_id=action_id, payload_digest=digest, status="prepared", detail="journaled")
            self._journal[action_id] = rec
            self._stats["journal_prepared"] += 1
            while len(self._journal) > self._max_journal_entries:
                self._journal.pop(next(iter(self._journal)), None)
                self._stats["journal_evicted"] += 1
            return "prepared", rec

    def record_receipt(self, action_id: str, status: str, detail: str) -> None:
        with self._lock:
            existing = self._journal.get(action_id)
            if existing is not None:
                self._journal[action_id] = GuestReceiptRecord(
                    action_id=action_id,
                    payload_digest=existing.payload_digest,
                    status=status,
                    detail=detail,
                )

    def debug_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "worker_id": self.worker_id,
                "session_id": self.session_id,
                "debug_mode": self._debug_mode,
                "last_seq": self._last_seq,
                "journal_size": len(self._journal),
                "max_journal_entries": self._max_journal_entries,
                "stats": dict(self._stats),
                "recent_trace": list(self._trace),
            }

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"[GuestSession] worker={snap['worker_id']} seq={snap['last_seq']} "
            f"journal={snap['journal_size']}/{snap['max_journal_entries']} "
            f"ok={s['verified_ok']} hmac_err={s['rejected_hmac']} stale={s['rejected_stale_seq']} "
            f"dup={s['journal_duplicates']} conflict={s['journal_conflicts']}"
        )
