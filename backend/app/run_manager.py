"""Single-owner desktop mutation lease, SQLite transactional action ledger, and scoped approvals (Phase 1).

Eliminates every concurrency & authorization race:
- Exactly ONE active desktop mutation lease at a time across Computer Use, direct input,
  browser launches, window focus, and clipboard writes. Concurrent writers get `"busy"`.
- Every accepted run has `(owner_id, request_id, run_id, revision, generation, deadline,
  cancel_event, finalization_lock)` so timeouts, disconnect, and stop signals never leave
  ghost background workers clicking behind the user's back.
- Persists every action transactionally in `%LOCALAPPDATA%\\voice-controlled-ai-assistant-for-windows\\runs.sqlite3`
  BEFORE injection (`prepared`) and AFTER verification (`possibly_issued -> verified|failed|unknown`).
  Rejects request_id reuse with a different payload digest and reconciles interrupted runs read-only.
- Single-use, strict-boolean confirmations bound to `(owner_id, run_id, revision, action_digest, expiry)`.
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Iterator
import uuid

from .bridge_auth import default_appdata_dir
from .input_guard import InputFenceRevokedError, InputGuard

logger = logging.getLogger(__name__)

VALID_ACTION_STATUSES: frozenset[str] = frozenset(
    {"prepared", "possibly_issued", "verified", "failed", "unknown"}
)
_SLOW_DB_OP_MS = 50.0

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


def _is_debug_mode_default() -> bool:
    """Auto-enable lightweight debug ring tracing in pytest or when explicitly opted in."""
    flag = os.environ.get("PILL_DEBUG_RUN_MANAGER", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def compute_digest(payload: Any) -> str:
    """Deterministic SHA-256 hex digest of a JSON-serializable payload (for idempotency checks)."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:32]


