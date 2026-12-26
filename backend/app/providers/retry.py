"""Single retry owner with bounded exponential backoff, Retry-After, and daily cooldown (Phase 2C).

Rules:
- SDK internal retries are forced to `attempts=1` so this module is the ONLY retry owner.
- Retries ONLY confirmed transient errors (`rate_limited`, `provider_5xx`, `timeout`,
  `connection_error`) on immutable prediction inputs.
- At most 2 retries within 12 s total additional wait and within remaining run deadline.
- Daily quota exhaustion (`quota_exhausted`) opens a project/model cooldown without retrying.
- Schema (400/422), auth (401/403), model unavailable (404), and policy faults NEVER retry.
"""

from __future__ import annotations

from collections import deque
import logging
import math
import os
import random
import threading
import time
from typing import Any, Callable, TypeVar

from ..outcomes import ProviderDiagnostic, extract_provider_diagnostic

logger = logging.getLogger(__name__)

T = TypeVar("T")

MAX_RETRIES = 2
MAX_TOTAL_WAIT_S = 12.0
DEFAULT_MAX_COOLDOWNS = 256


def _is_retry_debug_enabled() -> bool:
    flag = os.environ.get("PILL_DEBUG_RETRY", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


class ProviderCallFailed(RuntimeError):
    """Raised when a prediction call fails after exhausting allowed retries."""

    def __init__(self, diagnostic: ProviderDiagnostic, attempts: int) -> None:
        super().__init__(diagnostic.safe_message)
        self.diagnostic = diagnostic
        self.attempts = attempts


class QuotaCooldownRegistry:
    """Thread-safe bounded registry of project/model daily quota cooldown windows."""

    def __init__(self, *, max_entries: int = DEFAULT_MAX_COOLDOWNS) -> None:
        if max_entries < 1:
            raise ValueError(f"max_entries must be >= 1, got {max_entries!r}")
        self._max_entries = int(max_entries)
        self._lock = threading.Lock()
        self._cooldowns: dict[tuple[str, str], float] = {}
        self._stats: dict[str, int] = {"opened": 0, "short_circuits": 0, "expired_pruned": 0, "evicted": 0}

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, until in self._cooldowns.items() if until <= now]
        for k in expired:
            self._cooldowns.pop(k, None)
        if expired:
            self._stats["expired_pruned"] += len(expired)

    def open_cooldown(self, project_key: str, model: str, seconds: float = 300.0) -> None:
        sec = float(seconds) if isinstance(seconds, (int, float)) and math.isfinite(seconds) else 300.0
        clamped = max(10.0, min(3600.0, sec))
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            self._cooldowns[(project_key, model)] = now + clamped
            self._stats["opened"] += 1
            while len(self._cooldowns) > self._max_entries:
                oldest = next(iter(self._cooldowns))
                if oldest == (project_key, model):
                    break
                self._cooldowns.pop(oldest, None)
                self._stats["evicted"] += 1
        logger.warning("retry.cooldown_opened project=%s model=%s seconds=%.1f", project_key, model, clamped)

    def remaining_seconds(self, project_key: str, model: str) -> float:
        now = time.monotonic()
        with self._lock:
            until = self._cooldowns.get((project_key, model))
            if until is None:
                return 0.0
            rem = until - now
            if rem <= 0.0:
                self._cooldowns.pop((project_key, model), None)
                self._stats["expired_pruned"] += 1
                return 0.0
            self._stats["short_circuits"] += 1
            return rem

    def clear(self) -> int:
        with self._lock:
            n = len(self._cooldowns)
            self._cooldowns.clear()
            return n

    def debug_snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            return {
                "active_cooldowns": [
                    {"project": k[0], "model": k[1], "remaining_s": round(max(0.0, until - now), 2)}
                    for k, until in self._cooldowns.items()
                ],
                "stats": dict(self._stats),
            }


