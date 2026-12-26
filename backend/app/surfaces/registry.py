"""Server-owned registry of active execution surfaces with owner scoping, O(1) run lookup, and bounds."""

from __future__ import annotations

import logging
import threading
from typing import Any

from .base import Surface, SurfaceBinding

logger = logging.getLogger(__name__)

DEFAULT_MAX_SURFACES = 128
DEFAULT_MAX_RUN_BINDINGS = 512


class SurfaceRegistry:
    """Tracks bound surfaces per owner and prevents cross-surface or foreign-owner access."""

    def __init__(
        self,
        *,
        max_surfaces: int = DEFAULT_MAX_SURFACES,
        max_run_bindings: int = DEFAULT_MAX_RUN_BINDINGS,
    ) -> None:
        if max_surfaces < 1:
            raise ValueError(f"max_surfaces must be >= 1, got {max_surfaces!r}")
        if max_run_bindings < 1:
            raise ValueError(f"max_run_bindings must be >= 1, got {max_run_bindings!r}")
        self._max_surfaces = int(max_surfaces)
        self._max_run_bindings = int(max_run_bindings)
        self._lock = threading.Lock()
        self._surfaces: dict[str, Surface] = {}
        self._by_run: dict[str, str] = {}
        self._runs_by_surface: dict[str, set[str]] = {}
        self._stats: dict[str, int] = {
            "registered": 0,
            "unregistered": 0,
            "runs_bound": 0,
            "runs_unbound": 0,
            "owner_denied": 0,
            "evicted_surfaces": 0,
            "evicted_runs": 0,
        }

    def _remove_surface_locked(self, surface_id: str) -> Surface | None:
        surf = self._surfaces.pop(surface_id, None)
        run_ids = self._runs_by_surface.pop(surface_id, None)
        if run_ids:
            for rid in run_ids:
                if self._by_run.get(rid) == surface_id:
                    self._by_run.pop(rid, None)
        return surf

    def register(self, surface: Surface, *, run_id: str | None = None) -> SurfaceBinding:
        binding = surface.binding
        sid = binding.surface_id
        with self._lock:
            existing = self._surfaces.get(sid)
            if existing is not None and existing.binding.owner_id != binding.owner_id:
                self._stats["owner_denied"] += 1
                logger.warning("surface_registry.hijack_blocked surface_id=%s", sid)
                raise ValueError(f"Surface '{sid}' is already registered to a different owner.")
            if run_id:
                prev_sid = self._by_run.get(run_id)
                if prev_sid is not None and prev_sid != sid:
                    prev_surf = self._surfaces.get(prev_sid)
                    if prev_surf is not None and prev_surf.binding.owner_id != binding.owner_id:
                        self._stats["owner_denied"] += 1
                        raise ValueError(f"Run '{run_id}' is already bound to a different owner.")
                    prev_runs = self._runs_by_surface.get(prev_sid)
                    if prev_runs is not None:
                        prev_runs.discard(run_id)

            self._surfaces[sid] = surface
            self._stats["registered"] += 1
            if run_id:
                self._by_run[run_id] = sid
                self._runs_by_surface.setdefault(sid, set()).add(run_id)
                self._stats["runs_bound"] += 1

            while len(self._by_run) > self._max_run_bindings:
                old_rid = next(iter(self._by_run))
                if old_rid == run_id:
                    break
                old_sid = self._by_run.pop(old_rid, None)
                if old_sid is not None and old_sid in self._runs_by_surface:
                    self._runs_by_surface[old_sid].discard(old_rid)
                self._stats["evicted_runs"] += 1

            while len(self._surfaces) > self._max_surfaces:
                victim_sid = next((k for k in self._surfaces if k != sid), None)
                if victim_sid is None:
                    break
                self._remove_surface_locked(victim_sid)
                self._stats["evicted_surfaces"] += 1

        return binding

    def get(self, surface_id: str, *, owner_id: str | None = None) -> Surface | None:
        with self._lock:
            surf = self._surfaces.get(surface_id)
            if surf is None:
                return None
            if owner_id is not None and surf.binding.owner_id != owner_id:
                self._stats["owner_denied"] += 1
                return None
            return surf

    def get_for_run(self, run_id: str, *, owner_id: str | None = None) -> Surface | None:
        with self._lock:
            sid = self._by_run.get(run_id)
            if not sid:
                return None
            surf = self._surfaces.get(sid)
            if surf is None:
                return None
            if owner_id is not None and surf.binding.owner_id != owner_id:
                self._stats["owner_denied"] += 1
                return None
            return surf

    def unbind_run(self, run_id: str, *, owner_id: str | None = None) -> bool:
        """Detach a completed run's binding without tearing down a reusable surface."""
        with self._lock:
            sid = self._by_run.get(run_id)
            if not sid:
                return False
            surf = self._surfaces.get(sid)
            if owner_id is not None and surf is not None and surf.binding.owner_id != owner_id:
                self._stats["owner_denied"] += 1
                return False
            self._by_run.pop(run_id, None)
            if sid in self._runs_by_surface:
                self._runs_by_surface[sid].discard(run_id)
            self._stats["runs_unbound"] += 1
            return True

    def unregister(self, surface_id: str, *, owner_id: str | None = None) -> Surface | None:
        with self._lock:
            surf = self._surfaces.get(surface_id)
            if surf is None:
                return None
            if owner_id is not None and surf.binding.owner_id != owner_id:
                self._stats["owner_denied"] += 1
                return None
            removed = self._remove_surface_locked(surface_id)
            if removed is not None:
                self._stats["unregistered"] += 1
            return removed

    def list_bindings(self, *, owner_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for surf in self._surfaces.values():
                b = surf.binding
                if owner_id is not None and b.owner_id != owner_id:
                    continue
                out.append(
                    {
                        "surface_id": b.surface_id,
                        "kind": b.kind,
                        "isolation": b.isolation,
                        "epoch": b.instance_epoch,
                        "account_alias": b.account_alias,
                        "capabilities": sorted(b.capabilities),
                        "width": b.width,
                        "height": b.height,
                    }
                )
            return out

    def debug_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "surfaces": len(self._surfaces),
                "max_surfaces": self._max_surfaces,
                "run_bindings": len(self._by_run),
                "max_run_bindings": self._max_run_bindings,
                "stats": dict(self._stats),
            }

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"[SurfaceRegistry] surfaces={snap['surfaces']}/{snap['max_surfaces']} "
            f"runs={snap['run_bindings']}/{snap['max_run_bindings']} "
            f"reg={s['registered']} unreg={s['unregistered']} owner_denied={s['owner_denied']} "
            f"evicted=(surf:{s['evicted_surfaces']}, runs:{s['evicted_runs']})"
        )
