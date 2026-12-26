"""Tests for v1.0.0 Skydive InputArbiter (human-input priority & double-Esc kill switch)."""

from __future__ import annotations

import threading
import time

from app.input_arbiter import (
    ALTGR_SYNTH_LCTRL_SCANCODE,
    LLKHF_INJECTED,
    LLKHF_LOWER_IL_INJECTED,
    LLMHF_INJECTED,
    LLMHF_LOWER_IL_INJECTED,
    VK_ESCAPE,
    VK_LCONTROL,
    VK_OEM_COMMA,
    VK_OEM_PERIOD,
    VK_RMENU,
    WM_KEYDOWN,
    WM_KEYUP,
    WM_LBUTTONDOWN,
    WM_MOUSEMOVE,
    WM_SYSKEYDOWN,
    WM_SYSKEYUP,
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


def test_right_alt_comma_ptt_hold_release_and_suppression() -> None:
    events: list[str] = []
    arb = InputArbiter(on_shortcut=events.append)
    arb.set_agent_active(True)

    # Synthetic AltGr LCtrl prefix must not trigger preemption
    assert arb.evaluate_key_event(
        msg=WM_KEYDOWN, vk_code=VK_LCONTROL, flags=0, scan_code=ALTGR_SYNTH_LCTRL_SCANCODE
    ) == (None, False)
    assert arb.is_preempted is False

    # Right Alt down should not preempt Computer Use
    assert arb.evaluate_key_event(msg=WM_SYSKEYDOWN, vk_code=VK_RMENU, flags=0) == (None, False)
    assert arb.is_preempted is False

    # Holding Right Alt + , fires ptt_down ONCE and swallows , (including auto-repeat)
    assert arb.evaluate_key_event(msg=WM_SYSKEYDOWN, vk_code=VK_OEM_COMMA, flags=0) == ("ptt_down", True)
    assert arb.evaluate_key_event(msg=WM_SYSKEYDOWN, vk_code=VK_OEM_COMMA, flags=0) == (None, True)
    assert arb.is_preempted is False

    # Releasing , fires ptt_up and swallows the matching key-up
    assert arb.evaluate_key_event(msg=WM_SYSKEYUP, vk_code=VK_OEM_COMMA, flags=0) == ("ptt_up", True)
    assert arb.evaluate_key_event(msg=WM_KEYUP, vk_code=VK_RMENU, flags=0) == (None, False)
    assert events == ["ptt_down", "ptt_up"]


def test_right_alt_released_before_comma_still_releases_ptt() -> None:
    events: list[str] = []
    arb = InputArbiter(on_shortcut=events.append)

    assert arb.evaluate_key_event(msg=WM_SYSKEYDOWN, vk_code=VK_RMENU, flags=0) == (None, False)
    assert arb.evaluate_key_event(msg=WM_SYSKEYDOWN, vk_code=VK_OEM_COMMA, flags=0) == ("ptt_down", True)

    # Releasing Right Alt first MUST immediately release PTT
    assert arb.evaluate_key_event(msg=WM_KEYUP, vk_code=VK_RMENU, flags=0) == ("ptt_up", False)
    # Dangling comma key-up is still swallowed cleanly with no duplicate ptt_up
    assert arb.evaluate_key_event(msg=WM_KEYUP, vk_code=VK_OEM_COMMA, flags=0) == (None, True)
    assert events == ["ptt_down", "ptt_up"]


def test_right_alt_period_toggles_session_without_preempt() -> None:
    events: list[str] = []
    arb = InputArbiter(on_shortcut=events.append)
    arb.set_agent_active(True)

    assert arb.evaluate_key_event(msg=WM_SYSKEYDOWN, vk_code=VK_RMENU, flags=0) == (None, False)
    assert arb.evaluate_key_event(msg=WM_SYSKEYDOWN, vk_code=VK_OEM_PERIOD, flags=0) == ("toggle_session", True)
    assert arb.evaluate_key_event(msg=WM_SYSKEYDOWN, vk_code=VK_OEM_PERIOD, flags=0) == (None, True)
    assert arb.evaluate_key_event(msg=WM_SYSKEYUP, vk_code=VK_OEM_PERIOD, flags=0) == (None, True)
    assert arb.evaluate_key_event(msg=WM_KEYUP, vk_code=VK_RMENU, flags=0) == (None, False)
    assert arb.is_preempted is False
    assert events == ["toggle_session"]


def test_left_alt_and_injected_chords_do_not_trigger_shortcuts() -> None:
    events: list[str] = []
    arb = InputArbiter(on_shortcut=events.append)

    # Without VK_RMENU, comma/period pass through normally
    assert arb.evaluate_key_event(msg=WM_SYSKEYDOWN, vk_code=0xA4, flags=0) == (None, False)  # VK_LMENU
    assert arb.evaluate_key_event(msg=WM_SYSKEYDOWN, vk_code=VK_OEM_COMMA, flags=0) == (None, False)
    assert arb.evaluate_key_event(msg=WM_SYSKEYDOWN, vk_code=VK_OEM_PERIOD, flags=0) == (None, False)

    # Injected Right Alt + , must be ignored
    assert arb.evaluate_key_event(msg=WM_SYSKEYDOWN, vk_code=VK_RMENU, flags=LLKHF_INJECTED) == (None, False)
    assert arb.evaluate_key_event(msg=WM_SYSKEYDOWN, vk_code=VK_OEM_COMMA, flags=LLKHF_INJECTED) == (None, False)
    assert events == []


def test_release_ptt_if_held_safety_helper() -> None:
    events: list[str] = []
    arb = InputArbiter(on_shortcut=events.append)

    assert arb.release_ptt_if_held() is False
    arb.evaluate_key_event(msg=WM_SYSKEYDOWN, vk_code=VK_RMENU, flags=0)
    arb.evaluate_key_event(msg=WM_SYSKEYDOWN, vk_code=VK_OEM_COMMA, flags=0)
    assert arb.release_ptt_if_held() is True
    assert arb.release_ptt_if_held() is False
    assert events == ["ptt_down", "ptt_up"]


def test_get_state_and_wait_if_preempted_auto_resume_at_exact_mouse_cooldown() -> None:
    resumes: list[str] = []
    arb = InputArbiter(on_resume=resumes.append, mouse_cooldown_ms=300, auto_resume_mouse=True, debug_mode=True)
    arb.set_agent_active(True)

    # Trigger physical click preemption
    now = time.monotonic()
    assert arb.process_mouse_event(msg=WM_LBUTTONDOWN, x=100, y=100, flags=0, now_mono=now) == "preempted:physical_mouse"
    # Before cooldown expires, get_state reports preempted=True with positive remaining ms
    st_mid = arb.get_state(now_mono=now + 0.1)
    assert st_mid.preempted is True and st_mid.cooldown_remaining_ms > 0
    # After cooldown expires, get_state truthfully reports preempted=False (consistent with is_preempted!)
    st_after = arb.get_state(now_mono=now + 0.35)
    assert st_after.preempted is False and st_after.trigger is None and st_after.cooldown_remaining_ms == 0

    # wait_if_preempted without external cancel_event waits precisely for cooldown and auto-resumes
    t0 = time.perf_counter()
    assert arb.wait_if_preempted(cancel_event=None, max_wait_s=1.0) == "ready"
    waited_ms = (time.perf_counter() - t0) * 1000.0
    assert 250.0 <= waited_ms < 500.0
    assert resumes == ["physical_input_idle"]


def test_independent_mode_suppresses_callbacks_and_callback_exceptions_are_tracked() -> None:
    def _boom(*_args) -> None:
        raise RuntimeError("callback failure")

    # Independent mode suppresses on_preempt callback while still tracking preemption state
    arb = InputArbiter(on_preempt=_boom, debug_mode=True)
    arb.set_agent_active(True)
    arb.set_independent_mode(True)
    assert arb.process_mouse_event(msg=WM_LBUTTONDOWN, x=50, y=50, flags=0) == "preempted:physical_mouse"
    assert arb.debug_snapshot()["stats"]["callback_errors"] == 0

    # Non-independent mode invokes callback; exception is isolated and counted without crashing hook
    arb.set_independent_mode(False)
    assert arb.process_key_event(msg=WM_KEYDOWN, vk_code=0x41, flags=0) == "preempted:physical_keyboard"
    snap = arb.debug_snapshot()
    assert snap["stats"]["callback_errors"] == 1
    assert snap["stats"]["preemptions_mouse"] == 1
    assert snap["stats"]["preemptions_keyboard"] == 1
    assert "[InputArbiter]" in arb.format_debug_report()
    # Privacy invariant: raw VK code 0x41 (65 / 'A') is NOT stored in recent_trace details
    assert all("65" not in str(ev.get("detail", {})) and "vk" not in str(ev.get("detail", {})).lower() for ev in snap["recent_trace"])


def test_arbiter_multithreaded_mouse_and_mode_switching_stress() -> None:
    arb = InputArbiter(mouse_jitter_px=10, mouse_cooldown_ms=300, debug_mode=True)
    arb.set_agent_active(True)
    errors: list[Exception] = []

    def _mouse_flood() -> None:
        try:
            for i in range(400):
                arb.process_mouse_event(msg=WM_MOUSEMOVE, x=i * 3, y=i * 2, flags=0)
        except Exception as exc:
            errors.append(exc)

    def _mode_toggler() -> None:
        try:
            for i in range(200):
                arb.set_independent_mode(bool(i & 1))
                arb.get_state()
                if i % 25 == 0:
                    arb.resume("stress")
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_mouse_flood, daemon=True)
    t2 = threading.Thread(target=_mode_toggler, daemon=True)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert errors == []
    assert arb.debug_snapshot()["stats"]["mouse_events"] == 400
