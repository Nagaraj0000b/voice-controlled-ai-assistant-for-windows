"""Unit tests for InputGuard generation fence, UTF-16 chunking, owned-stack bounds, and telemetry."""

from __future__ import annotations

import pytest

from app.input_guard import InputFenceRevokedError, InputGuard, split_utf16_safe_chunks


def test_split_utf16_safe_chunks_preserves_surrogates_and_handles_small_bounds() -> None:
    assert split_utf16_safe_chunks("") == []

    # Emoji (2 UTF-16 code units each) mixed with ASCII must never split mid-surrogate
    text = "A🚀B🌍C✨D" * 15
    for limit in (1, 2, 3, 7, 12, 64):
        chunks = split_utf16_safe_chunks(text, max_chars=limit)
        assert "".join(chunks) == text
        eff_limit = max(2, limit)
        assert all(len(c.encode("utf-16-le")) // 2 <= eff_limit for c in chunks)


def test_input_guard_generation_fencing_owned_stack_and_emergency_latch() -> None:
    guard = InputGuard()
    g1 = guard.acquire_generation()
    assert g1 == 1
    guard.assert_valid(g1)

    guard.record_owned_down("key", 0x11)  # ctrl
    guard.record_owned_down("mouse", "left")
    assert guard.get_held_modifiers() == ["key:ctrl", "mouse:left"]
    guard.record_owned_up("mouse", "left")
    assert guard.get_held_modifiers() == ["key:ctrl"]

    # Stale revoke does not touch active generation
    g2 = guard.acquire_generation()
    stale = guard.revoke(emergency=False, expected_gen=g1)
    assert stale["revoked"] is False and stale["stale_generation"] is True
    guard.assert_valid(g2)

    # Matching revoke bumps generation and clears owned stack
    ok_rev = guard.revoke(emergency=False, expected_gen=g2)
    assert ok_rev["revoked"] is True and ok_rev["generation"] == g2 + 1
    assert guard.get_held_modifiers() == []
    with pytest.raises(InputFenceRevokedError):
        guard.assert_valid(g2)

    # Emergency stop latches until explicit rearm
    es = guard.revoke(emergency=True)
    assert es["emergency"] is True and guard.is_emergency_stopped is True
    with pytest.raises(InputFenceRevokedError):
        guard.acquire_generation()

    guard.rearm()
    assert guard.is_emergency_stopped is False
    g3 = guard.acquire_generation()
    guard.assert_valid(g3)

    snap = guard.debug_snapshot()
    assert snap["stats"]["generations_acquired"] == 3
    assert snap["stats"]["stale_revocations"] == 1
    assert snap["stats"]["emergency_stops"] == 1
    assert snap["stats"]["rearms"] == 1
    assert "[InputGuard]" in guard.format_debug_report()


def test_input_guard_owned_stack_bounded_against_unbalanced_downs() -> None:
    guard = InputGuard()
    for i in range(100):
        guard.record_owned_down("key", 0x41 + (i % 26))
    assert guard.debug_snapshot()["owned_count"] == 64
