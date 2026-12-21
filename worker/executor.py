"""Guest-local fenced executor enforcing watchdog lease validity before any input (Sol Delivery 6)."""

from __future__ import annotations

from typing import Any, Callable

from .session import GuestSession
from .watchdog import LeaseWatchdog


class GuestExecutor:
    """Executes journaled, lease-fenced actions strictly inside the guest user session."""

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

    def execute_action(self, *, generation: int, action_id: str, op: str, args: dict[str, Any]) -> dict[str, Any]:
        if not self._watchdog.is_valid(generation):
            return {"status": "rejected", "reason": "lease_expired_or_revoked", "action_id": action_id}

        prep_state, rec = self._session.check_or_prepare_action(action_id, {"op": op, "args": args})
        if prep_state == "conflict":
            return {"status": "rejected", "reason": "action_id_payload_conflict", "action_id": action_id}
        if prep_state == "duplicate" and rec is not None:
            return {"status": rec.status, "reason": "duplicate_cached_receipt", "action_id": action_id, "detail": rec.detail}

        if self._perform_fn is None:
            self._session.record_receipt(action_id, "rejected", "no_local_driver_bound")
            return {"status": "rejected", "reason": "no_local_driver_bound", "action_id": action_id}

        try:
            out = self._perform_fn(op, args)
            st = str(out.get("status", "issued"))
            self._session.record_receipt(action_id, st, str(out.get("detail", "ok")))
            return {"status": st, "action_id": action_id, "data": out}
        except Exception as exc:
            self._session.record_receipt(action_id, "uncertain", str(exc))
            return {"status": "uncertain", "action_id": action_id, "error": str(exc)}

    def handle_lease_expired(self, generation: int) -> dict[str, Any]:
        released = self._release_fn() if self._release_fn else 0
        return {"fenced": True, "generation": generation, "released_owned": released}
