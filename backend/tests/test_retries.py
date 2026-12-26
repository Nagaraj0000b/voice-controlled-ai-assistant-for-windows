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


def test_retry_custom_sleep_fn_never_busy_spins_and_survives_on_retry_error() -> None:
    import time
    from app.providers.retry import format_retry_debug_report, get_retry_debug_snapshot, reset_retry_debug_stats

    reset_retry_debug_stats()
    calls = {"n": 0}
    sleeps: list[float] = []

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise _HttpErr(503, "UNAVAILABLE", "overloaded")
        return "recovered"

    def broken_hook(_attempt, _delay, _diag):
        raise RuntimeError("telemetry hook boom")

    t0 = time.perf_counter()
    val, attempts = call_with_bounded_retry(
        flaky,
        cooldowns=QuotaCooldownRegistry(),
        sleep_fn=sleeps.append,
        jitter_fn=lambda _a, _b: 2.0,
        on_retry=broken_hook,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert val == "recovered" and attempts == 3
    # Must invoke custom sleep_fn ONCE per retry without busy-spinning for 4s!
    assert sleeps == [2.0, 2.0]
    assert elapsed_ms < 100.0

    snap = get_retry_debug_snapshot()
    assert snap["stats"]["retries"] == 2
    assert snap["stats"]["succeeded"] == 1
    assert "[Retry]" in format_retry_debug_report()


def test_retry_cancel_event_wakes_immediately_during_backoff() -> None:
    import threading
    import time

    cancel = threading.Event()
    timer = threading.Timer(0.03, cancel.set)
    timer.start()
    t0 = time.perf_counter()
    try:
        with pytest.raises(ProviderCallFailed) as exc_info:
            call_with_bounded_retry(
                lambda: (_ for _ in ()).throw(_HttpErr(429, "RESOURCE_EXHAUSTED", "rate limit", retry_after="3")),
                cooldowns=QuotaCooldownRegistry(),
                cancel_event=cancel,
            )
    finally:
        timer.cancel()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert exc_info.value.diagnostic.error_code == "cancelled"
    assert elapsed_ms < 250.0


def test_quota_cooldown_registry_bounds_and_outcomes_edge_cases() -> None:
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime
    from app.outcomes import extract_provider_diagnostic, scrub_sensitive_text

    reg = QuotaCooldownRegistry(max_entries=2)
    reg.open_cooldown("p1", "m1", seconds=100.0)
    reg.open_cooldown("p2", "m2", seconds=100.0)
    reg.open_cooldown("p3", "m3", seconds=100.0)
    assert reg.remaining_seconds("p1", "m1") == 0.0  # evicted
    assert reg.remaining_seconds("p3", "m3") > 0.0
    assert reg.clear() == 2

    # Retry-After: inf / nan must NOT raise OverflowError; case-insensitive headers work!
    class _WeirdHeadersErr(RuntimeError):
        def __init__(self, code: int, headers: dict) -> None:
            super().__init__("rate limited")
            self.code = code
            self.response = type("R", (), {"status_code": code, "headers": headers})()

    d_inf = extract_provider_diagnostic(_WeirdHeadersErr(429, {"RETRY-AFTER": "inf", "X-Request-Id": "req-upper-1"}))
    assert d_inf.retry_after_ms is None
    assert d_inf.request_id_from_provider == "req-upper-1"

    future_http_date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=12), usegmt=True)
    d_date = extract_provider_diagnostic(_WeirdHeadersErr(429, {"Retry-After": future_http_date}))
    assert d_date.retry_after_ms is not None and 8000 <= d_date.retry_after_ms <= 15000

    # HTTP 408 classified as retryable timeout
    d_408 = extract_provider_diagnostic(_WeirdHeadersErr(408, {}))
    assert d_408.error_code == "timeout" and d_408.retryable is True

    # scrub_sensitive_text max_len guard
    assert scrub_sensitive_text("hello world", max_len=0) == "…"


def test_trace_sink_per_filename_rotation_ring_retention_and_non_json_safety(tmp_path) -> None:
    import json
    from app.trace import RunTrace, _JsonlLogSink

    prod_log = tmp_path / "cu.jsonl"
    prod_log.write_text('{"sentinel":"keep_me"}\n', encoding="utf-8")

    fixture_log = tmp_path / "cu_fixture.jsonl"
    sink = _JsonlLogSink(fixture_log, max_bytes=1024, max_backups=2)
    trace = RunTrace(model="gemini-3.5-flash-lite", mode="native", sink=sink, origin="fixture")

    for i in range(1, 270):
        ev = trace.emit(
            "predict",
            turn=i,
            duration_ms=1.5,
            safe_message=f"step {i}",
            field_path=tmp_path / f"f_{i}",  # non-JSON Path object must serialize safely!
            disallowed_secret="NEVER_WRITE_ME",
        )
        ev["phase"] = "MUTATED_BY_CALLER"

    # Rotation MUST create cu_fixture.jsonl.1 and NEVER clobber sibling cu.jsonl / cu.jsonl.1!
    assert (tmp_path / "cu_fixture.jsonl.1").is_file()
    assert not (tmp_path / "cu.jsonl.1").exists()
    assert json.loads(prod_log.read_text(encoding="utf-8").strip()) == {"sentinel": "keep_me"}

    # Ring retains the LATEST 256 events (14..269) with isolated copies
    evs = trace.events
    assert len(evs) == 256
    assert evs[0]["seq"] == 14 and evs[-1]["seq"] == 269
    assert evs[-1]["phase"] == "predict"

    snap = trace.debug_snapshot()
    assert snap["dropped_disallowed_fields"] == 269
    assert snap["sink"]["stats"]["rotations"] >= 1
    assert "[RunTrace]" in trace.format_debug_report()
