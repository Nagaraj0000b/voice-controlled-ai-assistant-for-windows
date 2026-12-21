"""Guest session state, HMAC-SHA256 pairing verification, and idempotent action journal (Sol Delivery 6)."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import threading
import uuid
from typing import Any


@dataclass(frozen=True)
class GuestReceiptRecord:
    action_id: str
    payload_digest: str
    status: str
    detail: str


def sign_guest_message(secret: bytes, body: dict[str, Any]) -> str:
    canonical = json.dumps({k: v for k, v in body.items() if k != "hmac"}, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(secret, canonical, hashlib.sha256).hexdigest()


def verify_guest_message(secret: bytes, body: dict[str, Any]) -> bool:
    provided = str(body.get("hmac", ""))
    if not provided:
        return False
    expected = sign_guest_message(secret, body)
    return hmac.compare_digest(expected, provided)


class GuestSession:
    """Manages pinned pairing identity, monotonic sequence checks, and duplicate action receipts."""

    def __init__(self, *, worker_id: str, shared_secret: bytes) -> None:
        self.worker_id = worker_id
        self.session_id = f"gsess_{uuid.uuid4().hex[:12]}"
        self._secret = shared_secret
        self._lock = threading.Lock()
        self._last_seq = 0
        self._journal: dict[str, GuestReceiptRecord] = {}

    def verify_incoming(self, msg: dict[str, Any]) -> tuple[bool, str]:
        if msg.get("worker_id") != self.worker_id:
            return False, "worker_id_mismatch"
        if not verify_guest_message(self._secret, msg):
            return False, "invalid_hmac"
        seq = int(msg.get("seq", 0) or 0)
        with self._lock:
            if seq <= self._last_seq:
                return False, "stale_sequence"
            self._last_seq = seq
        return True, "ok"

    def check_or_prepare_action(self, action_id: str, payload: dict[str, Any]) -> tuple[str, GuestReceiptRecord | None]:
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:32]
        with self._lock:
            existing = self._journal.get(action_id)
            if existing is not None:
                if existing.payload_digest != digest:
                    return "conflict", existing
                return "duplicate", existing
            rec = GuestReceiptRecord(action_id=action_id, payload_digest=digest, status="prepared", detail="journaled")
            self._journal[action_id] = rec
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
