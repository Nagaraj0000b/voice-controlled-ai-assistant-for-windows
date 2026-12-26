"""Capability cache keyed by exact route tuple with 24h TTL (Phase 2C)."""

from __future__ import annotations

from dataclasses import dataclass
import math
import threading
import time
from typing import Any, Callable, Literal

CapabilityState = Literal["supported", "unavailable", "unknown"]
TTL_SECONDS = 24 * 3600.0
DEFAULT_MAX_ENTRIES = 512


@dataclass(frozen=True)
class CapabilityKey:
    project_alias: str
    endpoint: str
    api_version: str
    sdk: str
    model: str
    environment: str
    image_layout: str
    injection_detection: bool
    custom_tool_mix: bool
    thinking_level: str


@dataclass
class _Entry:
    state: CapabilityState
    reason: str
    expires_monotonic: float


class CapabilityCache:
    """Bounded in-memory TTL capability cache distinguishing supported, unavailable, and unknown."""

    def __init__(
        self,
        ttl_seconds: float = TTL_SECONDS,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        ttl = float(ttl_seconds)
        if not math.isfinite(ttl) or ttl <= 0.0:
            raise ValueError(f"ttl_seconds must be a positive finite number, got {ttl_seconds!r}")
        self._ttl = ttl
        self._max_entries = max(1, int(max_entries))
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[CapabilityKey, _Entry] = {}
        self._hits = 0
        self._misses = 0
        self._sets = 0
        self._expired_evictions = 0
        self._capacity_evictions = 0

    def _prune_expired_locked(self, now: float) -> int:
        expired_keys = [k for k, v in self._entries.items() if now > v.expires_monotonic]
        for k in expired_keys:
            del self._entries[k]
        if expired_keys:
            self._expired_evictions += len(expired_keys)
        return len(expired_keys)

    def get(self, key: CapabilityKey) -> tuple[CapabilityState, str]:
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return "unknown", ""
            if now > entry.expires_monotonic:
                self._entries.pop(key, None)
                self._expired_evictions += 1
                self._misses += 1
                return "unknown", ""
            self._hits += 1
            return entry.state, entry.reason

    def set(
        self,
        key: CapabilityKey,
        state: CapabilityState,
        reason: str = "",
        *,
        ttl_seconds: float | None = None,
    ) -> None:
        if state == "unknown":
            self.invalidate(key)
            return
        if state not in ("supported", "unavailable"):
            raise ValueError(f"Unsupported capability state: {state!r}")

        ttl = self._ttl if ttl_seconds is None else float(ttl_seconds)
        if not math.isfinite(ttl) or ttl <= 0.0:
            raise ValueError(f"ttl_seconds must be a positive finite number, got {ttl_seconds!r}")

        now = self._clock()
        with self._lock:
            self._entries[key] = _Entry(
                state=state,
                reason=str(reason or "")[:240],
                expires_monotonic=now + ttl,
            )
            self._sets += 1
            if len(self._entries) > self._max_entries:
                self._prune_expired_locked(now)
            while len(self._entries) > self._max_entries:
                # Evict the soonest-expiring entry (never the key just inserted if >1 cap)
                victim = min(
                    (k for k in self._entries if k != key),
                    key=lambda k: self._entries[k].expires_monotonic,
                    default=key,
                )
                del self._entries[victim]
                self._capacity_evictions += 1

    def invalidate(self, key: CapabilityKey) -> bool:
        with self._lock:
            return self._entries.pop(key, None) is not None

    def prune_expired(self) -> int:
        now = self._clock()
        with self._lock:
            return self._prune_expired_locked(now)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def debug_snapshot(self) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            supported = 0
            unavailable = 0
            expired = 0
            for entry in self._entries.values():
                if now > entry.expires_monotonic:
                    expired += 1
                elif entry.state == "supported":
                    supported += 1
                elif entry.state == "unavailable":
                    unavailable += 1
            return {
                "size": len(self._entries),
                "max_entries": self._max_entries,
                "ttl_seconds": self._ttl,
                "active_supported": supported,
                "active_unavailable": unavailable,
                "pending_expired": expired,
                "hits": self._hits,
                "misses": self._misses,
                "sets": self._sets,
                "expired_evictions": self._expired_evictions,
                "capacity_evictions": self._capacity_evictions,
            }

    def format_debug_report(self) -> str:
        s = self.debug_snapshot()
        return (
            f"CapabilityCache size={s['size']}/{s['max_entries']} "
            f"supported={s['active_supported']} unavailable={s['active_unavailable']} "
            f"hits={s['hits']} misses={s['misses']} evictions={s['expired_evictions'] + s['capacity_evictions']}"
        )


DEFAULT_CAPABILITY_CACHE = CapabilityCache()
