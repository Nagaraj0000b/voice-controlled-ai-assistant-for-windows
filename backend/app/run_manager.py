"""Single-owner desktop mutation lease, SQLite transactional action ledger, and scoped approvals (Phase 1).

Eliminates every concurrency & authorization race:
- Exactly ONE active desktop mutation lease at a time across Computer Use, direct input,
  browser launches, window focus, and clipboard writes. Concurrent writers get `"busy"`.
- Every accepted run has `(owner_id, request_id, run_id, revision, generation, deadline,
  cancel_event, finalization_lock)` so timeouts, disconnect, and stop signals never leave
  ghost background workers clicking behind the user's back.
- Persists every action transactionally in `%LOCALAPPDATA%\\GeminiLiveWindows\\runs.sqlite3`
  BEFORE injection (`prepared`) and AFTER verification (`possibly_issued -> verified|failed|unknown`).
  Rejects request_id reuse with a different payload digest and reconciles interrupted runs read-only.
- Single-use, strict-boolean confirmations bound to `(owner_id, run_id, revision, action_digest, expiry)`.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Iterator
import uuid

from .bridge_auth import default_appdata_dir
from .input_guard import InputGuard

MUTATING_TOOLS: frozenset[str] = frozenset(
    {
        "computer_use",
        "focus_window",
        "manage_window",
        "close_window",
        "open_url",
        "web_search",
        "launch_app",
        "click_ui_element",
        "mouse_click",
        "mouse_move_drag",
        "mouse_scroll",
        "keyboard_type",
        "calculator_compute",
        "keyboard_hotkey",
        "media_control",
        "clipboard_action",
        "file_action",
        "run_command",
        "system_power",
        "mouse_draw_strokes",
        "draw_in_canvas",
        "browser_task",
        "browser_tabs",
        "browser_act",
        "open_windows_setting",
        "organize_windows",
        "uia_set_value",
        "web_act",
        "ui_act",
        "act_batch",
    }
)


def compute_digest(payload: Any) -> str:
    """Deterministic SHA-256 hex digest of a JSON-serializable payload (for idempotency checks)."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:32]


