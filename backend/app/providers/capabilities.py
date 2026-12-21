"""Capability cache keyed by exact route tuple with 24h TTL (Phase 2C)."""

from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Literal

CapabilityState = Literal["supported", "unavailable", "unknown"]
TTL_SECONDS = 24 * 3600.0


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
    """In-memory 24h TTL capability cache distinguishing supported, unavailable, and unknown."""

    def __init__(self, ttl_seconds: float = TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._entries: dict[CapabilityKey, _Entry] = {}

    def get(self, key: CapabilityKey) -> tuple[CapabilityState, str]:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return "unknown", ""
            if time.monotonic() > entry.expires_monotonic:
                self._entries.pop(key, None)
                return "unknown", ""
            return entry.state, entry.reason

    def set(self, key: CapabilityKey, state: CapabilityState, reason: str = "") -> None:
        with self._lock:
            self._entries[key] = _Entry(
                state=state,
                reason=reason,
                expires_monotonic=time.monotonic() + self._ttl,
            )

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


DEFAULT_CAPABILITY_CACHE = CapabilityCache()
