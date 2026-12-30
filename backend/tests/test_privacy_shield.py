"""Tests for v1.1.0 Screen Privacy Shield (UIA IsPassword masking, blocklist, Z-order, REST)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.main import app, runtime
from app.privacy_shield import PrivacyShield, PrivacyShieldConfig
from app.schemas import MonitorInfo
from app.screen_capture import ScreenCaptureService


def _mon() -> MonitorInfo:
    return MonitorInfo(index=1, left=0, top=0, width=1000, height=600, is_primary=True)


def test_privacy_shield_masks_blocked_process_incognito_and_password_pixels() -> None:
    """Blocked windows & foreground UIA IsPassword rects must be solidly masked to #09090B."""
    fake_windows = [
        # Foreground Chrome window with a password field at (100, 200, 360, 240)
        (101, "chrome.exe", "Sign in - Google Chrome", (0, 0, 500, 600), True),
        # Visible Bitwarden window on top-right
        (202, "bitwarden.exe", "Bitwarden Vault", (520, 20, 960, 340), False),
        # Visible InPrivate window on bottom-right (non-occluded)
        (303, "msedge.exe", "Banking Portal - InPrivate", (520, 380, 960, 590), False),
    ]

    class _FakeUia:
        def __init__(self) -> None:
            self.calls = 0

        def find_password_field_rects(self, hwnd: int, monitor: MonitorInfo):
            self.calls += 1
            return [(100, 200, 360, 240)] if hwnd == 101 else []

    uia = _FakeUia()
    shield = PrivacyShield(
        config=PrivacyShieldConfig(enabled=True, mask_password_fields=True, mask_incognito_windows=True),
        uia_engine=uia,  # type: ignore[arg-type]
        window_enumerator=lambda: fake_windows,
        password_cache_ttl_s=1.0,
    )

    img = Image.new("RGB", (1000, 600), (240, 240, 240))
    report = shield.redact_image(img, _mon())
    assert report.redacted_count == 3
    assert "password_field" in report.reasons
    assert "blocked_process:bitwarden.exe" in report.reasons
    assert "blocked_title:inprivate" in report.reasons

    # Verify raw pixels are completely overwritten inside masked regions & preserved outside
    assert img.getpixel((120, 210)) == (9, 9, 11)   # inside password box
    assert img.getpixel((700, 180)) == (9, 9, 11)   # inside Bitwarden
    assert img.getpixel((700, 480)) == (9, 9, 11)   # inside InPrivate window
    assert img.getpixel((450, 100)) == (240, 240, 240)  # unmasked Chrome region untouched

    # Second pass inside TTL must hit password rect cache (no extra UIA COM call)
    shield.redact_image(img, _mon())
    assert uia.calls == 1


def test_privacy_shield_respects_z_order_occlusion_and_pause_frame_mode() -> None:
    """A blocked window fully hidden behind a foreground non-blocked window must not trigger masking."""
    fake_windows = [
        # Full-screen foreground VS Code covering everything
        (1, "code.exe", "main.py - Visual Studio Code", (0, 0, 1000, 600), True),
        # Bitwarden completely behind VS Code
        (2, "bitwarden.exe", "Bitwarden Vault", (100, 100, 500, 400), False),
    ]
    shield = PrivacyShield(
        config=PrivacyShieldConfig(enabled=True, mask_password_fields=False),
        window_enumerator=lambda: fake_windows,
    )
    img = Image.new("RGB", (1000, 600), (180, 200, 220))
    rep = shield.redact_image(img, _mon())
    assert rep.redacted_count == 0
    assert img.getpixel((200, 200)) == (180, 200, 220)

    # pause_frame mode blanks entire screenshot when blocked window IS visible
    shield_pause = PrivacyShield(
        config=PrivacyShieldConfig(enabled=True, mask_password_fields=False, redaction_mode="pause_frame"),
        window_enumerator=lambda: [
            (2, "bitwarden.exe", "Bitwarden Vault", (100, 100, 500, 400), True),
        ],
    )
    img2 = Image.new("RGB", (1000, 600), (200, 200, 200))
    rep2 = shield_pause.redact_image(img2, _mon())
    assert rep2.frame_paused is True
    assert img2.getpixel((900, 50)) == (9, 9, 11)


def test_privacy_domain_blocking_and_rest_round_trip() -> None:
    """Blocked domains and internal browser pages are refused; `/api/privacy` persists settings cleanly."""
    shield = PrivacyShield()
    assert shield.is_url_blocked("https://vault.bitwarden.com/#/vault")[0] is True
    assert shield.is_url_blocked("chrome://settings")[0] is True
    assert shield.is_url_blocked("https://www.youtube.com/watch?v=abc")[0] is False

    # ScreenCaptureService accepts attached PrivacyShield without breaking init
    svc = ScreenCaptureService(privacy_shield=shield)
    assert svc._privacy_shield is shield

    import os
    auth_headers = {"X-Pill-Capability": os.environ["PILL_BRIDGE_CAPABILITY"]}
    with TestClient(app, headers=auth_headers) as client:
        orig_prefs = runtime.memory.get_preferences().model_dump()
        try:
            r_get = client.get("/api/privacy")
            assert r_get.status_code == 200
            assert r_get.json()["config"]["enabled"] is True

            r_post = client.post(
                "/api/privacy",
                json={
                    "enabled": True,
                    "mask_password_fields": True,
                    "mask_incognito_windows": True,
                    "redaction_mode": "mask_rects",
                    "blocked_processes": ["1password.exe", "keepassxc.exe"],
                    "blocked_title_keywords": ["incognito", "netbanking"],
                    "blocked_domains": ["mybank.example"],
                },
            )
            assert r_post.status_code == 200
            assert "mybank.example" in r_post.json()["config"]["blocked_domains"]
            assert runtime.privacy_shield.is_url_blocked("https://login.mybank.example/home")[0] is True
        finally:
            runtime.memory.update_preferences(orig_prefs)
            runtime.apply_preferences(runtime.memory.get_preferences())


