"""Guest worker monotonic lease watchdog (250 ms renewal, 1.0 s hard fence expiry, Sol Delivery 6)."""

from __future__ import annotations

from collections import deque
import logging
import math
import os
import threading
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)

MIN_LEASE_TTL_S = 0.25
MAX_LEASE_TTL_S = 2.0


def _is_watchdog_debug_enabled() -> bool:
    flag = os.environ.get("PILL_DEBUG_GUEST", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _clamp_ttl(ttl_seconds: float) -> float:
    if type(ttl_seconds) is bool or not isinstance(ttl_seconds, (int, float)) or not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
        raise ValueError(f"ttl_seconds must be a finite positive number, got {ttl_seconds!r}")
    return max(MIN_LEASE_TTL_S, min(MAX_LEASE_TTL_S, float(ttl_seconds)))


class LeaseWatchdog:
    """Enforces a strict monotonic guest lease with condition-variable hard expiry (0% idle CPU)."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 1.0,
        on_expire: Callable[[int], None] | None = None,
        debug_mode: bool | None = None,
        max_debug_events: int = 128,
    ) -> None:
        self._ttl = _clamp_ttl(ttl_seconds)
        self._on_expire = on_expire
        self._debug_mode = _is_watchdog_debug_enabled() if debug_mode is None else bool(debug_mode)
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._generation = 0
        self._max_generation = 0
        self._expires_at = 0.0
        self._active = False
        self._stopping = False
        self._thread: threading.Thread | None = None
        self._started = time.monotonic()
        self._trace: deque[dict[str, Any]] = deque(maxlen=max(16, int(max_debug_events)))
        self._stats: dict[str, int] = {
            "grants": 0,
            "rejected_stale_grants": 0,
            "renewals": 0,
            "rejected_renewals": 0,
            "revocations": 0,
            "expirations": 0,
            "callback_errors": 0,
        }

    def _trace_locked(self, kind: str, **detail: Any) -> None:
        if self._debug_mode:
            self._trace.append(
                {
                    "t_ms": round((time.monotonic() - self._started) * 1000.0, 3),
                    "kind": kind,
                    **({"detail": detail} if detail else {}),
                }
            )
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("lease_watchdog.%s %s", kind, detail or "")

    def grant(self, generation: int, *, ttl_seconds: float | None = None) -> bool:
        """Grant a lease for a strictly newer monotonic generation (rejects downgrades/replays)."""
        if type(generation) is not int or generation <= 0:
            raise ValueError(f"generation must be a positive integer, got {generation!r}")
        ttl = _clamp_ttl(ttl_seconds) if ttl_seconds is not None else self._ttl
        with self._cond:
            if generation <= self._max_generation:
                self._stats["rejected_stale_grants"] += 1
                self._trace_locked("grant_rejected_stale", gen=generation, max_gen=self._max_generation)
                return False
            self._generation = generation
            self._max_generation = generation
            self._expires_at = time.monotonic() + ttl
            self._active = True
            self._stats["grants"] += 1
            self._trace_locked("granted", gen=generation, ttl_ms=round(ttl * 1000.0, 1))
            self._cond.notify_all()
            return True

    def renew(self, generation: int, *, ttl_seconds: float | None = None) -> bool:
        if type(generation) is not int or generation <= 0:
            return False
        ttl = _clamp_ttl(ttl_seconds) if ttl_seconds is not None else self._ttl
        now = time.monotonic()
        with self._cond:
            if not self._active or generation != self._generation or now >= self._expires_at:
                self._stats["rejected_renewals"] += 1
                return False
            self._expires_at = now + ttl
            self._stats["renewals"] += 1
            self._cond.notify_all()
            return True

    def is_valid(self, generation: int) -> bool:
        if type(generation) is not int or generation <= 0:
            return False
        with self._lock:
            return self._active and generation == self._generation and time.monotonic() < self._expires_at

    def revoke(self, generation: int | None = None) -> bool:
        with self._cond:
            if generation is None or generation == self._generation:
                was_active = self._active
                self._active = False
                self._expires_at = 0.0
                if was_active:
                    self._stats["revocations"] += 1
                    self._trace_locked("revoked", gen=self._generation)
                    self._cond.notify_all()
                return was_active
            return False

    def start(self) -> None:
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopping = False
            self._thread = threading.Thread(target=self._loop, name="guest-lease-watchdog", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._cond:
            self._stopping = True
            thread = self._thread
            self._cond.notify_all()
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        with self._cond:
            if self._thread is thread:
                self._thread = None

    def _loop(self) -> None:
        while True:
            expired_gen: int | None = None
            with self._cond:
                while True:
                    if self._stopping:
                        return
                    if not self._active:
                        # Idle: wait indefinitely until grant() or stop() signals (0% idle CPU).
                        self._cond.wait()
                        continue
                    remaining = self._expires_at - time.monotonic()
                    if remaining <= 0:
                        expired_gen = self._generation
                        self._active = False
                        self._expires_at = 0.0
                        self._stats["expirations"] += 1
                        self._trace_locked("expired", gen=expired_gen)
                        break
                    self._cond.wait(timeout=remaining)

            if expired_gen is not None and self._on_expire is not None:
                try:
                    self._on_expire(expired_gen)
                except Exception as exc:
                    logger.exception("lease_watchdog.on_expire failed gen=%d", expired_gen)
                    with self._lock:
                        self._stats["callback_errors"] += 1
                        self._trace_locked("callback_error", gen=expired_gen, error=str(exc))

    def debug_snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            rem_ms = round(max(0.0, (self._expires_at - now) * 1000.0), 2) if self._active else 0.0
            return {
                "debug_mode": self._debug_mode,
                "active": self._active,
                "generation": self._generation,
                "max_generation": self._max_generation,
                "remaining_ms": rem_ms,
                "running": bool(self._thread is not None and self._thread.is_alive()),
                "stats": dict(self._stats),
                "recent_trace": list(self._trace),
            }

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"[LeaseWatchdog] active={snap['active']} gen={snap['generation']}/{snap['max_generation']} "
            f"rem={snap['remaining_ms']}ms running={snap['running']} "
            f"grants={s['grants']} stale_grants={s['rejected_stale_grants']} "
            f"renewals={s['renewals']} revokes={s['revocations']} expired={s['expirations']} cb_err={s['callback_errors']}"
        )