class _RetryTelemetry:
    def __init__(self, maxlen: int = 128) -> None:
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._events: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._stats: dict[str, int | float] = {
            "calls": 0,
            "succeeded": 0,
            "retries": 0,
            "cooldown_short_circuits": 0,
            "cancelled": 0,
            "failed": 0,
            "total_retry_wait_ms": 0.0,
        }

    def inc(self, key: str, delta: int | float = 1) -> None:
        with self._lock:
            self._stats[key] = self._stats[key] + delta

    def trace(self, kind: str, **detail: Any) -> None:
        if _is_retry_debug_enabled():
            with self._lock:
                self._events.append(
                    {
                        "t_ms": round((time.monotonic() - self._started) * 1000.0, 3),
                        "kind": kind,
                        **({"detail": detail} if detail else {}),
                    }
                )
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("retry.%s %s", kind, detail or "")

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "debug_mode": _is_retry_debug_enabled(),
                "stats": {k: (round(v, 3) if isinstance(v, float) else v) for k, v in self._stats.items()},
                "recent_events": list(self._events),
            }

    def reset(self) -> None:
        with self._lock:
            self._started = time.monotonic()
            self._events.clear()
            for k, v in self._stats.items():
                self._stats[k] = 0.0 if isinstance(v, float) else 0


DEFAULT_COOLDOWNS = QuotaCooldownRegistry()
_RETRY_TELEMETRY = _RetryTelemetry()


def get_retry_debug_snapshot() -> dict[str, Any]:
    """Return thread-safe retry & cooldown telemetry for testing and diagnostics."""
    snap = _RETRY_TELEMETRY.snapshot()
    snap["cooldowns"] = DEFAULT_COOLDOWNS.debug_snapshot()
    return snap


def reset_retry_debug_stats() -> None:
    """Reset in-memory retry counters and trace ring (for isolated tests)."""
    _RETRY_TELEMETRY.reset()


def format_retry_debug_report() -> str:
    snap = _RETRY_TELEMETRY.snapshot()
    s = snap["stats"]
    return (
        f"[Retry] calls={s['calls']} ok={s['succeeded']} retries={s['retries']} "
        f"failed={s['failed']} cancelled={s['cancelled']} cooldown_skip={s['cooldown_short_circuits']} "
        f"wait_ms={s['total_retry_wait_ms']}"
    )


def _interruptible_delay(
    delay: float,
    *,
    cancel_event: threading.Event | None,
    sleep_fn: Callable[[float], None],
) -> bool:
    """Wait `delay` seconds cleanly; returns False if cancelled, True if wait completed.

    Uses `cancel_event.wait(timeout=delay)` when the default `time.sleep` is active
    (zero polling, instant wakeup on cancel), and invokes injected custom `sleep_fn`
    once without busy-spinning.
    """
    if delay <= 0.0:
        return not (cancel_event is not None and cancel_event.is_set())
    if cancel_event is not None and cancel_event.is_set():
        return False
    if sleep_fn is time.sleep:
        if cancel_event is not None:
            return not cancel_event.wait(timeout=delay)
        time.sleep(delay)
        return True
    sleep_fn(delay)
    return not (cancel_event is not None and cancel_event.is_set())


