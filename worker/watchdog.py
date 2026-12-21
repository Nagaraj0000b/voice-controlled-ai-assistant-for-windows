"""Guest worker monotonic lease watchdog (250 ms renewal, 1.0 s hard fence expiry, Sol Delivery 6)."""

from __future__ import annotations

import threading
import time
from typing import Callable


class LeaseWatchdog:
    """Enforces a strict local-monotonic guest lease with 1.0 s hard expiry on lost contact."""

    def __init__(self, *, ttl_seconds: float = 1.0, on_expire: Callable[[int], None] | None = None) -> None:
        self._ttl = max(0.25, min(2.0, ttl_seconds))
        self._on_expire = on_expire
        self._lock = threading.Lock()
        self._generation = 0
        self._expires_at = 0.0
        self._active = False
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None

    def grant(self, generation: int, *, ttl_seconds: float | None = None) -> None:
        ttl = max(0.25, min(2.0, ttl_seconds if ttl_seconds is not None else self._ttl))
        with self._lock:
            self._generation = generation
            self._expires_at = time.monotonic() + ttl
            self._active = True

    def renew(self, generation: int, *, ttl_seconds: float | None = None) -> bool:
        ttl = max(0.25, min(2.0, ttl_seconds if ttl_seconds is not None else self._ttl))
        with self._lock:
            if not self._active or generation != self._generation:
                return False
            self._expires_at = time.monotonic() + ttl
            return True

    def is_valid(self, generation: int) -> bool:
        with self._lock:
            return self._active and generation == self._generation and time.monotonic() < self._expires_at

    def revoke(self, generation: int | None = None) -> None:
        with self._lock:
            if generation is None or generation == self._generation:
                self._active = False
                self._expires_at = 0.0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._loop, name="guest-lease-watchdog", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.5)

    def _loop(self) -> None:
        while not self._stop_ev.wait(timeout=0.05):
            expired_gen: int | None = None
            with self._lock:
                if self._active and time.monotonic() >= self._expires_at:
                    expired_gen = self._generation
                    self._active = False
                    self._expires_at = 0.0
            if expired_gen is not None and self._on_expire is not None:
                try:
                    self._on_expire(expired_gen)
                except Exception:
                    pass