class ActionLedger:
    """Transactional SQLite action ledger persisted BEFORE injection and AFTER verification."""

    def __init__(self, db_path: Path | None = None, *, debug_mode: bool | None = None) -> None:
        self._db_path = db_path or (default_appdata_dir() / "runs.sqlite3")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._debug_mode = _is_debug_mode_default() if debug_mode is None else bool(debug_mode)
        self._lock = threading.Lock()
        self._stats: dict[str, Any] = {
            "ops": 0,
            "total_ms": 0.0,
            "max_ms": 0.0,
            "errors": 0,
            "reconciled_actions": 0,
            "reconciled_requests": 0,
            "last_op": "",
        }
        self._init_schema()
        self.reconcile_interrupted_readonly()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA synchronous=FULL;")
            yield conn
        finally:
            conn.close()

    def _record_op_locked(self, op: str, started: float, *, error: bool = False) -> None:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        self._stats["ops"] += 1
        self._stats["total_ms"] += elapsed_ms
        if elapsed_ms > self._stats["max_ms"]:
            self._stats["max_ms"] = elapsed_ms
        if error:
            self._stats["errors"] += 1
        self._stats["last_op"] = op
        if error:
            logger.warning("ledger.%s failed elapsed_ms=%.2f db=%s", op, elapsed_ms, self._db_path.name)
        elif elapsed_ms >= _SLOW_DB_OP_MS:
            logger.warning("ledger.%s slow elapsed_ms=%.2f db=%s", op, elapsed_ms, self._db_path.name)
        elif self._debug_mode and logger.isEnabledFor(logging.DEBUG):
            logger.debug("ledger.%s elapsed_ms=%.2f", op, elapsed_ms)

    @contextmanager
    def _op(self, name: str) -> Iterator[sqlite3.Connection]:
        started = time.perf_counter()
        with self._lock:
            try:
                with self._connect() as conn:
                    yield conn
                self._record_op_locked(name, started)
            except Exception:
                self._record_op_locked(name, started, error=True)
                raise

    def _init_schema(self) -> None:
        with self._op("init_schema") as conn:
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
                CREATE INDEX IF NOT EXISTS idx_actions_inflight
                    ON actions(status)
                    WHERE status IN ('prepared', 'possibly_issued');
                CREATE INDEX IF NOT EXISTS idx_requests_running
                    ON requests(status)
                    WHERE status = 'running';
                """
            )

    def reconcile_interrupted_readonly(self) -> int:
        """On startup, mark previously in-flight rows as interrupted/unknown without replaying."""
        now = _utc_now_iso()
        with self._op("reconcile") as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur_actions = conn.execute(
                    "UPDATE actions SET status = 'unknown', updated_utc = ? "
                    "WHERE status IN ('prepared', 'possibly_issued')",
                    (now,),
                )
                cur_reqs = conn.execute(
                    "UPDATE requests SET status = 'interrupted', updated_utc = ? WHERE status = 'running'",
                    (now,),
                )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            reconciled_actions = int(cur_actions.rowcount or 0)
            reconciled_reqs = int(cur_reqs.rowcount or 0)
            self._stats["reconciled_actions"] += reconciled_actions
            self._stats["reconciled_requests"] += reconciled_reqs
        if reconciled_actions or reconciled_reqs:
            logger.warning(
                "ledger.reconcile actions=%d requests=%d db=%s",
                reconciled_actions,
                reconciled_reqs,
                self._db_path.name,
            )
        return reconciled_actions

    def register_request(
        self, owner_id: str, request_id: str, payload_digest: str, run_id: str
    ) -> tuple[str, dict[str, Any] | None]:
        """Register `(owner_id, request_id)` transactionally.

        Returns:
          - `("new", None)` for a fresh request
          - `("duplicate", prior_result_or_none)` if identical `(owner_id, request_id, payload_digest)` exists
          - `("conflict", None)` if `request_id` was reused with DIFFERENT payload content
        """
        now = _utc_now_iso()
        with self._op("register_request") as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT payload_digest, status, result_json FROM requests WHERE owner_id=? AND request_id=?",
                    (owner_id, request_id),
                ).fetchone()
                if row is not None:
                    existing_digest, status, result_json = row
                    # Read-only hit: ROLLBACK releases write lock with zero WAL frame.
                    conn.execute("ROLLBACK;")
                    if existing_digest != payload_digest:
                        return "conflict", None
                    if not result_json:
                        return "duplicate", {"status": status}
                    try:
                        loaded = json.loads(result_json)
                        return "duplicate", (loaded if isinstance(loaded, dict) else {"status": status, "result": loaded})
                    except json.JSONDecodeError:
                        logger.warning("ledger.register_request corrupt result_json owner=%s request_id=%s", owner_id, request_id)
                        return "duplicate", {"status": status}
                conn.execute(
                    "INSERT INTO requests "
                    "(owner_id, request_id, payload_digest, run_id, status, result_json, created_utc, updated_utc) "
                    "VALUES (?, ?, ?, ?, 'running', NULL, ?, ?)",
                    (owner_id, request_id, payload_digest, run_id, now, now),
                )
                conn.execute("COMMIT;")
                return "new", None
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def finalize_request(self, owner_id: str, request_id: str, status: str, result_summary: dict[str, Any]) -> None:
        now = _utc_now_iso()
        serialized = json.dumps(result_summary, ensure_ascii=True, default=str)
        with self._op("finalize_request") as conn:
            conn.execute(
                "UPDATE requests SET status=?, result_json=?, updated_utc=? WHERE owner_id=? AND request_id=?",
                (status, serialized, now, owner_id, request_id),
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
        now = _utc_now_iso()
        with self._op("record_action_prepared") as conn:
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
        if status not in VALID_ACTION_STATUSES:
            raise ValueError(f"Invalid action ledger status: {status!r}")
        now = _utc_now_iso()
        with self._op("update_action_status") as conn:
            conn.execute(
                "UPDATE actions SET status=?, updated_utc=? "
                "WHERE owner_id=? AND request_id=? AND revision=? AND turn=? AND ordinal=?",
                (status, now, owner_id, request_id, revision, turn, ordinal),
            )

    def get_request(self, owner_id: str, request_id: str) -> dict[str, Any] | None:
        """Fetch persisted request metadata (for diagnostics and tests)."""
        with self._op("get_request") as conn:
            row = conn.execute(
                "SELECT payload_digest, run_id, status, result_json, created_utc, updated_utc "
                "FROM requests WHERE owner_id=? AND request_id=?",
                (owner_id, request_id),
            ).fetchone()
        if row is None:
            return None
        parsed_result: Any = None
        if row[3]:
            try:
                parsed_result = json.loads(row[3])
            except json.JSONDecodeError:
                parsed_result = row[3]
        return {
            "owner_id": owner_id,
            "request_id": request_id,
            "payload_digest": row[0],
            "run_id": row[1],
            "status": row[2],
            "result": parsed_result,
            "created_utc": row[4],
            "updated_utc": row[5],
        }

    def get_actions(self, owner_id: str, request_id: str) -> list[dict[str, Any]]:
        with self._op("get_actions") as conn:
            rows = conn.execute(
                "SELECT revision, turn, ordinal, provider_call_id, action_kind, target_fingerprint, status "
                "FROM actions WHERE owner_id=? AND request_id=? ORDER BY revision, turn, ordinal",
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

    def debug_snapshot(self) -> dict[str, Any]:
        """Return thread-safe SQLite latency and reconciliation telemetry."""
        with self._lock:
            ops = int(self._stats["ops"])
            total_ms = float(self._stats["total_ms"])
            return {
                "db_path": str(self._db_path),
                "debug_mode": self._debug_mode,
                "ops": ops,
                "total_ms": round(total_ms, 3),
                "avg_ms": round(total_ms / ops, 3) if ops else 0.0,
                "max_ms": round(float(self._stats["max_ms"]), 3),
                "errors": int(self._stats["errors"]),
                "reconciled_actions": int(self._stats["reconciled_actions"]),
                "reconciled_requests": int(self._stats["reconciled_requests"]),
                "last_op": str(self._stats["last_op"]),
            }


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
    created_monotonic: float = field(default_factory=time.monotonic)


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
    created_monotonic: float = field(default_factory=time.monotonic)


class RunManager:
    """Coordinates exclusive desktop mutation leases, scoped cancellation, and bound confirmations."""

    MAX_TRACKED_RUNS = 256
    MAX_TOMBSTONES = 512
    MAX_PENDING_CONFIRMATIONS = 256
    TOMBSTONE_TTL_S = 300.0

    def __init__(
        self,
        *,
        input_guard: InputGuard | None = None,
        ledger: ActionLedger | None = None,
        debug_mode: bool | None = None,
        max_debug_events: int = 128,
    ) -> None:
        self.input_guard = input_guard or InputGuard()
        self.ledger = ledger or ActionLedger(debug_mode=debug_mode)
        self._debug_mode = _is_debug_mode_default() if debug_mode is None else bool(debug_mode)
        self._lock = threading.Lock()
        self._release_cond = threading.Condition(self._lock)
        self._active: ActiveLease | None = None
        self._runs_by_id: dict[str, ActiveLease] = {}
        self._runs_by_request: dict[tuple[str, str], ActiveLease] = {}
        self._confirmations: dict[str, PendingConfirmation] = {}
        self._cancelled_tombstones: dict[tuple[str, str], float] = {}
        self._revoking_run_id: str | None = None
        self._reserving_key: tuple[str, str] | None = None
        self._bumping_run_id: str | None = None
        self._started_monotonic = time.monotonic()
        self._events: deque[dict[str, Any]] = deque(maxlen=max(16, int(max_debug_events)))
        self._stats: dict[str, int | float] = {
            "leases_acquired": 0,
            "leases_finalized": 0,
            "busy_rejections": 0,
            "conflict_rejections": 0,
            "duplicate_hits": 0,
            "tombstone_rejections": 0,
            "cancellations": 0,
            "revision_bumps": 0,
            "emergency_stops": 0,
            "revoke_errors": 0,
            "confirmations_created": 0,
            "confirmations_approved": 0,
            "confirmations_denied": 0,
            "confirmations_expired": 0,
            "wait_cancelling_calls": 0,
            "wait_cancelling_total_ms": 0.0,
        }

    def _trace_locked(self, event: str, *, run_id: str | None = None, owner_id: str | None = None, **detail: Any) -> None:
        if self._debug_mode:
            entry: dict[str, Any] = {
                "t_ms": round((time.monotonic() - self._started_monotonic) * 1000.0, 3),
                "event": event,
            }
            if run_id is not None:
                entry["run_id"] = run_id
            if owner_id is not None:
                entry["owner_id"] = owner_id
            if detail:
                entry["detail"] = detail
            self._events.append(entry)
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("run_manager.%s run_id=%s owner=%s %s", event, run_id or "-", owner_id or "-", detail or "")

    def _invalidate_confirmations_locked(
        self,
        *,
        reason: str,
        run_id: str | None = None,
        owner_id: str | None = None,
        below_revision: int | None = None,
    ) -> int:
        count = 0
        for conf in self._confirmations.values():
            if conf.event.is_set():
                continue
            if run_id is not None and conf.run_id != run_id:
                continue
            if owner_id is not None and conf.owner_id != owner_id:
                continue
            if below_revision is not None and conf.revision >= below_revision:
                continue
            conf.approved = False
            conf.reason = reason
            conf.event.set()
            count += 1
        return count

    def _revoke_input_safely(
        self,
        *,
        context: str,
        expected_gen: int | None = None,
        emergency: bool = False,
        run_id: str | None = None,
        owner_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Invoke `input_guard.revoke` outside `self._lock` without wedging lease cleanup on error."""
        try:
            return self.input_guard.revoke(emergency=emergency, expected_gen=expected_gen)
        except Exception as exc:
            logger.exception("run_manager.%s revoke_failed run_id=%s gen=%s", context, run_id or "-", expected_gen)
            with self._lock:
                self._stats["revoke_errors"] += 1
                self._trace_locked("revoke_error", run_id=run_id, owner_id=owner_id, context=context, error=str(exc))
            return None

    def _prune_caches_locked(self, now: float | None = None) -> None:
        """Keep tracked finalized runs, cancel tombstones, and stale confirmations bounded."""
        now_mono = time.monotonic() if now is None else now

        if self._cancelled_tombstones:
            for k in [k for k, ts in self._cancelled_tombstones.items() if now_mono - ts > self.TOMBSTONE_TTL_S]:
                self._cancelled_tombstones.pop(k, None)
            while len(self._cancelled_tombstones) > self.MAX_TOMBSTONES:
                self._cancelled_tombstones.pop(next(iter(self._cancelled_tombstones)), None)

        if self._confirmations:
            for cid in [cid for cid, c in self._confirmations.items() if now_mono > c.expires_monotonic]:
                conf = self._confirmations.pop(cid, None)
                if conf is not None and not conf.event.is_set():
                    conf.approved = False
                    conf.reason = "expired"
                    conf.event.set()
                    self._stats["confirmations_expired"] += 1
            while len(self._confirmations) > self.MAX_PENDING_CONFIRMATIONS:
                dropped = self._confirmations.pop(next(iter(self._confirmations)), None)
                if dropped is not None and not dropped.event.is_set():
                    dropped.approved = False
                    dropped.reason = "evicted"
                    dropped.event.set()

        if len(self._runs_by_id) > self.MAX_TRACKED_RUNS:
            to_evict = len(self._runs_by_id) - self.MAX_TRACKED_RUNS
            evict_ids: list[str] = []
            for rid, lease in self._runs_by_id.items():
                if lease.finalized and lease is not self._active:
                    evict_ids.append(rid)
                    if len(evict_ids) >= to_evict:
                        break
            for rid in evict_ids:
                lease = self._runs_by_id.pop(rid, None)
                if lease is not None:
                    self._runs_by_request.pop((lease.owner_id, lease.request_id), None)

    def get_active(self) -> ActiveLease | None:
        with self._lock:
            return self._active

    def wait_for_cancelling_release(self, owner_id: str, timeout_s: float = 0.75) -> bool:
        """Wait via condition variable until the owner's cancelling/revoking lease fully releases."""
        started = time.monotonic()
        deadline = started + max(0.0, float(timeout_s))
        with self._release_cond:
            self._stats["wait_cancelling_calls"] += 1
            while True:
                act = self._active
                is_owner_cancelling = (
                    act is not None and not act.finalized and act.owner_id == owner_id and act.cancel_event.is_set()
                )
                is_owner_revoking = self._revoking_run_id is not None and (act is None or act.owner_id == owner_id)
                if not is_owner_cancelling and not is_owner_revoking:
                    self._stats["wait_cancelling_total_ms"] += (time.monotonic() - started) * 1000.0
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    elapsed_ms = (time.monotonic() - started) * 1000.0
                    self._stats["wait_cancelling_total_ms"] += elapsed_ms
                    self._trace_locked(
                        "wait_cancelling_timeout",
                        owner_id=owner_id,
                        run_id=act.run_id if act else self._revoking_run_id,
                        waited_ms=round(elapsed_ms, 2),
                    )
                    return False
                self._release_cond.wait(timeout=remaining)

    def get_run(self, owner_id: str, *, run_id: str | None = None, request_id: str | None = None) -> ActiveLease | None:
        with self._lock:
            lease = self._runs_by_id.get(run_id) if run_id else (
                self._runs_by_request.get((owner_id, request_id)) if request_id else None
            )
            return lease if (lease and lease.owner_id == owner_id) else None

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

        SQLite idempotency registration executes outside `self._lock` under `_reserving_key`
        so emergency stops and cancellations never stall behind disk I/O.
        """
        if not math.isfinite(deadline_seconds) or deadline_seconds <= 0:
            raise ValueError(f"deadline_seconds must be a finite positive number, got {deadline_seconds!r}")

        digest = compute_digest({"tool": tool_name, "args": args_payload})
        run_id = uuid.uuid4().hex
        now = time.monotonic()

        with self._lock:
            if self.input_guard.is_emergency_stopped:
                self._trace_locked("reserve_rejected", owner_id=owner_id, request_id=request_id, reason="emergency_stopped")
                return None, "emergency_stopped", None

            tomb_ts = self._cancelled_tombstones.pop((owner_id, request_id), None)
            if tomb_ts is not None and (now - tomb_ts) <= self.TOMBSTONE_TTL_S:
                self._stats["tombstone_rejections"] += 1
                self._trace_locked("reserve_rejected", owner_id=owner_id, request_id=request_id, reason="cancelled_before_accept")
                return None, "cancelled_before_accept", None

            if (
                self._reserving_key is not None
                or self._revoking_run_id is not None
                or (self._active is not None and not self._active.finalized)
            ):
                self._stats["busy_rejections"] += 1
                self._trace_locked(
                    "reserve_rejected",
                    owner_id=owner_id,
                    request_id=request_id,
                    reason="busy",
                    active_run_id=self._active.run_id if self._active else None,
                    revoking_run_id=self._revoking_run_id,
                )
                return None, "busy", None

            self._reserving_key = (owner_id, request_id)

        try:
            reg_status, prior = self.ledger.register_request(owner_id, request_id, digest, run_id)
        except Exception:
            with self._release_cond:
                self._reserving_key = None
                self._release_cond.notify_all()
            raise

        abort_reason: str | None = None
        lease: ActiveLease | None = None

        with self._release_cond:
            try:
                if reg_status == "conflict":
                    self._stats["conflict_rejections"] += 1
                    self._trace_locked("reserve_rejected", owner_id=owner_id, request_id=request_id, reason="request_id_conflict")
                    return None, "request_id_conflict", None
                if reg_status == "duplicate":
                    self._stats["duplicate_hits"] += 1
                    self._trace_locked("reserve_duplicate", owner_id=owner_id, request_id=request_id)
                    return None, "duplicate_request", prior

                now_commit = time.monotonic()
                tomb_ts_late = self._cancelled_tombstones.pop((owner_id, request_id), None)
                if self.input_guard.is_emergency_stopped:
                    abort_reason = "emergency_stopped"
                elif tomb_ts_late is not None and (now_commit - tomb_ts_late) <= self.TOMBSTONE_TTL_S:
                    self._stats["tombstone_rejections"] += 1
                    abort_reason = "cancelled_before_accept"
                else:
                    try:
                        gen = self.input_guard.acquire_generation()
                    except InputFenceRevokedError:
                        abort_reason = "emergency_stopped"
                    else:
                        lease = ActiveLease(
                            owner_id=owner_id,
                            request_id=request_id,
                            run_id=run_id,
                            tool_name=tool_name,
                            revision=1,
                            generation=gen,
                            deadline_monotonic=now_commit + float(deadline_seconds),
                            created_monotonic=now_commit,
                        )
                        self._active = lease
                        self._runs_by_id[run_id] = lease
                        self._runs_by_request[(owner_id, request_id)] = lease
                        self._stats["leases_acquired"] += 1
                        self._prune_caches_locked(now_commit)
                        self._trace_locked("lease_acquired", run_id=run_id, owner_id=owner_id, tool=tool_name, gen=gen, request_id=request_id)
            finally:
                self._reserving_key = None
                if lease is None:
                    self._release_cond.notify_all()

        if abort_reason is not None:
            try:
                self.ledger.finalize_request(owner_id, request_id, abort_reason, {"state": abort_reason, "run_id": run_id})
            except Exception:
                logger.exception("ledger.finalize_request failed during reserve abort run_id=%s", run_id)
            with self._lock:
                self._trace_locked("reserve_aborted", run_id=run_id, owner_id=owner_id, request_id=request_id, reason=abort_reason)
            return None, abort_reason, None

        return lease, None, None

    def bump_revision(
        self, owner_id: str, run_id: str, *, expected_revision: int | None = None
    ) -> tuple[int | None, str | None]:
        """Fence the previous revision cleanly (used for mid-run steering) and invalidate old approvals."""
        with self._release_cond:
            while (
                self._bumping_run_id == run_id
                and self._active is not None
                and self._active.run_id == run_id
                and not self._active.finalized
            ):
                self._release_cond.wait(timeout=0.05)

            lease = self._active
            if not lease or lease.run_id != run_id or lease.owner_id != owner_id or lease.finalized:
                return None, "run_not_active"
            if expected_revision is not None and lease.revision != expected_revision:
                return None, "stale_revision"
            if self.input_guard.is_emergency_stopped:
                return None, "emergency_stopped"

            self._bumping_run_id = run_id
            old_gen = lease.generation
            lease.revision += 1
            new_rev = lease.revision
            invalidated = self._invalidate_confirmations_locked(
                reason="revision_changed", run_id=run_id, below_revision=new_rev
            )

        orphan_gen: int | None = None
        result: tuple[int | None, str | None] = (new_rev, None)
        try:
            self._revoke_input_safely(context="bump_revision", expected_gen=old_gen, run_id=run_id, owner_id=owner_id)
            try:
                new_gen = self.input_guard.acquire_generation()
            except InputFenceRevokedError:
                with self._lock:
                    self._trace_locked("revision_aborted_estop", run_id=run_id, owner_id=owner_id, rev=new_rev)
                result = (None, "emergency_stopped")
            else:
                with self._lock:
                    if self._active is lease and not lease.finalized and lease.revision == new_rev:
                        lease.generation = new_gen
                        self._stats["revision_bumps"] += 1
                        self._trace_locked(
                            "revision_bumped", run_id=run_id, owner_id=owner_id, rev=new_rev, gen=new_gen, invalidated=invalidated
                        )
                    else:
                        orphan_gen = new_gen
                        result = (None, "run_not_active")
        finally:
            with self._release_cond:
                if self._bumping_run_id == run_id:
                    self._bumping_run_id = None
                self._release_cond.notify_all()

        if orphan_gen is not None:
            self._revoke_input_safely(context="bump_revision_orphan", expected_gen=orphan_gen, run_id=run_id, owner_id=owner_id)

        return result

    def finalize_lease(self, run_id: str, *, status: str, terminal_result: dict[str, Any]) -> bool:
        """Compare-and-set single terminal transition (`revoking -> released`) releasing owned input first."""
        with self._lock:
            lease = self._runs_by_id.get(run_id)
            if not lease or lease.finalized:
                return False
            lease.finalized = True
            lease.state = status
            lease.terminal_result = terminal_result
            if self._active is lease:
                self._revoking_run_id = run_id
            self._invalidate_confirmations_locked(reason="run_finalized", run_id=run_id)
            gen_to_revoke = lease.generation

        try:
            self._revoke_input_safely(context="finalize_lease", expected_gen=gen_to_revoke, run_id=run_id, owner_id=lease.owner_id)
        finally:
            with self._release_cond:
                if self._active is lease:
                    self._active = None
                if self._revoking_run_id == run_id:
                    self._revoking_run_id = None
                self._stats["leases_finalized"] += 1
                self._trace_locked(
                    "lease_finalized",
                    run_id=run_id,
                    owner_id=lease.owner_id,
                    status=status,
                    duration_ms=round((time.monotonic() - lease.created_monotonic) * 1000.0, 2),
                )
                self._release_cond.notify_all()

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
        target_run_id: str | None = None
        with self._lock:
            lease = self._active
            if not lease or lease.finalized:
                if request_id and not run_id:
                    self._cancelled_tombstones[(owner_id, request_id)] = time.monotonic()
                    self._prune_caches_locked()
                    self._trace_locked("tombstone_recorded", owner_id=owner_id, request_id=request_id)
                    return True, "tombstone_recorded"
                return False, "no_active_run"
            if lease.owner_id != owner_id:
                self._trace_locked("cancel_rejected", run_id=lease.run_id, owner_id=owner_id, reason="forbidden_owner")
                return False, "forbidden_owner"
            if run_id and lease.run_id != run_id:
                return False, "run_mismatch"
            if request_id and lease.request_id != request_id:
                self._cancelled_tombstones[(owner_id, request_id)] = time.monotonic()
                self._prune_caches_locked()
                self._trace_locked("tombstone_recorded", owner_id=owner_id, request_id=request_id)
                return True, "tombstone_recorded"
            if revision is not None and lease.revision != revision:
                return False, "stale_revision"
            lease.cancel_event.set()
            gen_to_revoke = lease.generation
            target_run_id = lease.run_id
            self._invalidate_confirmations_locked(reason="cancelled", run_id=lease.run_id)
            self._stats["cancellations"] += 1
            self._trace_locked("run_cancelled", run_id=target_run_id, owner_id=owner_id, rev=lease.revision)

        if gen_to_revoke is not None:
            self._revoke_input_safely(context="cancel_run", expected_gen=gen_to_revoke, run_id=target_run_id, owner_id=owner_id)
        return True, "accepted"

    def cancel_owner_disconnect(self, owner_id: str) -> bool:
        """When one WS client disconnects, cancel ONLY that owner's active run."""
        gen_to_revoke: int | None = None
        target_run_id: str | None = None
        with self._lock:
            lease = self._active
            if not lease or lease.finalized or lease.owner_id != owner_id:
                return False
            lease.cancel_event.set()
            gen_to_revoke = lease.generation
            target_run_id = lease.run_id
            self._invalidate_confirmations_locked(reason="owner_disconnected", owner_id=owner_id)
            self._stats["cancellations"] += 1
            self._trace_locked("owner_disconnected", run_id=target_run_id, owner_id=owner_id)

        if gen_to_revoke is not None:
            self._revoke_input_safely(context="cancel_owner_disconnect", expected_gen=gen_to_revoke, run_id=target_run_id, owner_id=owner_id)
        return True

    def emergency_stop_global(self) -> dict[str, Any]:
        """Global hardware/hotkey Emergency Stop: revokes input fence, denies all approvals, requires explicit re-arm."""
        with self._lock:
            active_id = self._active.run_id if self._active and not self._active.finalized else None
            if self._active and not self._active.finalized:
                self._active.cancel_event.set()
            self._invalidate_confirmations_locked(reason="emergency_stop")
            self._stats["emergency_stops"] += 1
            self._trace_locked("emergency_stop", run_id=active_id)
        return self.input_guard.revoke(emergency=True)

    def rearm_emergency_stop(self) -> dict[str, Any]:
        """Explicit re-arm after emergency stop."""
        res = self.input_guard.rearm()
        with self._lock:
            self._trace_locked("emergency_rearmed", generation=res.get("generation"))
        return res

    def create_confirmation(
        self,
        *,
        owner_id: str,
        run_id: str,
        revision: int,
        action_digest: str,
        ttl_seconds: float = 45.0,
    ) -> PendingConfirmation:
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError(f"ttl_seconds must be a finite positive number, got {ttl_seconds!r}")
        now = time.monotonic()
        cid = f"conf_{uuid.uuid4().hex[:12]}"
        conf = PendingConfirmation(
            confirm_id=cid,
            owner_id=owner_id,
            run_id=run_id,
            revision=revision,
            action_digest=action_digest,
            expires_monotonic=now + float(ttl_seconds),
            created_monotonic=now,
        )
        with self._lock:
            self._confirmations[cid] = conf
            if len(self._confirmations) > self.MAX_PENDING_CONFIRMATIONS:
                self._prune_caches_locked(now)
            self._stats["confirmations_created"] += 1
            self._trace_locked("confirmation_created", run_id=run_id, owner_id=owner_id, confirm_id=cid, rev=revision)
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
                self._stats["confirmations_expired"] += 1
                self._trace_locked("confirmation_expired", run_id=conf.run_id, owner_id=owner_id, confirm_id=confirm_id)
                return False, "expired"
            conf.approved = approved
            conf.reason = "approved" if approved else "denied"
            conf.event.set()
            self._stats["confirmations_approved" if approved else "confirmations_denied"] += 1
            self._trace_locked("confirmation_resolved", run_id=conf.run_id, owner_id=owner_id, confirm_id=confirm_id, reason=conf.reason)
            return True, conf.reason

    def _close_confirmation_locked(self, conf: PendingConfirmation, *, reason: str) -> tuple[bool, str]:
        if not conf.event.is_set():
            conf.approved = False
            conf.reason = reason
            conf.event.set()
            if reason == "expired":
                self._stats["confirmations_expired"] += 1
            self._trace_locked("confirmation_closed", run_id=conf.run_id, owner_id=conf.owner_id, confirm_id=conf.confirm_id, reason=reason)
        return bool(conf.approved is True), conf.reason

    def wait_for_confirmation(self, conf: PendingConfirmation, cancel_event: threading.Event | None) -> tuple[bool, str]:
        """Block cleanly until approved, denied, expired, or cancelled without split-brain races."""
        try:
            while True:
                if conf.event.is_set():
                    with self._lock:
                        return bool(conf.approved is True), conf.reason
                if cancel_event is not None and cancel_event.is_set():
                    with self._lock:
                        return self._close_confirmation_locked(conf, reason="cancelled")
                if self.input_guard.is_emergency_stopped:
                    with self._lock:
                        return self._close_confirmation_locked(conf, reason="emergency_stop")
                remaining = conf.expires_monotonic - time.monotonic()
                if remaining <= 0:
                    with self._lock:
                        return self._close_confirmation_locked(conf, reason="expired")
                # Without an external cancel_event, all manager signals wake conf.event directly.
                wait_slice = min(0.05, remaining) if cancel_event is not None else remaining
                if conf.event.wait(timeout=wait_slice):
                    with self._lock:
                        return bool(conf.approved is True), conf.reason
        finally:
            with self._lock:
                self._confirmations.pop(conf.confirm_id, None)

    def debug_snapshot(self) -> dict[str, Any]:
        """Return a thread-safe JSON-serializable state & telemetry snapshot for testing/debugging."""
        now = time.monotonic()
        with self._lock:
            act = self._active
            active_info = (
                {
                    "run_id": act.run_id,
                    "owner_id": act.owner_id,
                    "request_id": act.request_id,
                    "tool_name": act.tool_name,
                    "revision": act.revision,
                    "generation": act.generation,
                    "state": act.state,
                    "finalized": act.finalized,
                    "cancel_set": act.cancel_event.is_set(),
                    "age_ms": round((now - act.created_monotonic) * 1000.0, 2),
                    "remaining_deadline_ms": round(max(0.0, (act.deadline_monotonic - now) * 1000.0), 2),
                }
                if act is not None
                else None
            )
            pending_confs = [
                {
                    "confirm_id": c.confirm_id,
                    "run_id": c.run_id,
                    "owner_id": c.owner_id,
                    "revision": c.revision,
                    "reason": c.reason,
                    "resolved": c.event.is_set(),
                    "ttl_remaining_ms": round(max(0.0, (c.expires_monotonic - now) * 1000.0), 2),
                }
                for c in self._confirmations.values()
            ]
            snapshot: dict[str, Any] = {
                "debug_mode": self._debug_mode,
                "uptime_ms": round((now - self._started_monotonic) * 1000.0, 2),
                "emergency_stopped": self.input_guard.is_emergency_stopped,
                "guard_generation": self.input_guard.generation,
                "active": active_info,
                "reserving": self._reserving_key,
                "revoking_run_id": self._revoking_run_id,
                "tracked_runs": len(self._runs_by_id),
                "tombstones": len(self._cancelled_tombstones),
                "pending_confirmations": pending_confs,
                "stats": {k: (round(v, 3) if isinstance(v, float) else v) for k, v in self._stats.items()},
                "recent_events": list(self._events),
            }
        snapshot["ledger"] = self.ledger.debug_snapshot()
        return snapshot

    def format_debug_report(self) -> str:
        """Render a compact diagnostic summary for test failures and incident triage."""
        snap = self.debug_snapshot()
        act = snap["active"]
        act_str = (
            f"{act['run_id'][:8]} owner={act['owner_id']} tool={act['tool_name']} "
            f"rev={act['revision']} gen={act['generation']} cancel={act['cancel_set']} age={act['age_ms']}ms"
            if act
            else "none"
        )
        s = snap["stats"]
        ld = snap["ledger"]
        lines = [
            f"[RunManager] estop={snap['emergency_stopped']} gen={snap['guard_generation']} "
            f"active=({act_str}) revoking={snap['revoking_run_id']} reserving={snap['reserving']}",
            f"  counters: acquired={s['leases_acquired']} finalized={s['leases_finalized']} "
            f"busy={s['busy_rejections']} conflict={s['conflict_rejections']} dup={s['duplicate_hits']} "
            f"cancel={s['cancellations']} rev_bumps={s['revision_bumps']} revoke_err={s['revoke_errors']}",
            f"  caches: runs={snap['tracked_runs']}/{self.MAX_TRACKED_RUNS} "
            f"tombstones={snap['tombstones']}/{self.MAX_TOMBSTONES} "
            f"confirmations={len(snap['pending_confirmations'])}/{self.MAX_PENDING_CONFIRMATIONS}",
            f"  ledger: ops={ld['ops']} avg={ld['avg_ms']}ms max={ld['max_ms']}ms "
            f"errors={ld['errors']} reconciled=(actions:{ld['reconciled_actions']}, reqs:{ld['reconciled_requests']})",
        ]
        recent = snap["recent_events"][-8:]
        if recent:
            lines.append("  recent_events:")
            for ev in recent:
                lines.append(
                    f"    +{ev['t_ms']}ms {ev['event']} run={str(ev.get('run_id', '-'))[:8]} "
                    f"owner={ev.get('owner_id', '-')} {ev.get('detail', '')}"
                )
        return "\n".join(lines)
