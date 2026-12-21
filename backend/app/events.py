"""Sequenced per-run event buffer and gap-recovery snapshot engine for Control v2 (Phase 4).

Retains the last 256 events plus canonical final outcome per run so a reconnecting
client calling `get_run(after_seq=N)` receives either exact missed events or a
canonical `run_snapshot` if older events rolled off the ring buffer.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import threading
from typing import Any

MAX_EVENTS_PER_RUN = 256


@dataclass
class _RunEventLog:
    owner_id: str
    request_id: str
    run_id: str
    task_id: str
    revision: int = 1
    state: str = "accepted"
    seq: int = 0
    pending_approval: dict[str, Any] | None = None
    terminal_result: dict[str, Any] | None = None
    events: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=MAX_EVENTS_PER_RUN))


class RunEventHub:
    """Thread-safe sequenced event journal backing `/ws/control` v2 replay & snapshots."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_run: dict[str, _RunEventLog] = {}
        self._by_req: dict[tuple[str, str], str] = {}

    def open_run(self, *, owner_id: str, request_id: str, run_id: str, task_id: str) -> None:
        with self._lock:
            log = _RunEventLog(owner_id=owner_id, request_id=request_id, run_id=run_id, task_id=task_id)
            self._by_run[run_id] = log
            self._by_req[(owner_id, request_id)] = run_id
            # Bound memory to most recent 64 runs
            if len(self._by_run) > 64:
                oldest_id = next(iter(self._by_run))
                old = self._by_run.pop(oldest_id, None)
                if old:
                    self._by_req.pop((old.owner_id, old.request_id), None)

    def append(
        self,
        run_id: str,
        event: dict[str, Any],
        *,
        state: str | None = None,
        revision: int | None = None,
        pending_approval: dict[str, Any] | None = None,
        clear_approval: bool = False,
        terminal_result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Assign the next monotonically increasing `seq` to `event` and store it."""
        with self._lock:
            log = self._by_run.get(run_id)
            if log is None:
                return event
            log.seq += 1
            if revision is not None:
                log.revision = revision
            if state is not None:
                log.state = state
            if clear_approval:
                log.pending_approval = None
            elif pending_approval is not None:
                log.pending_approval = pending_approval
            if terminal_result is not None:
                log.terminal_result = terminal_result

            stamped = {
                "v": 2,
                **event,
                "run_id": run_id,
                "revision": log.revision,
                "seq": log.seq,
            }
            log.events.append(stamped)
            return stamped

    def replay_or_snapshot(
        self,
        *,
        owner_id: str,
        run_id: str | None = None,
        request_id: str | None = None,
        after_seq: int = 0,
    ) -> dict[str, Any]:
        """Return missed sequenced events after `after_seq`, or a canonical `run_snapshot` if truncated."""
        with self._lock:
            rid = run_id or (self._by_req.get((owner_id, request_id)) if request_id else None)
            if not rid or rid not in self._by_run:
                return {"v": 2, "type": "run_snapshot", "found": False, "run_id": run_id, "request_id": request_id}
            log = self._by_run[rid]
            if log.owner_id != owner_id:
                return {"v": 2, "type": "run_snapshot", "found": False, "error": "forbidden_owner"}

            earliest_seq = log.events[0]["seq"] if log.events else log.seq + 1
            if after_seq > 0 and after_seq + 1 < earliest_seq:
                # Gap too old -> return canonical snapshot!
                return {
                    "v": 2,
                    "type": "run_snapshot",
                    "found": True,
                    "run_id": log.run_id,
                    "request_id": log.request_id,
                    "task_id": log.task_id,
                    "state": log.state,
                    "revision": log.revision,
                    "last_seq": log.seq,
                    "pending_approval": log.pending_approval,
                    "terminal_result": log.terminal_result,
                }

            missed = [ev for ev in log.events if int(ev.get("seq", 0)) > after_seq]
            return {
                "v": 2,
                "type": "run_replay",
                "found": True,
                "run_id": log.run_id,
                "request_id": log.request_id,
                "task_id": log.task_id,
                "state": log.state,
                "revision": log.revision,
                "last_seq": log.seq,
                "events": missed,
                "terminal_result": log.terminal_result,
            }
