"""Sequenced per-run event buffer and gap-recovery snapshot engine for Control v2 (Phase 4).

Retains the last 256 events plus canonical final outcome per run so a reconnecting
client calling `get_run(after_seq=N)` receives either exact missed events in
`O(missed)` time or a canonical `run_snapshot` if older events rolled off the ring
buffer or the client cursor desynchronized.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from itertools import islice
import logging
import os
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

MAX_EVENTS_PER_RUN = 256
DEFAULT_MAX_TRACKED_RUNS = 64


def _is_events_debug_enabled() -> bool:
    flag = os.environ.get("PILL_DEBUG_EVENTS", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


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
    created_monotonic: float = field(default_factory=time.monotonic)
    updated_monotonic: float = field(default_factory=time.monotonic)
    events: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=MAX_EVENTS_PER_RUN))


class RunEventHub:
    """Thread-safe sequenced event journal backing `/ws/control` v2 replay & snapshots."""

    def __init__(
        self,
        *,
        max_runs: int = DEFAULT_MAX_TRACKED_RUNS,
        max_events_per_run: int = MAX_EVENTS_PER_RUN,
        debug_mode: bool | None = None,
        max_debug_events: int = 128,
    ) -> None:
        if max_runs < 1:
            raise ValueError(f"max_runs must be >= 1, got {max_runs!r}")
        if max_events_per_run < 1:
            raise ValueError(f"max_events_per_run must be >= 1, got {max_events_per_run!r}")
        self._max_runs = int(max_runs)
        self._max_events_per_run = int(max_events_per_run)
        self._debug_mode = _is_events_debug_enabled() if debug_mode is None else bool(debug_mode)
        self._lock = threading.Lock()
        self._by_run: dict[str, _RunEventLog] = {}
        self._by_req: dict[tuple[str, str], str] = {}
        self._started_monotonic = time.monotonic()
        self._trace: deque[dict[str, Any]] = deque(maxlen=max(16, int(max_debug_events)))
        self._stats: dict[str, int] = {
            "runs_opened": 0,
            "runs_evicted": 0,
            "events_appended": 0,
            "events_dropped_unknown_run": 0,
            "replays_served": 0,
            "snapshots_served": 0,
            "gap_rollovers": 0,
            "desync_snapshots": 0,
            "forbidden_reads": 0,
        }

    def _record_trace_locked(self, kind: str, *, run_id: str | None = None, owner_id: str | None = None, **detail: Any) -> None:
        if self._debug_mode:
            entry: dict[str, Any] = {
                "t_ms": round((time.monotonic() - self._started_monotonic) * 1000.0, 3),
                "kind": kind,
            }
            if run_id is not None:
                entry["run_id"] = run_id
            if owner_id is not None:
                entry["owner_id"] = owner_id
            if detail:
                entry["detail"] = detail
            self._trace.append(entry)
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("event_hub.%s run_id=%s owner=%s %s", kind, run_id or "-", owner_id or "-", detail or "")

    def _evict_runs_locked(self, *, protect_run_id: str) -> None:
        """Keep tracked runs bounded, preferring to evict oldest terminal runs before active ones."""
        while len(self._by_run) > self._max_runs:
            victim_id: str | None = None
            for rid, log in self._by_run.items():
                if rid != protect_run_id and log.terminal_result is not None:
                    victim_id = rid
                    break
            if victim_id is None:
                for rid in self._by_run:
                    if rid != protect_run_id:
                        victim_id = rid
                        break
            if victim_id is None:
                break
            old = self._by_run.pop(victim_id, None)
            if old is not None:
                if self._by_req.get((old.owner_id, old.request_id)) == victim_id:
                    self._by_req.pop((old.owner_id, old.request_id), None)
                self._stats["runs_evicted"] += 1
                self._record_trace_locked("run_evicted", run_id=victim_id, owner_id=old.owner_id, terminal=old.terminal_result is not None)

    def open_run(self, *, owner_id: str, request_id: str, run_id: str, task_id: str) -> None:
        now = time.monotonic()
        with self._lock:
            existing = self._by_run.get(run_id)
            if existing is not None and self._by_req.get((existing.owner_id, existing.request_id)) == run_id:
                self._by_req.pop((existing.owner_id, existing.request_id), None)

            log = _RunEventLog(
                owner_id=owner_id,
                request_id=request_id,
                run_id=run_id,
                task_id=task_id,
                created_monotonic=now,
                updated_monotonic=now,
                events=deque(maxlen=self._max_events_per_run),
            )
            self._by_run[run_id] = log
            self._by_req[(owner_id, request_id)] = run_id
            self._stats["runs_opened"] += 1
            self._evict_runs_locked(protect_run_id=run_id)
            self._record_trace_locked("run_opened", run_id=run_id, owner_id=owner_id, request_id=request_id, task_id=task_id)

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
        """Assign the next monotonically increasing `seq` to `event`, store a copy, and return a copy."""
        with self._lock:
            log = self._by_run.get(run_id)
            if log is None:
                self._stats["events_dropped_unknown_run"] += 1
                self._record_trace_locked("append_unknown_run", run_id=run_id, event_type=event.get("type"))
                logger.warning("event_hub.append dropped event for unknown run_id=%s", run_id)
                return dict(event)
            log.seq += 1
            log.updated_monotonic = time.monotonic()
            if revision is not None:
                log.revision = revision
            if state is not None:
                log.state = state
            if clear_approval:
                log.pending_approval = None
            elif pending_approval is not None:
                log.pending_approval = dict(pending_approval)
            if terminal_result is not None:
                log.terminal_result = dict(terminal_result)

            stamped = {
                "v": 2,
                **event,
                "run_id": run_id,
                "revision": log.revision,
                "seq": log.seq,
            }
            log.events.append(stamped)
            self._stats["events_appended"] += 1
            # Return an isolated copy so caller transport mutations never corrupt stored journal entries.
            return dict(stamped)

    def replay_or_snapshot(
        self,
        *,
        owner_id: str,
        run_id: str | None = None,
        request_id: str | None = None,
        after_seq: int = 0,
    ) -> dict[str, Any]:
        """Return missed sequenced events after `after_seq`, or a canonical `run_snapshot` on gap/desync."""
        if type(after_seq) is bool or not isinstance(after_seq, int):
            raise ValueError(f"after_seq must be an integer, got {type(after_seq).__name__}")
        cursor = max(0, after_seq)

        with self._lock:
            rid = run_id or (self._by_req.get((owner_id, request_id)) if request_id else None)
            log = self._by_run.get(rid) if rid else None
            if log is None:
                return {"v": 2, "type": "run_snapshot", "found": False, "run_id": run_id, "request_id": request_id}
            if log.owner_id != owner_id:
                self._stats["forbidden_reads"] += 1
                self._record_trace_locked("forbidden_read", run_id=log.run_id, owner_id=owner_id)
                return {"v": 2, "type": "run_snapshot", "found": False, "error": "forbidden_owner"}

            earliest_seq = int(log.events[0]["seq"]) if log.events else (log.seq + 1)
            gap_rolled_over = log.seq > 0 and (cursor + 1 < earliest_seq)
            cursor_desynced = cursor > log.seq

            if gap_rolled_over or cursor_desynced:
                self._stats["snapshots_served"] += 1
                if gap_rolled_over:
                    self._stats["gap_rollovers"] += 1
                if cursor_desynced:
                    self._stats["desync_snapshots"] += 1
                self._record_trace_locked(
                    "snapshot_served",
                    run_id=log.run_id,
                    owner_id=owner_id,
                    after_seq=cursor,
                    earliest_seq=earliest_seq,
                    last_seq=log.seq,
                    desynced=cursor_desynced,
                )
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
                    "pending_approval": dict(log.pending_approval) if log.pending_approval is not None else None,
                    "terminal_result": dict(log.terminal_result) if log.terminal_result is not None else None,
                }

            # O(1) when caught up, O(missed) via contiguous sequence offset otherwise.
            if cursor == log.seq or not log.events:
                missed: list[dict[str, Any]] = []
            else:
                offset = max(0, cursor - earliest_seq + 1)
                missed = [dict(ev) for ev in islice(log.events, offset, None)]

            self._stats["replays_served"] += 1
            self._record_trace_locked(
                "replay_served",
                run_id=log.run_id,
                owner_id=owner_id,
                after_seq=cursor,
                returned=len(missed),
                last_seq=log.seq,
            )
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
                "terminal_result": dict(log.terminal_result) if log.terminal_result is not None else None,
            }

    def debug_snapshot(self) -> dict[str, Any]:
        """Return a thread-safe JSON-serializable state & telemetry snapshot."""
        now = time.monotonic()
        with self._lock:
            runs = [
                {
                    "run_id": log.run_id,
                    "owner_id": log.owner_id,
                    "state": log.state,
                    "revision": log.revision,
                    "seq": log.seq,
                    "buffered": len(log.events),
                    "has_pending_approval": log.pending_approval is not None,
                    "terminal": log.terminal_result is not None,
                    "age_ms": round((now - log.created_monotonic) * 1000.0, 2),
                }
                for log in self._by_run.values()
            ]
            return {
                "debug_mode": self._debug_mode,
                "max_runs": self._max_runs,
                "max_events_per_run": self._max_events_per_run,
                "tracked_runs": len(self._by_run),
                "stats": dict(self._stats),
                "runs": runs,
                "recent_trace": list(self._trace),
            }

    def format_debug_report(self) -> str:
        """Render a compact summary of event journal counters and active runs."""
        snap = self.debug_snapshot()
        s = snap["stats"]
        lines = [
            f"[RunEventHub] runs={snap['tracked_runs']}/{snap['max_runs']} "
            f"opened={s['runs_opened']} evicted={s['runs_evicted']} appended={s['events_appended']} "
            f"dropped={s['events_dropped_unknown_run']} replays={s['replays_served']} "
            f"snapshots={s['snapshots_served']} (gap={s['gap_rollovers']}, desync={s['desync_snapshots']}) "
            f"forbidden={s['forbidden_reads']}"
        ]
        for r in snap["runs"][-6:]:
            lines.append(
                f"  run={r['run_id'][:8]} owner={r['owner_id']} state={r['state']} "
                f"rev={r['revision']} seq={r['seq']} buf={r['buffered']} term={r['terminal']}"
            )
        return "\n".join(lines)