def call_with_bounded_retry(
    fn: Callable[[], T],
    *,
    stage: str = "predict",
    deadline_monotonic: float | None = None,
    cancel_event: threading.Event | None = None,
    extra_secrets: tuple[str, ...] = (),
    project_key: str = "default",
    model: str = "",
    cooldowns: QuotaCooldownRegistry = DEFAULT_COOLDOWNS,
    sleep_fn: Callable[[float], None] = time.sleep,
    jitter_fn: Callable[[float, float], float] = random.uniform,
    on_retry: Callable[[int, float, ProviderDiagnostic], None] | None = None,
    max_retries: int = MAX_RETRIES,
) -> tuple[T, int]:
    """Execute `fn` with bounded transient retries. Returns `(result, attempts_used)`."""
    _RETRY_TELEMETRY.inc("calls")
    cooldown_rem = cooldowns.remaining_seconds(project_key, model)
    if cooldown_rem > 0:
        _RETRY_TELEMETRY.inc("cooldown_short_circuits")
        _RETRY_TELEMETRY.trace("cooldown_skip", stage=stage, model=model, rem_s=round(cooldown_rem, 1))
        diag = ProviderDiagnostic(
            stage=stage,
            error_code="quota_exhausted",
            safe_message=f"Model '{model}' is in quota cooldown for ~{int(cooldown_rem)}s.",
            http_status=429,
            provider_status="RESOURCE_EXHAUSTED",
            retry_after_ms=int(cooldown_rem * 1000),
            retryable=False,
        )
        raise ProviderCallFailed(diag, attempts=0)

    total_waited = 0.0
    attempts = 0
    retry_limit = max(0, int(max_retries))

    while True:
        if cancel_event and cancel_event.is_set():
            _RETRY_TELEMETRY.inc("cancelled")
            raise ProviderCallFailed(
                ProviderDiagnostic(stage=stage, error_code="cancelled", safe_message="Cancelled before prediction."),
                attempts=attempts,
            )

        attempts += 1
        try:
            result = fn()
            _RETRY_TELEMETRY.inc("succeeded")
            return result, attempts
        except ProviderCallFailed:
            raise
        except Exception as exc:
            if cancel_event and cancel_event.is_set():
                _RETRY_TELEMETRY.inc("cancelled")
                raise ProviderCallFailed(
                    ProviderDiagnostic(stage=stage, error_code="cancelled", safe_message="Cancelled during prediction."),
                    attempts=attempts,
                ) from exc
            diag = extract_provider_diagnostic(exc, stage=stage, extra_secrets=extra_secrets)

            if diag.error_code == "quota_exhausted":
                cooldown_s = (diag.retry_after_ms / 1000.0) if diag.retry_after_ms else 300.0
                cooldowns.open_cooldown(project_key, model, seconds=min(3600.0, cooldown_s))
                _RETRY_TELEMETRY.inc("failed")
                raise ProviderCallFailed(diag, attempts=attempts) from exc

            retry_index = attempts - 1
            if not diag.retryable or retry_index >= retry_limit:
                _RETRY_TELEMETRY.inc("failed")
                _RETRY_TELEMETRY.trace("exhausted", stage=stage, code=diag.error_code, attempts=attempts)
                raise ProviderCallFailed(diag, attempts=attempts) from exc

            server_delay = (diag.retry_after_ms / 1000.0) if diag.retry_after_ms else 0.0
            backoff_cap = min(4.0, 0.5 * (2 ** retry_index))
            raw_jitter = jitter_fn(0.0, backoff_cap)
            jittered = max(0.0, float(raw_jitter)) if isinstance(raw_jitter, (int, float)) and math.isfinite(raw_jitter) else 0.0
            delay = max(server_delay, jittered)

            remaining_budget = (
                (deadline_monotonic - time.monotonic()) if deadline_monotonic is not None else MAX_TOTAL_WAIT_S
            )
            if total_waited + delay > MAX_TOTAL_WAIT_S or delay >= remaining_budget:
                _RETRY_TELEMETRY.inc("failed")
                _RETRY_TELEMETRY.trace("budget_exceeded", stage=stage, code=diag.error_code, delay=round(delay, 3))
                raise ProviderCallFailed(diag, attempts=attempts) from exc

            _RETRY_TELEMETRY.inc("retries")
            _RETRY_TELEMETRY.inc("total_retry_wait_ms", delay * 1000.0)
            _RETRY_TELEMETRY.trace("retrying", stage=stage, attempt=attempts, delay_ms=round(delay * 1000.0, 1), code=diag.error_code)

            if on_retry is not None:
                try:
                    on_retry(attempts, delay, diag)
                except Exception:
                    logger.exception("retry.on_retry callback raised attempt=%d", attempts)

            if not _interruptible_delay(delay, cancel_event=cancel_event, sleep_fn=sleep_fn):
                _RETRY_TELEMETRY.inc("cancelled")
                raise ProviderCallFailed(
                    ProviderDiagnostic(stage=stage, error_code="cancelled", safe_message="Cancelled during retry wait."),
                    attempts=attempts,
                ) from exc
            total_waited += delay
