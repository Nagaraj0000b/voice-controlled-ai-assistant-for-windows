"""Unit tests for hardened privacy_shield.py URL smuggling, epoch isolation, and telemetry (v1.17.19)."""

from __future__ import annotations

from app.privacy_shield import PrivacyShield, PrivacyShieldConfig
from app.schemas import MonitorInfo


def _mon() -> MonitorInfo:
    return MonitorInfo(index=1, left=0, top=0, width=1000, height=600, is_primary=True)


def test_privacy_shield_blocks_url_smuggling_view_source_fqdn_dot_and_control_chars() -> None:
    shield = PrivacyShield()

    # view-source wrapper, trailing FQDN dot, control chars, bare host, and extended internal schemes
    for blocked_url in (
        "view-source:https://vault.bitwarden.com/#/vault",
        "view-source:view-source:https://1password.com/signin",
        "https://vault.bitwarden.com./login",
        "https://sub.lastpass.com.:443/vault",
        "chrome\t://settings/passwords",
        "devtools://devtools/bundled/inspector.html",
        "moz-extension://abc123/popup.html",
        "vault.bitwarden.com/app",
    ):
        is_blocked, reason = shield.is_url_blocked(blocked_url)
        assert is_blocked is True and reason is not None, f"Expected blocked: {blocked_url}"

    # Boundary safety: lookalike suffix domain must NOT falsely match
    assert shield.is_url_blocked("https://not1password.com/home") == (False, None)
    assert shield.is_url_blocked("https://www.google.com/search?q=1password.com") == (False, None)

    snap = shield.debug_snapshot()
    assert snap["urls_blocked"] == 8
    assert snap["urls_allowed"] == 2
    assert "PrivacyShield" in shield.format_debug_report()


def test_privacy_shield_config_epoch_prevents_stale_cache_writeback_and_isolates_config() -> None:
    cfg = PrivacyShieldConfig(enabled=True, blocked_processes=["bitwarden.exe"])
    shield = PrivacyShield(config=cfg, window_enumerator=lambda: [])
    # Mutating caller's config object must NOT affect shield's internal compiled rules
    cfg.blocked_processes.append("notepad.exe")
    assert shield.is_window_blocked("notepad.exe", "notes.txt") == (False, None)

    # Simulate update_config() racing during an in-flight UIA password query
    class _RacingUia:
        def find_password_field_rects(self, hwnd: int, monitor: MonitorInfo):
            shield.update_config(PrivacyShieldConfig(enabled=True, mask_password_fields=True))
            return [(10, 10, 100, 40)]

    shield.set_uia_engine(_RacingUia())  # type: ignore[arg-type]
    rects = shield._get_password_rects_cached(101, (0, 0, 500, 500), _mon())
    assert rects == [(10, 10, 100, 40)]
    # Because config_epoch advanced mid-call, stale result MUST NOT populate cache
    assert shield._pw_cache_key is None


def test_privacy_shield_enumerator_error_and_private_cache_eviction_telemetry() -> None:
    def _boom():
        raise RuntimeError("desktop unavailable")

    shield = PrivacyShield(window_enumerator=_boom)
    assert shield.get_redaction_rects(_mon()) == []
    assert shield.debug_snapshot()["enum_errors"] == 1

    # Private-window cache stays bounded at _MAX_PRIVATE_WIN_CACHE without full-cache thrash
    class _AllPrivateUia:
        def is_private_browser_window(self, hwnd: int) -> bool:
            return True

    shield.set_uia_engine(_AllPrivateUia())  # type: ignore[arg-type]
    for hwnd in range(1, 150):
        assert shield._is_private_browser_window_cached(hwnd, "chrome.exe") is True
    snap = shield.debug_snapshot()
    assert snap["private_win_cache_size"] <= 128
    assert snap["priv_cache_misses"] == 149
