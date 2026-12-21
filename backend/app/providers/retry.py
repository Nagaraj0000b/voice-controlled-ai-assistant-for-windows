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

import random
import threading
import time
from typing import Callable, TypeVar

from ..outcomes import ProviderDiagnostic, extract_provider_diagnostic

T = TypeVar("T")

MAX_RETRIES = 2
MAX_TOTAL_WAIT_S = 12.0


class ProviderCallFailed(RuntimeError):
    """Raised when a prediction call fails after exhausting allowed retries."""

    def __init__(self, diagnostic: ProviderDiagnostic, attempts: int) -> None:
        super().__init__(diagnostic.safe_message)
        self.diagnostic = diagnostic
        self.attempts = attempts


class QuotaCooldownRegistry:
    """Tracks project/model daily quota cooldown windows so exhausted models aren't hammered."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cooldowns: dict[tuple[str, str], float] = {}

    def open_cooldown(self, project_key: str, model: str, seconds: float = 300.0) -> None:
        with self._lock:
            self._cooldowns[(project_key, model)] = time.monotonic() + max(10.0, seconds)

    def remaining_seconds(self, project_key: str, model: str) -> float:
        with self._lock:
            until = self._cooldowns.get((project_key, model))
            if until is None:
                return 0.0
            rem = until - time.monotonic()
            if rem <= 0:
                self._cooldowns.pop((project_key, model), None)
                return 0.0
            return rem


DEFAULT_COOLDOWNS = QuotaCooldownRegistry()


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
    cooldown_rem = cooldowns.remaining_seconds(project_key, model)
    if cooldown_rem > 0:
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

    while True:
        if cancel_event and cancel_event.is_set():
            raise ProviderCallFailed(
                ProviderDiagnostic(stage=stage, error_code="cancelled", safe_message="Cancelled before prediction."),
                attempts=attempts,
            )

        attempts += 1
        try:
            return fn(), attempts
        except ProviderCallFailed:
            raise
        except Exception as exc:
            if cancel_event and cancel_event.is_set():
                raise ProviderCallFailed(
                    ProviderDiagnostic(stage=stage, error_code="cancelled", safe_message="Cancelled during prediction."),
                    attempts=attempts,
                ) from exc
            diag = extract_provider_diagnostic(exc, stage=stage, extra_secrets=extra_secrets)

            if diag.error_code == "quota_exhausted":
                cooldown_s = (diag.retry_after_ms / 1000.0) if diag.retry_after_ms else 300.0
                cooldowns.open_cooldown(project_key, model, seconds=min(3600.0, cooldown_s))
                raise ProviderCallFailed(diag, attempts=attempts) from exc

            retry_index = attempts - 1
            if not diag.retryable or retry_index >= max(0, max_retries):
                raise ProviderCallFailed(diag, attempts=attempts) from exc

            server_delay = (diag.retry_after_ms / 1000.0) if diag.retry_after_ms else 0.0
            backoff_cap = min(4.0, 0.5 * (2 ** retry_index))
            jittered = jitter_fn(0.0, backoff_cap)
            delay = max(server_delay, jittered)

            remaining_budget = (
                (deadline_monotonic - time.monotonic()) if deadline_monotonic is not None else MAX_TOTAL_WAIT_S
            )
            if total_waited + delay > MAX_TOTAL_WAIT_S or delay >= remaining_budget:
                raise ProviderCallFailed(diag, attempts=attempts) from exc

            if on_retry:
                on_retry(attempts, delay, diag)

            # Interruptible wait slice
            wait_end = time.monotonic() + delay
            while time.monotonic() < wait_end:
                if cancel_event and cancel_event.is_set():
                    raise ProviderCallFailed(
                        ProviderDiagnostic(stage=stage, error_code="cancelled", safe_message="Cancelled during retry wait."),
                        attempts=attempts,
                    ) from exc
                sleep_fn(min(0.05, max(0.0, wait_end - time.monotonic())))
            total_waited += delay
