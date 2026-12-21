"""Per-owner 15-minute task checkpoint store for safe multi-turn follow-ups (Phase 4).

Enables follow-up voice instructions like "finish the rest of the elephant" or
"now select 10 minutes" without replaying already-verified strokes/submissions or
storing sensitive data (NEVER persists raw frames, audio, clipboard, or provider secrets!).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import threading
import time
from typing import Any
import uuid

DEFAULT_CHECKPOINT_TTL_S = 15 * 60.0  # 15 minutes after last verified step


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
    """In-memory per-owner checkpoint store with strict 15-minute expiry and forget support."""

    def __init__(self, ttl_seconds: float = DEFAULT_CHECKPOINT_TTL_S) -> None:
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._tasks: dict[str, TaskCheckpoint] = {}

    def _prune_locked(self) -> None:
        cutoff = time.monotonic() - self._ttl
        expired = [tid for tid, cp in self._tasks.items() if cp.updated_monotonic < cutoff]
        for tid in expired:
            self._tasks.pop(tid, None)

    def create(self, *, owner_id: str, goal: str, target_binding: dict[str, Any] | None = None) -> TaskCheckpoint:
        with self._lock:
            self._prune_locked()
            cp = TaskCheckpoint(
                task_id=f"task_{uuid.uuid4().hex[:10]}",
                owner_id=owner_id,
                goal=goal[:400],
                target_binding=dict(target_binding or {}),
            )
            self._tasks[cp.task_id] = cp
            return cp

    def get(self, owner_id: str, task_id: str) -> TaskCheckpoint | None:
        with self._lock:
            self._prune_locked()
            cp = self._tasks.get(task_id)
            if cp and cp.owner_id == owner_id:
                return cp
            return None

    def update(
        self,
        owner_id: str,
        task_id: str,
        *,
        verified_fact: str | None = None,
        remaining_subgoals: list[str] | None = None,
        verified_stroke_ids: list[str] | None = None,
        uncertain_action: str | None = None,
        target_binding: dict[str, Any] | None = None,
        revision: int | None = None,
    ) -> TaskCheckpoint | None:
        with self._lock:
            self._prune_locked()
            cp = self._tasks.get(task_id)
            if not cp or cp.owner_id != owner_id:
                return None
            if verified_fact:
                cp.verified_facts.append(verified_fact[:160])
            if remaining_subgoals is not None:
                cp.remaining_subgoals = [s[:160] for s in remaining_subgoals[:20]]
            if verified_stroke_ids:
                for sid in verified_stroke_ids:
                    if sid not in cp.verified_stroke_ids:
                        cp.verified_stroke_ids.append(sid)
            if uncertain_action:
                cp.uncertain_actions.append(uncertain_action[:160])
            if target_binding:
                cp.target_binding.update(target_binding)
            if revision is not None:
                cp.revision = revision
            cp.updated_monotonic = time.monotonic()
            return cp

    def resolve_compatible(self, owner_id: str, *, active_hwnd: int | None = None) -> list[TaskCheckpoint]:
        """Return active checkpoints compatible with the current owner (strictly scoped by HWND when supplied)."""
        with self._lock:
            self._prune_locked()
            matches = [cp for cp in self._tasks.values() if cp.owner_id == owner_id]
            if active_hwnd:
                hwnd_matches = [cp for cp in matches if cp.target_binding.get("hwnd") == active_hwnd]
                return sorted(hwnd_matches, key=lambda c: c.updated_monotonic, reverse=True)
            return sorted(matches, key=lambda c: c.updated_monotonic, reverse=True)

    def forget(self, owner_id: str, task_id: str | None = None) -> int:
        with self._lock:
            if task_id:
                cp = self._tasks.get(task_id)
                if cp and cp.owner_id == owner_id:
                    self._tasks.pop(task_id, None)
                    return 1
                return 0
            to_del = [tid for tid, cp in self._tasks.items() if cp.owner_id == owner_id]
            for tid in to_del:
                self._tasks.pop(tid, None)
            return len(to_del)
