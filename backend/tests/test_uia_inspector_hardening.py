"""Unit tests for hardened uia_inspector.py COM caching, SetValue truthfulness, and telemetry (v1.17.29)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.schemas import MonitorInfo
from app.uia_inspector import UIAutomationEngine


def _mon() -> MonitorInfo:
    return MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)


def test_uia_inspector_caches_com_conditions_and_combines_private_browser_query() -> None:
    eng = UIAutomationEngine()
    fake_mod = SimpleNamespace()
    fake_uia = MagicMock()
    fake_root = MagicMock()
    fake_root.CurrentName = "Google Chrome"
    fake_root.FindFirst.return_value = None
    fake_uia.ElementFromHandle.return_value = fake_root
    eng._get_uia = lambda: (fake_mod, fake_uia)  # type: ignore[method-assign]

    # Single combined FindFirst call per window (not two separate Incognito/InPrivate walks)
    assert eng.is_private_browser_window(123) is False
    assert fake_root.FindFirst.call_count == 1
    create_calls_after_first = fake_uia.CreatePropertyCondition.call_count

    # Second call reuses thread-local cached COM condition (zero new CreatePropertyCondition calls)
    assert eng.is_private_browser_window(456) is False
    assert fake_uia.CreatePropertyCondition.call_count == create_calls_after_first
    assert eng.debug_snapshot()["stats"]["private_window_checks"] == 2
    assert "UIAutomationEngine" in eng.format_debug_report()


def test_uia_set_value_rejects_nul_empty_readback_false_positive_and_readonly() -> None:
    eng = UIAutomationEngine()
    fake_iface = object()
    fake_mod = SimpleNamespace(IUIAutomationValuePattern=fake_iface)
    fake_uia = MagicMock()
    fake_root = MagicMock()
    fake_uia.ElementFromHandle.return_value = fake_root
    eng._get_uia = lambda: (fake_mod, fake_uia)  # type: ignore[method-assign]

    # Reject NUL bytes
    with pytest.raises(ValueError, match="NUL"):
        eng.set_value_in_hwnds([("active_window", 1)], "Search", "bad\x00text")

    # Blank name_query returns None safely (never activates first arbitrary control)
    assert eng.find_and_activate_in_hwnds([("active_window", 1)], "   ") is None

    # Empty readback after non-empty SetValue must report verified=False (not false positive!)
    fake_el = MagicMock()
    fake_el.CurrentName = "Search"
    fake_el.CurrentControlType = 50004
    fake_el.CurrentIsEnabled = True
    fake_el.CurrentIsOffscreen = False
    fake_el.CurrentIsPassword = False
    fake_el.CurrentBoundingRectangle = SimpleNamespace(left=10, top=10, right=200, bottom=40)
    fake_pat = MagicMock()
    fake_pat.CurrentIsReadOnly = False
    fake_pat.CurrentValue = ""
    fake_raw_pat = MagicMock()
    fake_raw_pat.QueryInterface.return_value = fake_pat
    fake_el.GetCurrentPattern.return_value = fake_raw_pat
    fake_root.FindFirst.return_value = fake_el

    res = eng.set_value_in_hwnds(
        [("active_window", 1)],
        "Search",
        "hello",
        automation_id="searchBox",
        monitor=_mon(),
    )
    assert res is not None
    assert res["value_set"] is True
    assert res["verified"] is False

    # Read-only control refuses SetValue cleanly
    fake_pat.CurrentIsReadOnly = True
    fake_pat.SetValue.reset_mock()
    res_ro = eng.set_value_in_hwnds(
        [("active_window", 1)],
        "Search",
        "hello",
        automation_id="searchBox",
        monitor=_mon(),
    )
    assert res_ro is not None and res_ro["value_set"] is False and not fake_pat.SetValue.called
