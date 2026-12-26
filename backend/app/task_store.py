"""Per-owner 15-minute task checkpoint store for safe multi-turn follow-ups (Phase 4).

Enables follow-up voice instructions like "finish the rest of the elephant" or
"now select 10 minutes" without replaying already-verified strokes/submissions or
storing sensitive data (NEVER persists raw frames, audio, clipboard, or provider secrets!).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import logging
import math
import os
import threading
import time
from typing import Any
import uuid

logger = logging.getLogger(__name__)

DEFAULT_CHECKPOINT_TTL_S = 15 * 60.0  # 15 minutes after last verified step
DEFAULT_MAX_TASKS = 256
DEFAULT_MAX_TASKS_PER_OWNER = 32
MAX_VERIFIED_FACTS = 64
MAX_UNCERTAIN_ACTIONS = 64
MAX_VERIFIED_STROKE_IDS = 512
MAX_SELECTED_OPTIONS = 64
MAX_TARGET_BINDING_KEYS = 32


def _is_task_store_debug_enabled() -> bool:
    flag = os.environ.get("PILL_DEBUG_TASK_STORE", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


@dataclass
class TaskCheckpoint:
    """Redacted per-owner checkpoint representing verified progress on a continuing goal."""

    task_id: str
    owner_id: str
    goal: str
    revision: int = 1
    target_binding: dict[str, Any] = field(default_factory=dict)  # e.g. {"hwnd":..., "process":..., "canvas_rect":...}
    verified_facts: list[str] = field(default_factory=list)
    remaining_subgoals: list[str] = field(default_factory=list)
    selected_options: dict[str, str] = field(default_factory=dict)
    verified_stroke_ids: list[str] = field(default_factory=list)
    uncertain_actions: list[str] = field(default_factory=list)
    updated_monotonic: float = field(default_factory=time.monotonic)
    _stroke_seen: set[str] = field(default_factory=set, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.verified_stroke_ids and not self._stroke_seen:
            self._stroke_seen.update(self.verified_stroke_ids)

    def clone(self) -> TaskCheckpoint:
        """Return an isolated shallow-deep copy safe for concurrent reading outside the store lock."""
        return TaskCheckpoint(
            task_id=self.task_id,
            owner_id=self.owner_id,
            goal=self.goal,
            revision=self.revision,
            target_binding=dict(self.target_binding),
            verified_facts=list(self.verified_facts),
            remaining_subgoals=list(self.remaining_subgoals),
            selected_options=dict(self.selected_options),
            verified_stroke_ids=list(self.verified_stroke_ids),
            uncertain_actions=list(self.uncertain_actions),
            updated_monotonic=self.updated_monotonic,
            _stroke_seen=set(self._stroke_seen),
        )

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "goal": self.goal,
            "revision": self.revision,
            "target_binding": dict(self.target_binding),
            "verified_facts": list(self.verified_facts[-12:]),
            "remaining_subgoals": list(self.remaining_subgoals[:12]),
            "selected_options": dict(self.selected_options),
            "verified_stroke_ids": list(self.verified_stroke_ids),
            "uncertain_actions": list(self.uncertain_actions),
        }


class TaskCheckpointStore:
    """In-memory per-owner checkpoint store with strict TTL expiry, memory bounds, and owner indexing."""

    def __init__(
        self,
        ttl_seconds: float = DEFAULT_CHECKPOINT_TTL_S,
        *,
        max_tasks: int = DEFAULT_MAX_TASKS,
        max_per_owner: int = DEFAULT_MAX_TASKS_PER_OWNER,
        debug_mode: bool | None = None,
        max_debug_events: int = 128,
    ) -> None:
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError(f"ttl_seconds must be a finite positive number, got {ttl_seconds!r}")
        if max_tasks < 1:
            raise ValueError(f"max_tasks must be >= 1, got {max_tasks!r}")
        if max_per_owner < 1:
            raise ValueError(f"max_per_owner must be >= 1, got {max_per_owner!r}")
        self._ttl = float(ttl_seconds)
        self._max_tasks = int(max_tasks)
        self._max_per_owner = int(max_per_owner)
        self._debug_mode = _is_task_store_debug_enabled() if debug_mode is None else bool(debug_mode)
        self._lock = threading.Lock()
        self._tasks: dict[str, TaskCheckpoint] = {}
        self._by_owner: dict[str, set[str]] = {}
        self._started_monotonic = time.monotonic()
        self._trace: deque[dict[str, Any]] = deque(maxlen=max(16, int(max_debug_events)))
        self._stats: dict[str, int] = {
            "created": 0,
            "updated": 0,
            "expired_pruned": 0,
            "evicted": 0,
            "forgotten": 0,
            "resolve_calls": 0,
            "resolve_hits": 0,
            "resolve_misses": 0,
        }

    def _trace_locked(self, kind: str, *, owner_id: str | None = None, task_id: str | None = None, **detail: Any) -> None:
        if self._debug_mode:
            entry: dict[str, Any] = {
                "t_ms": round((time.monotonic() - self._started_monotonic) * 1000.0, 3),
                "kind": kind,
            }
            if owner_id is not None:
                entry["owner_id"] = owner_id
            if task_id is not None:
                entry["task_id"] = task_id
            if detail:
                entry["detail"] = detail
            self._trace.append(entry)
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("task_store.%s owner=%s task=%s %s", kind, owner_id or "-", task_id or "-", detail or "")

    def _remove_locked(self, task_id: str) -> TaskCheckpoint | None:
        cp = self._tasks.pop(task_id, None)
        if cp is not None:
            owner_set = self._by_owner.get(cp.owner_id)
            if owner_set is not None:
                owner_set.discard(task_id)
                if not owner_set:
                    self._by_owner.pop(cp.owner_id, None)
        return cp

    def _prune_locked(self, now: float | None = None) -> int:
        cutoff = (time.monotonic() if now is None else now) - self._ttl
        expired = [tid for tid, cp in self._tasks.items() if cp.updated_monotonic < cutoff]
        for tid in expired:
            self._remove_locked(tid)
        if expired:
            self._stats["expired_pruned"] += len(expired)
            self._trace_locked("expired_pruned", count=len(expired))
        return len(expired)

    def _enforce_bounds_locked(self, owner_id: str, *, protect_task_id: str) -> None:
        owner_ids = self._by_owner.get(owner_id)
        if owner_ids is not None and len(owner_ids) > self._max_per_owner:
            overflow = len(owner_ids) - self._max_per_owner
            candidates = sorted(
                (self._tasks[tid] for tid in owner_ids if tid != protect_task_id and tid in self._tasks),
                key=lambda c: c.updated_monotonic,
            )
            for victim in candidates[:overflow]:
                self._remove_locked(victim.task_id)
                self._stats["evicted"] += 1
                self._trace_locked("evicted_owner_cap", owner_id=owner_id, task_id=victim.task_id)

        if len(self._tasks) > self._max_tasks:
            overflow = len(self._tasks) - self._max_tasks
            candidates = sorted(
                (cp for tid, cp in self._tasks.items() if tid != protect_task_id),
                key=lambda c: c.updated_monotonic,
            )
            for victim in candidates[:overflow]:
                self._remove_locked(victim.task_id)
                self._stats["evicted"] += 1
                self._trace_locked("evicted_global_cap", owner_id=victim.owner_id, task_id=victim.task_id)

    def create(self, *, owner_id: str, goal: str, target_binding: dict[str, Any] | None = None) -> TaskCheckpoint:
        now = time.monotonic()
        raw_binding = dict(list((target_binding or {}).items())[:MAX_TARGET_BINDING_KEYS])
        with self._lock:
            self._prune_locked(now)
            cp = TaskCheckpoint(
                task_id=f"task_{uuid.uuid4().hex[:10]}",
                owner_id=owner_id,
                goal=str(goal)[:400],
                target_binding=raw_binding,
                updated_monotonic=now,
            )
            self._tasks[cp.task_id] = cp
            self._by_owner.setdefault(owner_id, set()).add(cp.task_id)
            self._stats["created"] += 1
            self._enforce_bounds_locked(owner_id, protect_task_id=cp.task_id)
            self._trace_locked("created", owner_id=owner_id, task_id=cp.task_id, hwnd=raw_binding.get("hwnd"))
            return cp.clone()

    def get(self, owner_id: str, task_id: str) -> TaskCheckpoint | None:
        with self._lock:
            self._prune_locked()
            cp = self._tasks.get(task_id)
            if cp and cp.owner_id == owner_id:
                return cp.clone()
            return None

    def update(
        self,
        owner_id: str,
        task_id: str,
        *,
        verified_fact: str | None = None,
        remaining_subgoals: list[str] | None = None,
        selected_options: dict[str, str] | None = None,
        verified_stroke_ids: list[str] | None = None,
        uncertain_action: str | None = None,
        target_binding: dict[str, Any] | None = None,
        revision: int | None = None,
    ) -> TaskCheckpoint | None:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            cp = self._tasks.get(task_id)
            if not cp or cp.owner_id != owner_id:
                return None
            if verified_fact:
                cp.verified_facts.append(verified_fact[:160])
                if len(cp.verified_facts) > MAX_VERIFIED_FACTS:
                    del cp.verified_facts[:-MAX_VERIFIED_FACTS]
            if remaining_subgoals is not None:
                cp.remaining_subgoals = [str(s)[:160] for s in remaining_subgoals[:20]]
            if selected_options:
                for k, v in selected_options.items():
                    if len(cp.selected_options) < MAX_SELECTED_OPTIONS or str(k)[:64] in cp.selected_options:
                        cp.selected_options[str(k)[:64]] = str(v)[:160]
            if verified_stroke_ids:
                for sid in verified_stroke_ids:
                    if sid not in cp._stroke_seen and len(cp.verified_stroke_ids) < MAX_VERIFIED_STROKE_IDS:
                        cp._stroke_seen.add(sid)
                        cp.verified_stroke_ids.append(sid)
            if uncertain_action:
                cp.uncertain_actions.append(uncertain_action[:160])
                if len(cp.uncertain_actions) > MAX_UNCERTAIN_ACTIONS:
                    del cp.uncertain_actions[:-MAX_UNCERTAIN_ACTIONS]
            if target_binding:
                for k, v in target_binding.items():
                    if len(cp.target_binding) < MAX_TARGET_BINDING_KEYS or k in cp.target_binding:
                        cp.target_binding[k] = v
            if revision is not None:
                cp.revision = revision
            cp.updated_monotonic = now
            self._stats["updated"] += 1
            self._trace_locked("updated", owner_id=owner_id, task_id=task_id, rev=cp.revision, strokes=len(cp.verified_stroke_ids))
            return cp.clone()

    def resolve_compatible(self, owner_id: str, *, active_hwnd: int | None = None) -> list[TaskCheckpoint]:
        """Return active checkpoints compatible with the current owner (strictly scoped by HWND when supplied)."""
        with self._lock:
            self._prune_locked()
            self._stats["resolve_calls"] += 1
            owner_ids = self._by_owner.get(owner_id)
            if not owner_ids:
                self._stats["resolve_misses"] += 1
                return []
            matches: list[TaskCheckpoint] = []
            for tid in owner_ids:
                cp = self._tasks.get(tid)
                if cp is None:
                    continue
                if active_hwnd:
                    if cp.target_binding.get("hwnd") == active_hwnd:
                        matches.append(cp)
                else:
                    matches.append(cp)
            matches.sort(key=lambda c: c.updated_monotonic, reverse=True)
            if matches:
                self._stats["resolve_hits"] += 1
            else:
                self._stats["resolve_misses"] += 1
            return [cp.clone() for cp in matches]

    def forget(self, owner_id: str, task_id: str | None = None) -> int:
        with self._lock:
            if task_id:
                cp = self._tasks.get(task_id)
                if cp and cp.owner_id == owner_id:
                    self._remove_locked(task_id)
                    self._stats["forgotten"] += 1
                    self._trace_locked("forgotten", owner_id=owner_id, task_id=task_id)
                    return 1
                return 0
            owner_ids = list(self._by_owner.get(owner_id, ()))
            for tid in owner_ids:
                self._remove_locked(tid)
            if owner_ids:
                self._stats["forgotten"] += len(owner_ids)
                self._trace_locked("forgotten_all", owner_id=owner_id, count=len(owner_ids))
            return len(owner_ids)

    def debug_snapshot(self) -> dict[str, Any]:
        """Return a thread-safe JSON-serializable state & telemetry snapshot."""
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            return {
                "debug_mode": self._debug_mode,
                "ttl_seconds": self._ttl,
                "max_tasks": self._max_tasks,
                "max_per_owner": self._max_per_owner,
                "active_tasks": len(self._tasks),
                "active_owners": len(self._by_owner),
                "stats": dict(self._stats),
                "tasks": [
                    {
                        "task_id": cp.task_id,
                        "owner_id": cp.owner_id,
                        "revision": cp.revision,
                        "hwnd": cp.target_binding.get("hwnd"),
                        "facts": len(cp.verified_facts),
                        "strokes": len(cp.verified_stroke_ids),
                        "age_s": round(max(0.0, now - cp.updated_monotonic), 2),
                    }
                    for cp in self._tasks.values()
                ],
                "recent_trace": list(self._trace),
            }

    def format_debug_report(self) -> str:
        """Render a compact diagnostic summary for test failures and debugging."""
        snap = self.debug_snapshot()
        s = snap["stats"]
        lines = [
            f"[TaskCheckpointStore] tasks={snap['active_tasks']}/{snap['max_tasks']} owners={snap['active_owners']} "
            f"created={s['created']} updated={s['updated']} pruned={s['expired_pruned']} evicted={s['evicted']} "
            f"forgotten={s['forgotten']} resolves={s['resolve_calls']} (hit={s['resolve_hits']}, miss={s['resolve_misses']})"
        ]
        for t in snap["tasks"][-6:]:
            lines.append(
                f"  task={t['task_id']} owner={t['owner_id']} rev={t['revision']} "
                f"hwnd={t['hwnd']} facts={t['facts']} strokes={t['strokes']} age={t['age_s']}s"
            )
        return "\n".join(lines)
