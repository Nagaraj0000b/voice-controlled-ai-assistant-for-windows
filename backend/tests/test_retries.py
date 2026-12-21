"""Phase 2 retry tests: bounded transient retry, no retry on 400/401/404, and daily quota cooldown."""

from __future__ import annotations

import pytest

from app.providers.retry import ProviderCallFailed, QuotaCooldownRegistry, call_with_bounded_retry


class _HttpErr(RuntimeError):
    def __init__(self, code: int, status: str, message: str, retry_after: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.message = message
        self.response = type("Resp", (), {"status_code": code, "headers": {"retry-after": retry_after} if retry_after else {}})()


def test_retries_transient_503_twice_then_succeeds() -> None:
    calls = {"n": 0}
    sleeps: list[float] = []

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise _HttpErr(503, "UNAVAILABLE", "temporary outage")
        return "ok"

    val, attempts = call_with_bounded_retry(
        flaky,
        cooldowns=QuotaCooldownRegistry(),
        sleep_fn=sleeps.append,
        jitter_fn=lambda _a, _b: 0.01,
    )
    assert val == "ok" and attempts == 3 and calls["n"] == 3


def test_never_retries_400_or_401_or_404() -> None:
    for code, status in ((400, "INVALID_ARGUMENT"), (401, "UNAUTHENTICATED"), (404, "NOT_FOUND")):
        calls = {"n": 0}

        def fail_once():
            calls["n"] += 1
            raise _HttpErr(code, status, f"err {code}")

        with pytest.raises(ProviderCallFailed) as exc_info:
            call_with_bounded_retry(fail_once, cooldowns=QuotaCooldownRegistry(), sleep_fn=lambda _: None)
        assert calls["n"] == 1
        assert exc_info.value.attempts == 1


def test_daily_quota_opens_cooldown_without_retrying() -> None:
    reg = QuotaCooldownRegistry()
    calls = {"n": 0}

    def daily_exhausted():
        calls["n"] += 1
        raise _HttpErr(429, "RESOURCE_EXHAUSTED", "Daily quota limit exceeded per day")

    with pytest.raises(ProviderCallFailed) as e1:
        call_with_bounded_retry(daily_exhausted, project_key="p1", model="gemini-3.5-flash-lite", cooldowns=reg)
    assert calls["n"] == 1 and e1.value.diagnostic.error_code == "quota_exhausted"

    # Immediate second call short-circuits in cooldown (0 HTTP attempts!)
    with pytest.raises(ProviderCallFailed) as e2:
        call_with_bounded_retry(daily_exhausted, project_key="p1", model="gemini-3.5-flash-lite", cooldowns=reg)
    assert calls["n"] == 1 and e2.value.attempts == 0