class ActionLedger:
    """Transactional SQLite action ledger persisted BEFORE injection and AFTER verification."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = db_path or (default_appdata_dir() / "runs.sqlite3")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()
        self.reconcile_interrupted_readonly()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        try:
            conn.execute("PRAGMA synchronous=FULL;")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS requests (
                        owner_id TEXT NOT NULL,
                        request_id TEXT NOT NULL,
                        payload_digest TEXT NOT NULL,
                        run_id TEXT NOT NULL,
                        status TEXT NOT NULL,
                        result_json TEXT,
                        created_utc TEXT NOT NULL,
                        updated_utc TEXT NOT NULL,
                        PRIMARY KEY (owner_id, request_id)
                    );
                    CREATE TABLE IF NOT EXISTS actions (
                        owner_id TEXT NOT NULL,
                        request_id TEXT NOT NULL,
                        revision INTEGER NOT NULL,
                        turn INTEGER NOT NULL,
                        ordinal INTEGER NOT NULL,
                        provider_call_id TEXT,
                        action_kind TEXT NOT NULL,
                        target_fingerprint TEXT NOT NULL,
                        status TEXT NOT NULL,
                        created_utc TEXT NOT NULL,
                        updated_utc TEXT NOT NULL,
                        PRIMARY KEY (owner_id, request_id, revision, turn, ordinal)
                    );
                    """
                )

    def reconcile_interrupted_readonly(self) -> int:
        """On startup, mark any previously in-flight `prepared`/`possibly_issued` rows as `unknown` without replaying."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    "UPDATE actions SET status = 'unknown', updated_utc = ? WHERE status IN ('prepared', 'possibly_issued')",
                    (now,),
                )
                return int(cur.rowcount or 0)

    def register_request(
        self, owner_id: str, request_id: str, payload_digest: str, run_id: str
    ) -> tuple[str, dict[str, Any] | None]:
        """Register `(owner_id, request_id)` transactionally.

        Returns:
          - `("new", None)` for a fresh request
          - `("duplicate", prior_result_or_none)` if identical `(owner_id, request_id, payload_digest)` already exists
          - `("conflict", None)` if `request_id` was reused with DIFFERENT payload content!
        """
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    row = conn.execute(
                        "SELECT payload_digest, status, result_json FROM requests WHERE owner_id=? AND request_id=?",
                        (owner_id, request_id),
                    ).fetchone()
                    if row is not None:
                        existing_digest, status, result_json = row
                        conn.execute("COMMIT;")
                        if existing_digest != payload_digest:
                            return "conflict", None
                        parsed = json.loads(result_json) if result_json else {"status": status}
                        return "duplicate", parsed
                    conn.execute(
                        "INSERT INTO requests (owner_id, request_id, payload_digest, run_id, status, result_json, created_utc, updated_utc) VALUES (?, ?, ?, ?, 'running', NULL, ?, ?)",
                        (owner_id, request_id, payload_digest, run_id, now, now),
                    )
                    conn.execute("COMMIT;")
                    return "new", None
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

    def finalize_request(self, owner_id: str, request_id: str, status: str, result_summary: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE requests SET status=?, result_json=?, updated_utc=? WHERE owner_id=? AND request_id=?",
                    (status, json.dumps(result_summary, ensure_ascii=True), now, owner_id, request_id),
                )

    def record_action_prepared(
        self,
        *,
        owner_id: str,
        request_id: str,
        revision: int,
        turn: int,
        ordinal: int,
        provider_call_id: str | None,
        action_kind: str,
        target_fingerprint: str,
    ) -> None:
        """Persist action intent transactionally BEFORE OS input injection."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO actions
                    (owner_id, request_id, revision, turn, ordinal, provider_call_id, action_kind, target_fingerprint, status, created_utc, updated_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'prepared', ?, ?)
                    """,
                    (owner_id, request_id, revision, turn, ordinal, provider_call_id, action_kind, target_fingerprint, now, now),
                )

    def update_action_status(
        self,
        *,
        owner_id: str,
        request_id: str,
        revision: int,
        turn: int,
        ordinal: int,
        status: str,  # "possibly_issued" | "verified" | "failed" | "unknown"
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE actions SET status=?, updated_utc=? WHERE owner_id=? AND request_id=? AND revision=? AND turn=? AND ordinal=?",
                    (status, now, owner_id, request_id, revision, turn, ordinal),
                )

    def get_actions(self, owner_id: str, request_id: str) -> list[dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT revision, turn, ordinal, provider_call_id, action_kind, target_fingerprint, status FROM actions WHERE owner_id=? AND request_id=? ORDER BY revision, turn, ordinal",
                    (owner_id, request_id),
                ).fetchall()
        return [
            {
                "revision": r[0],
                "turn": r[1],
                "ordinal": r[2],
                "provider_call_id": r[3],
                "action_kind": r[4],
                "target_fingerprint": r[5],
                "status": r[6],
            }
            for r in rows
        ]


@dataclass
class PendingConfirmation:
    confirm_id: str
    owner_id: str
    run_id: str
    revision: int
    action_digest: str
    expires_monotonic: float
    event: threading.Event = field(default_factory=threading.Event)
    approved: bool | None = None
    reason: str = "pending"


@dataclass
class ActiveLease:
    """Exclusive desktop mutation lease bound to one owner, run, revision, and deadline."""

    owner_id: str
    request_id: str
    run_id: str
    tool_name: str
    revision: int
    generation: int
    deadline_monotonic: float
    cancel_event: threading.Event = field(default_factory=threading.Event)
    finalized: bool = False
    state: str = "accepted"
    last_seq: int = 0
    terminal_result: dict[str, Any] | None = None


class RunManager:
    """Coordinates exclusive desktop mutation leases, scoped cancellation, and bound confirmations."""

    MAX_TRACKED_RUNS = 256
    MAX_TOMBSTONES = 512
    TOMBSTONE_TTL_S = 300.0

    def __init__(self, *, input_guard: InputGuard | None = None, ledger: ActionLedger | None = None) -> None:
        self.input_guard = input_guard or InputGuard()
        self.ledger = ledger or ActionLedger()
        self._lock = threading.Lock()
        self._active: ActiveLease | None = None
        self._runs_by_id: dict[str, ActiveLease] = {}
        self._runs_by_request: dict[tuple[str, str], ActiveLease] = {}
        self._confirmations: dict[str, PendingConfirmation] = {}
        self._cancelled_tombstones: dict[tuple[str, str], float] = {}
        self._revoking_run_id: str | None = None

    def _prune_caches_locked(self) -> None:
        """Keep tracked finalized runs and cancel tombstones bounded during long sessions."""
        now = time.monotonic()
        if self._cancelled_tombstones:
            expired = [k for k, ts in self._cancelled_tombstones.items() if now - ts > self.TOMBSTONE_TTL_S]
            for k in expired:
                self._cancelled_tombstones.pop(k, None)
            while len(self._cancelled_tombstones) > self.MAX_TOMBSTONES:
                oldest_k = next(iter(self._cancelled_tombstones))
                self._cancelled_tombstones.pop(oldest_k, None)
        if len(self._runs_by_id) > self.MAX_TRACKED_RUNS:
            to_evict = len(self._runs_by_id) - self.MAX_TRACKED_RUNS
            for rid in list(self._runs_by_id.keys()):
                if to_evict <= 0:
                    break
                lease = self._runs_by_id.get(rid)
                if lease is not None and lease.finalized and lease is not self._active:
                    self._runs_by_id.pop(rid, None)
                    self._runs_by_request.pop((lease.owner_id, lease.request_id), None)
                    to_evict -= 1

    def get_active(self) -> ActiveLease | None:
        with self._lock:
            return self._active

    def wait_for_cancelling_release(self, owner_id: str, timeout_s: float = 0.75) -> None:
        """If the same owner's active lease is already cancelling, wait briefly for its cleanup."""
        deadline = time.monotonic() + max(0.0, timeout_s)
        while time.monotonic() < deadline:
            with self._lock:
                act = self._active
                if act is None or act.finalized:
                    return
                if act.owner_id != owner_id or not act.cancel_event.is_set():
                    return
            time.sleep(0.02)

    def get_run(self, owner_id: str, *, run_id: str | None = None, request_id: str | None = None) -> ActiveLease | None:
        with self._lock:
            lease = None
            if run_id:
                lease = self._runs_by_id.get(run_id)
            elif request_id:
                lease = self._runs_by_request.get((owner_id, request_id))
            if lease and lease.owner_id == owner_id:
                return lease
            return None

    def reserve_mutation(
        self,
        *,
        owner_id: str,
        request_id: str,
        tool_name: str,
        args_payload: Any,
        deadline_seconds: float = 150.0,
    ) -> tuple[ActiveLease | None, str | None, dict[str, Any] | None]:
        """Synchronously reserve the single desktop mutation lease before starting any worker.

        Returns `(lease, error_code, duplicate_prior_result)`:
        - `(lease, None, None)` on success
        - `(None, "emergency_stopped", None)` if emergency stop latch has not been re-armed
        - `(None, "busy", None)` if another mutation holds the lease
        - `(None, "request_id_conflict", None)` if `request_id` was reused with different content
        - `(None, "duplicate_request", prior_result)` if exact same request was already processed
        """
        digest = compute_digest({"tool": tool_name, "args": args_payload})
        run_id = uuid.uuid4().hex

        with self._lock:
            if self.input_guard.is_emergency_stopped:
                return None, "emergency_stopped", None
            if (owner_id, request_id) in self._cancelled_tombstones:
                self._cancelled_tombstones.pop((owner_id, request_id), None)
                return None, "cancelled_before_accept", None
            if self._revoking_run_id is not None or (self._active is not None and not self._active.finalized):
                return None, "busy", None

            reg_status, prior = self.ledger.register_request(owner_id, request_id, digest, run_id)
            if reg_status == "conflict":
                return None, "request_id_conflict", None
            if reg_status == "duplicate":
                return None, "duplicate_request", prior

            gen = self.input_guard.acquire_generation()
            lease = ActiveLease(
                owner_id=owner_id,
                request_id=request_id,
                run_id=run_id,
                tool_name=tool_name,
                revision=1,
                generation=gen,
                deadline_monotonic=time.monotonic() + deadline_seconds,
            )
            self._active = lease
            self._runs_by_id[run_id] = lease
            self._runs_by_request[(owner_id, request_id)] = lease
            self._prune_caches_locked()
            return lease, None, None

    def bump_revision(self, owner_id: str, run_id: str, *, expected_revision: int | None = None) -> tuple[int | None, str | None]:
        """Fence the previous revision cleanly (used for mid-run steering) and invalidate old approvals."""
        with self._lock:
            lease = self._active
            if not lease or lease.run_id != run_id or lease.owner_id != owner_id or lease.finalized:
                return None, "run_not_active"
            if expected_revision is not None and lease.revision != expected_revision:
                return None, "stale_revision"
            lease.revision += 1
            new_rev = lease.revision
            # Invalidate any pending confirmations tied to older revisions
            for cid, conf in list(self._confirmations.items()):
                if conf.run_id == run_id and conf.revision < new_rev:
                    conf.approved = False
                    conf.reason = "revision_changed"
                    conf.event.set()
            self.input_guard.revoke(emergency=False, expected_gen=lease.generation)
            lease.generation = self.input_guard.acquire_generation()
            return new_rev, None

    def finalize_lease(self, run_id: str, *, status: str, terminal_result: dict[str, Any]) -> bool:
        """Compare-and-set single terminal transition (`revoking -> released`) releasing owned input first."""
        with self._lock:
            lease = self._runs_by_id.get(run_id)
            if not lease or lease.finalized:
                return False
            # Transition into revoking state so NO new lease can start while owned inputs release!
            lease.finalized = True
            lease.state = status
            lease.terminal_result = terminal_result
            if self._active is lease:
                self._revoking_run_id = run_id
            for conf in list(self._confirmations.values()):
                if conf.run_id == run_id and not conf.event.is_set():
                    conf.approved = False
                    conf.reason = "run_finalized"
                    conf.event.set()
            gen_to_revoke = lease.generation

        # Release ONLY inputs owned by this generation outside the manager lock (never touches next job!)
        self.input_guard.revoke(emergency=False, expected_gen=gen_to_revoke)

        with self._lock:
            if self._active is lease:
                self._active = None
            if self._revoking_run_id == run_id:
                self._revoking_run_id = None

        # Keep SQLite DB I/O completely outside the input & manager critical sections
        self.ledger.finalize_request(lease.owner_id, lease.request_id, status, {"state": status, "run_id": run_id})
        return True

    def cancel_run(
        self,
        owner_id: str,
        *,
        run_id: str | None = None,
        request_id: str | None = None,
        revision: int | None = None,
    ) -> tuple[bool, str]:
        """Cancel ONLY a run owned by `owner_id`, or record a pre-accept tombstone by `request_id`."""
        gen_to_revoke: int | None = None
        with self._lock:
            lease = self._active
            if not lease or lease.finalized:
                if request_id and not run_id:
                    self._cancelled_tombstones[(owner_id, request_id)] = time.monotonic()
                    self._prune_caches_locked()
                    return True, "tombstone_recorded"
                return False, "no_active_run"
            if lease.owner_id != owner_id:
                return False, "forbidden_owner"
            if run_id and lease.run_id != run_id:
                return False, "run_mismatch"
            if request_id and lease.request_id != request_id:
                self._cancelled_tombstones[(owner_id, request_id)] = time.monotonic()
                self._prune_caches_locked()
                return True, "tombstone_recorded"
            if revision is not None and lease.revision != revision:
                return False, "stale_revision"
            lease.cancel_event.set()
            gen_to_revoke = lease.generation
            for conf in list(self._confirmations.values()):
                if conf.run_id == lease.run_id:
                    conf.approved = False
                    conf.reason = "cancelled"
                    conf.event.set()
        if gen_to_revoke is not None:
            self.input_guard.revoke(emergency=False, expected_gen=gen_to_revoke)
        return True, "accepted"

    def cancel_owner_disconnect(self, owner_id: str) -> bool:
        """When one WS client disconnects, cancel ONLY that owner's active run."""
        gen_to_revoke: int | None = None
        with self._lock:
            lease = self._active
            if not lease or lease.finalized or lease.owner_id != owner_id:
                return False
            lease.cancel_event.set()
            gen_to_revoke = lease.generation
            for conf in list(self._confirmations.values()):
                if conf.owner_id == owner_id:
                    conf.approved = False
                    conf.reason = "owner_disconnected"
                    conf.event.set()
        if gen_to_revoke is not None:
            self.input_guard.revoke(emergency=False, expected_gen=gen_to_revoke)
        return True

    def emergency_stop_global(self) -> dict[str, Any]:
        """Global hardware/hotkey Emergency Stop: revokes input fence, denies all approvals, requires explicit re-arm."""
        with self._lock:
            if self._active and not self._active.finalized:
                self._active.cancel_event.set()
            for conf in list(self._confirmations.values()):
                conf.approved = False
                conf.reason = "emergency_stop"
                conf.event.set()
        return self.input_guard.revoke(emergency=True)

    def rearm_emergency_stop(self) -> dict[str, Any]:
        """Explicit re-arm after emergency stop."""
        return self.input_guard.rearm()

    def create_confirmation(
        self,
        *,
        owner_id: str,
        run_id: str,
        revision: int,
        action_digest: str,
        ttl_seconds: float = 45.0,
    ) -> PendingConfirmation:
        cid = f"conf_{uuid.uuid4().hex[:12]}"
        conf = PendingConfirmation(
            confirm_id=cid,
            owner_id=owner_id,
            run_id=run_id,
            revision=revision,
            action_digest=action_digest,
            expires_monotonic=time.monotonic() + ttl_seconds,
        )
        with self._lock:
            self._confirmations[cid] = conf
        return conf

    def resolve_confirmation(
        self,
        *,
        owner_id: str,
        confirm_id: str,
        approved: Any,
        run_id: str | None = None,
        revision: int | None = None,
    ) -> tuple[bool, str]:
        """Strict-boolean, single-use, owner+run+revision bound confirmation resolution."""
        # Reject non-boolean approvals (e.g. string "false" must NEVER become True!)
        if type(approved) is not bool:
            return False, "non_boolean_approval"

        with self._lock:
            conf = self._confirmations.get(confirm_id)
            if not conf:
                return False, "unknown_confirm_id"
            if conf.owner_id != owner_id:
                return False, "forbidden_owner"
            if run_id is not None and conf.run_id != run_id:
                return False, "run_mismatch"
            if revision is not None and conf.revision != revision:
                return False, "stale_revision"
            if conf.event.is_set():
                return False, "already_resolved"
            if time.monotonic() > conf.expires_monotonic:
                conf.approved = False
                conf.reason = "expired"
                conf.event.set()
                return False, "expired"
            conf.approved = approved
            conf.reason = "approved" if approved else "denied"
            conf.event.set()
            return True, conf.reason

    def wait_for_confirmation(self, conf: PendingConfirmation, cancel_event: threading.Event | None) -> tuple[bool, str]:
        """Block cleanly until approved, denied, expired, or cancelled."""
        try:
            while True:
                if cancel_event and cancel_event.is_set():
                    return False, "cancelled"
                if self.input_guard.is_emergency_stopped:
                    return False, "emergency_stop"
                remaining = conf.expires_monotonic - time.monotonic()
                if remaining <= 0:
                    with self._lock:
                        if not conf.event.is_set():
                            conf.approved = False
                            conf.reason = "expired"
                            conf.event.set()
                    return False, "expired"
                if conf.event.wait(timeout=min(0.1, remaining)):
                    return bool(conf.approved is True), conf.reason
        finally:
            with self._lock:
                self._confirmations.pop(conf.confirm_id, None)
