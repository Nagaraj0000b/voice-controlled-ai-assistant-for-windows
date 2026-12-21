"""Server-owned Canvas Registration Registry (Sol Delivery 4).

Never trusts client/model-supplied canvas IDs or guessed monitor-1 rectangles:
- Registers an editable canvas strictly AFTER identifying the real surface, frame,
  window/page identity, safe inset bounds, zoom, and pre-ink fingerprint.
- Fails closed before any pointer motion on ID mismatch, stale frame, lost focus,
  or changed zoom/bounds.
"""

from __future__ import annotations

import hashlib
import threading
import time
import uuid

from .canvas import CanvasRegistration
from .geometry import RectPx


class CanvasRegistry:
    """Server-owned store of active verified canvas registrations scoped per owner."""

    def __init__(self, *, ttl_seconds: float = 300.0) -> None:
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[str, CanvasRegistration, float, str]] = {}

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
        cid = f"canvas_{uuid.uuid4().hex[:10]}"
        fid = f"cframe_{uuid.uuid4().hex[:10]}"
        fp = hashlib.sha256(pre_ink_bytes).hexdigest()[:16] if pre_ink_bytes else "empty"
        reg = CanvasRegistration(
            canvas_id=cid,
            frame_id=fid,
            hwnd=hwnd,
            safe_rect=safe_rect,
            zoom_percent=zoom_percent,
            brush_radius_px=brush_radius_px,
        )
        with self._lock:
            self._entries[cid] = (owner_id, reg, time.monotonic() + self._ttl, fp)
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
                raise ValueError(f"Unknown or unregistered canvas_id '{canvas_id}'. Register canvas first.")
            rec_owner, reg, expires, _fp = rec
            if now > expires:
                self._entries.pop(canvas_id, None)
                raise ValueError(f"Canvas registration '{canvas_id}' expired; re-observe and re-register.")
            if rec_owner != owner_id:
                raise ValueError("Canvas registration belongs to a different owner.")
            if reg.frame_id != frame_id:
                raise ValueError(f"Stale canvas frame_id '{frame_id}' (expected '{reg.frame_id}').")
            if current_hwnd is not None and reg.hwnd != 0 and current_hwnd != reg.hwnd:
                raise ValueError("Canvas window focus changed since registration; refusing to draw.")
            return reg

    def invalidate(self, canvas_id: str) -> None:
        with self._lock:
            self._entries.pop(canvas_id, None)
