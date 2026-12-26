"""Server-owned Canvas Registration Registry (Sol Delivery 4).

Never trusts client/model-supplied canvas IDs or guessed monitor-1 rectangles:
- Registers an editable canvas strictly AFTER identifying the real surface, frame,
  window/page identity, safe inset bounds, zoom, and pre-ink fingerprint.
- Fails closed before any pointer motion on ID mismatch, stale frame, lost focus,
  expired TTL, or foreign owner, while keeping stored entries memory-bounded.
"""

from __future__ import annotations

import hashlib
import math
import threading
import time
from typing import Any
import uuid

from .canvas import CanvasRegistration
from .geometry import RectPx

DEFAULT_MAX_CANVAS_ENTRIES = 128


class CanvasRegistry:
    """Server-owned store of active verified canvas registrations scoped per owner."""

    def __init__(self, *, ttl_seconds: float = 300.0, max_entries: int = DEFAULT_MAX_CANVAS_ENTRIES) -> None:
        if type(ttl_seconds) is bool or not isinstance(ttl_seconds, (int, float)) or not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError(f"ttl_seconds must be a finite positive number, got {ttl_seconds!r}")
        if max_entries < 1:
            raise ValueError(f"max_entries must be >= 1, got {max_entries!r}")
        self._ttl = float(ttl_seconds)
        self._max_entries = int(max_entries)
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[str, CanvasRegistration, float, str]] = {}
        self._stats: dict[str, int] = {
            "registered": 0,
            "validated": 0,
            "rejected_unknown": 0,
            "rejected_expired": 0,
            "rejected_owner": 0,
            "rejected_stale_frame": 0,
            "rejected_hwnd": 0,
            "invalidated": 0,
            "expired_pruned": 0,
            "evicted": 0,
        }

    def _prune_locked(self, now: float) -> None:
        expired = [cid for cid, (_o, _r, exp, _fp) in self._entries.items() if now > exp]
        for cid in expired:
            self._entries.pop(cid, None)
        if expired:
            self._stats["expired_pruned"] += len(expired)

    def register(
        self,
        *,
        owner_id: str,
        hwnd: int,
        safe_rect: RectPx,
        zoom_percent: float = 100.0,
        brush_radius_px: int = 3,
        pre_ink_bytes: bytes = b"",
    ) -> CanvasRegistration:
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id must be a non-empty string.")
        if safe_rect.width <= 0 or safe_rect.height <= 0:
            raise ValueError("Canvas safe_rect must have positive width and height.")
        if type(zoom_percent) is bool or not isinstance(zoom_percent, (int, float)) or not math.isfinite(zoom_percent) or zoom_percent <= 0:
            raise ValueError(f"zoom_percent must be a finite positive number, got {zoom_percent!r}")
        if type(brush_radius_px) is bool or not isinstance(brush_radius_px, int) or brush_radius_px < 1:
            raise ValueError(f"brush_radius_px must be an integer >= 1, got {brush_radius_px!r}")

        now = time.monotonic()
        cid = f"canvas_{uuid.uuid4().hex[:10]}"
        fid = f"cframe_{uuid.uuid4().hex[:10]}"
        fp = hashlib.sha256(pre_ink_bytes).hexdigest()[:16] if pre_ink_bytes else "empty"
        reg = CanvasRegistration(
            canvas_id=cid,
            frame_id=fid,
            hwnd=int(hwnd),
            safe_rect=safe_rect,
            zoom_percent=float(zoom_percent),
            brush_radius_px=brush_radius_px,
        )
        with self._lock:
            self._prune_locked(now)
            self._entries[cid] = (owner_id, reg, now + self._ttl, fp)
            self._stats["registered"] += 1
            while len(self._entries) > self._max_entries:
                oldest = next(iter(self._entries))
                if oldest == cid:
                    break
                self._entries.pop(oldest, None)
                self._stats["evicted"] += 1
        return reg

    def resolve_and_validate(
        self,
        *,
        owner_id: str,
        canvas_id: str,
        frame_id: str,
        current_hwnd: int | None = None,
    ) -> CanvasRegistration:
        """Resolve a server-issued canvas registration, rejecting stale/mismatched/foreign IDs."""
        now = time.monotonic()
        with self._lock:
            rec = self._entries.get(canvas_id)
            if rec is None:
                self._stats["rejected_unknown"] += 1
                raise ValueError(f"Unknown or unregistered canvas_id '{canvas_id}'. Register canvas first.")
            rec_owner, reg, expires, _fp = rec
            if now > expires:
                self._entries.pop(canvas_id, None)
                self._stats["rejected_expired"] += 1
                raise ValueError(f"Canvas registration '{canvas_id}' expired; re-observe and re-register.")
            if rec_owner != owner_id:
                self._stats["rejected_owner"] += 1
                raise ValueError("Canvas registration belongs to a different owner.")
            if reg.frame_id != frame_id:
                self._stats["rejected_stale_frame"] += 1
                raise ValueError(f"Stale canvas frame_id '{frame_id}' (expected '{reg.frame_id}').")
            if current_hwnd is not None and reg.hwnd != 0 and current_hwnd != reg.hwnd:
                self._stats["rejected_hwnd"] += 1
                raise ValueError("Canvas window focus changed since registration; refusing to draw.")
            self._stats["validated"] += 1
            return reg

    def invalidate(self, canvas_id: str, *, owner_id: str | None = None) -> bool:
        with self._lock:
            rec = self._entries.get(canvas_id)
            if rec is None:
                return False
            if owner_id is not None and rec[0] != owner_id:
                self._stats["rejected_owner"] += 1
                return False
            self._entries.pop(canvas_id, None)
            self._stats["invalidated"] += 1
            return True

    def forget_owner(self, owner_id: str) -> int:
        with self._lock:
            to_del = [cid for cid, rec in self._entries.items() if rec[0] == owner_id]
            for cid in to_del:
                self._entries.pop(cid, None)
            if to_del:
                self._stats["invalidated"] += len(to_del)
            return len(to_del)

    def debug_snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            return {
                "active_entries": len(self._entries),
                "max_entries": self._max_entries,
                "ttl_seconds": self._ttl,
                "stats": dict(self._stats),
            }

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"[CanvasRegistry] active={snap['active_entries']}/{snap['max_entries']} ttl={snap['ttl_seconds']}s "
            f"reg={s['registered']} ok={s['validated']} "
            f"rej=(unk:{s['rejected_unknown']}, exp:{s['rejected_expired']}, own:{s['rejected_owner']}, "
            f"stale:{s['rejected_stale_frame']}, hwnd:{s['rejected_hwnd']}) evicted={s['evicted']}"
        )
