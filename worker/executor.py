"""Guest-local fenced executor enforcing watchdog lease validity before any input (Sol Delivery 6)."""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable

from .session import GuestSession
from .watchdog import LeaseWatchdog

logger = logging.getLogger(__name__)

_VALID_RECEIPT_STATUSES: frozenset[str] = frozenset({"issued", "rejected", "uncertain"})


class GuestExecutor:
    """Executes serialized, journaled, lease-fenced actions strictly inside the guest user session."""

    def __init__(
        self,
        *,
        session: GuestSession,
        watchdog: LeaseWatchdog,
        perform_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        release_fn: Callable[[], int] | None = None,
    ) -> None:
        self._session = session
        self._watchdog = watchdog
        self._perform_fn = perform_fn
        self._release_fn = release_fn
        self._exec_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._stats: dict[str, int] = {
            "executed": 0,
            "rejected_invalid": 0,
            "rejected_lease": 0,
            "rejected_conflict": 0,
            "duplicates": 0,
            "driver_errors": 0,
            "expirations_handled": 0,
            "release_errors": 0,
        }

    def _inc(self, key: str) -> None:
        with self._stats_lock:
            self._stats[key] += 1

    def execute_action(self, *, generation: int, action_id: str, op: str, args: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(action_id, str) or not action_id.strip():
            self._inc("rejected_invalid")
            return {"status": "rejected", "reason": "invalid_action_id", "action_id": str(action_id)}
        if not isinstance(op, str) or not op.strip() or not isinstance(args, dict):
            self._inc("rejected_invalid")
            return {"status": "rejected", "reason": "invalid_action_payload", "action_id": action_id}

        # Serialize execution so lease-check -> journal -> local driver dispatch has no TOCTOU gap
        # and concurrent duplicate action_ids never race past each other.
        with self._exec_lock:
            if not self._watchdog.is_valid(generation):
                self._inc("rejected_lease")
                return {"status": "rejected", "reason": "lease_expired_or_revoked", "action_id": action_id}

            prep_state, rec = self._session.check_or_prepare_action(action_id, {"op": op, "args": args})
            if prep_state == "conflict":
                self._inc("rejected_conflict")
                return {"status": "rejected", "reason": "action_id_payload_conflict", "action_id": action_id}
            if prep_state == "duplicate" and rec is not None:
                self._inc("duplicates")
                return {"status": rec.status, "reason": "duplicate_cached_receipt", "action_id": action_id, "detail": rec.detail}

            if self._perform_fn is None:
                self._session.record_receipt(action_id, "rejected", "no_local_driver_bound")
                return {"status": "rejected", "reason": "no_local_driver_bound", "action_id": action_id}

            try:
                out = self._perform_fn(op, args)
                if not isinstance(out, dict):
                    raise TypeError(f"Guest driver returned non-dict result ({type(out).__name__}).")
                raw_st = str(out.get("status", "issued"))
                st = raw_st if raw_st in _VALID_RECEIPT_STATUSES else "uncertain"
                detail = str(out.get("detail", "ok"))
                self._session.record_receipt(action_id, st, detail)
                self._inc("executed")
                return {"status": st, "action_id": action_id, "data": out}
            except Exception as exc:
                logger.exception("guest_executor.perform_failed action_id=%s op=%s", action_id, op)
                self._session.record_receipt(action_id, "uncertain", str(exc))
                self._inc("driver_errors")
                return {"status": "uncertain", "action_id": action_id, "error": str(exc)}

    def handle_lease_expired(self, generation: int) -> dict[str, Any]:
        self._inc("expirations_handled")
        if self._release_fn is None:
            return {"fenced": True, "generation": generation, "released_owned": 0}
        try:
            released = int(self._release_fn())
            return {"fenced": True, "generation": generation, "released_owned": released}
        except Exception as exc:
            logger.exception("guest_executor.release_failed gen=%d", generation)
            self._inc("release_errors")
            return {"fenced": False, "generation": generation, "released_owned": 0, "error": str(exc)}

    def debug_snapshot(self) -> dict[str, Any]:
        with self._stats_lock:
            stats = dict(self._stats)
        return {
            "stats": stats,
            "session": self._session.debug_snapshot(),
            "watchdog": self._watchdog.debug_snapshot(),
        }

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        s = snap["stats"]
        return "\n".join(
            [
                f"[GuestExecutor] exec={s['executed']} dup={s['duplicates']} "
                f"rej_lease={s['rejected_lease']} rej_conflict={s['rejected_conflict']} "
                f"rej_invalid={s['rejected_invalid']} driver_err={s['driver_errors']} release_err={s['release_errors']}",
                "  " + self._session.format_debug_report(),
                "  " + self._watchdog.format_debug_report(),
            ]
        )
