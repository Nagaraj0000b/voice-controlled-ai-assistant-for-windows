"""Server-owned registry of active execution surfaces with owner scoping and epoch rotation."""

from __future__ import annotations

import threading
from typing import Any

from .base import Surface, SurfaceBinding


class SurfaceRegistry:
    """Tracks bound surfaces per owner and prevents cross-surface or foreign-owner access."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._surfaces: dict[str, Surface] = {}
        self._by_run: dict[str, str] = {}

    def register(self, surface: Surface, *, run_id: str | None = None) -> SurfaceBinding:
        binding = surface.binding
        with self._lock:
            self._surfaces[binding.surface_id] = surface
            if run_id:
                self._by_run[run_id] = binding.surface_id
        return binding

    def get(self, surface_id: str, *, owner_id: str | None = None) -> Surface | None:
        with self._lock:
            surf = self._surfaces.get(surface_id)
            if surf is None:
                return None
            if owner_id is not None and surf.binding.owner_id != owner_id:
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
                return None
            return surf

    def unregister(self, surface_id: str) -> Surface | None:
        with self._lock:
            surf = self._surfaces.pop(surface_id, None)
            for rid, sid in list(self._by_run.items()):
                if sid == surface_id:
                    self._by_run.pop(rid, None)
            return surf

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