@pytest.mark.parametrize("title", ["Voice-Controlled AI Assistant for Windows Dashboard", "Gemini Live Dashboard"])
def test_dashboard_always_masked_from_agent_without_triggering_pause_or_badge(title: str) -> None:
    """The dashboard stays capturable by OS tools but is always masked in agent frames."""
    fake_windows = [
        (401, "electron.exe", title, (540, 20, 990, 580), True),
        (402, "notepad.exe", "notes.txt - Notepad", (0, 0, 500, 600), False),
    ]

    # Even in pause_frame mode, the dashboard is masked cleanly without blanking the whole screen
    shield_pause = PrivacyShield(
        config=PrivacyShieldConfig(enabled=True, mask_password_fields=False, redaction_mode="pause_frame"),
        window_enumerator=lambda: fake_windows,
    )
    img = Image.new("RGB", (1000, 600), (220, 220, 220))
    rep = shield_pause.redact_image(img, _mon())
    assert rep.frame_paused is False
    assert rep.redacted_count == 0
    assert img.getpixel((700, 300)) == (9, 9, 11)
    assert img.getpixel((200, 300)) == (220, 220, 220)

    # Even when PrivacyShield is disabled, the dashboard is still masked from the agent
    shield_off = PrivacyShield(
        config=PrivacyShieldConfig(enabled=False, mask_password_fields=False),
        window_enumerator=lambda: fake_windows,
    )
    img2 = Image.new("RGB", (1000, 600), (220, 220, 220))
    rep2 = shield_off.redact_image(img2, _mon())
    assert rep2.redacted_count == 0
    assert img2.getpixel((700, 300)) == (9, 9, 11)
    assert img2.getpixel((200, 300)) == (220, 220, 220)

    # When occluded by a higher Z-order foreground window, the foreground window is untouched
    shield_occluded = PrivacyShield(
        config=PrivacyShieldConfig(enabled=True, mask_password_fields=False),
        window_enumerator=lambda: [
            (403, "code.exe", "main.py - Visual Studio Code", (0, 0, 1000, 600), True),
            (401, "electron.exe", title, (540, 20, 990, 580), False),
        ],
    )
    img3 = Image.new("RGB", (1000, 600), (180, 190, 200))
    shield_occluded.redact_image(img3, _mon())
    assert img3.getpixel((700, 300)) == (180, 190, 200)


def test_privacy_shield_is_window_blocked_matches_processes_and_incognito() -> None:
    shield = PrivacyShield(config=PrivacyShieldConfig(enabled=True, mask_incognito_windows=True))
    blocked, reason = shield.is_window_blocked("bitwarden.exe", "Bitwarden Vault")
    assert blocked is True
    assert reason == "blocked_process:bitwarden.exe"

    blocked_inc, reason_inc = shield.is_window_blocked("chrome.exe", "New Tab - Incognito")
    assert blocked_inc is True
    assert reason_inc == "blocked_title:incognito"

    ok_blocked, ok_reason = shield.is_window_blocked("chrome.exe", "YouTube Music - Google Chrome")
    assert ok_blocked is False
    assert ok_reason is None

    shield_no_inc = PrivacyShield(config=PrivacyShieldConfig(enabled=True, mask_incognito_windows=False))
    assert shield_no_inc.is_window_blocked("chrome.exe", "New Tab - Incognito") == (False, None)


def test_privacy_shield_masks_chrome_incognito_without_incognito_in_title_via_uia() -> None:
    """Modern Chrome omits 'Incognito' from Win32 titles; UIA badge detection must still mask it and cache."""
    fake_windows = [
        (505, "chrome.exe", "compiler - Google Search - Google Chrome", (0, 0, 1000, 600), True),
    ]

    class _FakeIncognitoUia:
        def __init__(self) -> None:
            self.priv_calls = 0

        def find_password_field_rects(self, hwnd: int, monitor: MonitorInfo):
            return []

        def is_private_browser_window(self, hwnd: int) -> bool:
            self.priv_calls += 1
            return hwnd == 505

    uia = _FakeIncognitoUia()
    shield = PrivacyShield(
        config=PrivacyShieldConfig(enabled=True, mask_password_fields=True, mask_incognito_windows=True),
        uia_engine=uia,  # type: ignore[arg-type]
        window_enumerator=lambda: fake_windows,
    )
    img = Image.new("RGB", (1000, 600), (235, 235, 235))
    rep = shield.redact_image(img, _mon())
    assert rep.redacted_count == 1
    assert "blocked_title:incognito" in rep.reasons
    assert img.getpixel((500, 300)) == (9, 9, 11)

    # Second call within TTL must hit the per-HWND cache (no extra UIA walk)
    shield.redact_image(img, _mon())
    assert uia.priv_calls == 1

    # Respects mask_incognito_windows=False
    shield.update_config(PrivacyShieldConfig(enabled=True, mask_password_fields=False, mask_incognito_windows=False))
    img2 = Image.new("RGB", (1000, 600), (235, 235, 235))
    rep2 = shield.redact_image(img2, _mon())
    assert rep2.redacted_count == 0
    assert img2.getpixel((500, 300)) == (235, 235, 235)
