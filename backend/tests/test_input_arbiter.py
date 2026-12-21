"""Tests for v1.0.0 Skydive InputArbiter (human-input priority & double-Esc kill switch)."""

from __future__ import annotations

import threading
import time

from app.input_arbiter import (
    LLKHF_INJECTED,
    LLKHF_LOWER_IL_INJECTED,
    LLMHF_INJECTED,
    LLMHF_LOWER_IL_INJECTED,
    VK_ESCAPE,
    WM_KEYDOWN,
    WM_LBUTTONDOWN,
    WM_MOUSEMOVE,
    InputArbiter,
)


def test_arbiter_ignores_injected_events_and_jitter() -> None:
    preempts: list[str] = []
    arb = InputArbiter(on_preempt=preempts.append, mouse_jitter_px=12, mouse_cooldown_ms=500)
    arb.set_agent_active(True)

    # Synthetic SendInput events MUST be ignored (never self-preempt!)
    assert arb.process_mouse_event(msg=WM_LBUTTONDOWN, x=500, y=500, flags=LLMHF_INJECTED, now_mono=10.0) is None
    assert arb.process_mouse_event(msg=WM_MOUSEMOVE, x=900, y=900, flags=LLMHF_LOWER_IL_INJECTED, now_mono=10.1) is None
    assert arb.process_key_event(msg=WM_KEYDOWN, vk_code=0x41, flags=LLKHF_INJECTED, now_mono=10.2) is None
    assert arb.process_key_event(msg=WM_KEYDOWN, vk_code=VK_ESCAPE, flags=LLKHF_LOWER_IL_INJECTED, now_mono=10.3) is None
    assert arb.is_preempted is False
    assert preempts == []

    # Small mouse jitter (<= 12px) MUST NOT preempt
    assert arb.process_mouse_event(msg=WM_MOUSEMOVE, x=100, y=100, flags=0, now_mono=11.0) is None
    assert arb.process_mouse_event(msg=WM_MOUSEMOVE, x=106, y=104, flags=0, now_mono=11.1) is None
    assert arb.is_preempted is False

    # Deliberate physical mouse move (> 12px) MUST preempt immediately
    ev = arb.process_mouse_event(msg=WM_MOUSEMOVE, x=140, y=100, flags=0, now_mono=11.2)
    assert ev == "preempted:physical_mouse"
    assert preempts == ["physical_mouse"]
    st = arb.get_state(now_mono=11.2)
    assert st.preempted is True
    assert st.requires_explicit_resume is False
    assert st.cooldown_remaining_ms > 0


def test_arbiter_keyboard_preemption_requires_explicit_resume() -> None:
    resumes: list[str] = []
    arb = InputArbiter(on_resume=resumes.append, mouse_cooldown_ms=300)
    arb.set_agent_active(True)

    ev = arb.process_key_event(msg=WM_KEYDOWN, vk_code=0x41, flags=0, now_mono=20.0)  # 'A'
    assert ev == "preempted:physical_keyboard"
    assert arb.get_state(now_mono=25.0).requires_explicit_resume is True
    assert arb.is_preempted is True  # Does NOT auto-resume even after 5s

    # Explicit resume clears preemption immediately
    assert arb.resume("user_clicked_resume") is True
    assert arb.is_preempted is False
    assert resumes == ["user_clicked_resume"]


def test_arbiter_double_esc_and_pill_draft_caveat() -> None:
    kills: list[int] = []
    arb = InputArbiter(on_double_esc=lambda: kills.append(1), double_esc_window_ms=1000)

    # Idle inside Pill text box -> single/double Esc respects draft caveat
    arb.set_agent_active(False)
    arb.set_pill_text_focused(True)
    assert arb.process_key_event(msg=WM_KEYDOWN, vk_code=VK_ESCAPE, flags=0, now_mono=1.0) is None
    assert arb.process_key_event(msg=WM_KEYDOWN, vk_code=VK_ESCAPE, flags=0, now_mono=1.2) is None
    assert kills == []

    # Active agent run -> double Esc within 1000ms ALWAYS fires kill switch
    arb.set_agent_active(True)
    assert arb.process_key_event(msg=WM_KEYDOWN, vk_code=VK_ESCAPE, flags=0, now_mono=5.0) is None
    assert arb.process_key_event(msg=WM_KEYDOWN, vk_code=VK_ESCAPE, flags=0, now_mono=5.45) == "double_esc_stop"
    assert len(kills) == 1

    # Spaced Esc (> 1000ms) does NOT trigger
    assert arb.process_key_event(msg=WM_KEYDOWN, vk_code=VK_ESCAPE, flags=0, now_mono=10.0) is None
    assert arb.process_key_event(msg=WM_KEYDOWN, vk_code=VK_ESCAPE, flags=0, now_mono=11.5) is None
    assert len(kills) == 1


def test_arbiter_wait_if_preempted_unblocks_on_resume_and_cancel() -> None:
    arb = InputArbiter(auto_resume_mouse=False)
    arb.set_agent_active(True)
    arb.process_key_event(msg=WM_KEYDOWN, vk_code=0x42, flags=0)

    t = threading.Timer(0.08, lambda: arb.resume("test"))
    t.start()
    try:
        assert arb.wait_if_preempted(max_wait_s=2.0) == "ready"
    finally:
        t.cancel()

    # Cancel event unblocks immediately
    arb.process_key_event(msg=WM_KEYDOWN, vk_code=0x43, flags=0)
    cancel = threading.Event()
    t2 = threading.Timer(0.05, cancel.set)
    t2.start()
    try:
        assert arb.wait_if_preempted(cancel_event=cancel, max_wait_s=2.0) == "cancelled"
    finally:
        t2.cancel()
        time.sleep(0.01)
