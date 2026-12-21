"""Phase 5 tests: strict web_act / ui_act / act_batch schemas and browser driver safety."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.browser_driver import ManagedBrowserDriver
from app.browser_targets import ActBatchArgs, UiActArgs, WebActArgs


def test_structured_action_discriminated_unions() -> None:
    w = WebActArgs.model_validate({"frame_id": "wf_1", "page_id": "pg_1", "action": {"op": "fill", "target_id": "n_1", "value": "Mira"}})
    assert w.action.op == "fill"

    u = UiActArgs.model_validate({"frame_id": "f_1", "window_id": "w_1", "action": {"op": "wait_for", "target_id": "btn_1", "state": "visible"}})
    assert u.action.op == "wait_for"

    b = ActBatchArgs.model_validate(
        {
            "frame_id": "f_1",
            "stop_on_change": True,
            "actions": [
                {"op": "focus", "target_id": "inp_1"},
                {"op": "fill", "target_id": "inp_1", "value": "Mira Test"},
            ],
        }
    )
    assert len(b.actions) == 2

    # Rejects unknown fields, stop_on_change=False, bad target_id, and >4 batch items
    for bad in (
        {"frame_id": "f1", "stop_on_change": False, "actions": [{"op": "click", "target_id": "n1"}]},
        {"frame_id": "f1", "stop_on_change": True, "actions": [{"op": "eval", "target_id": "n1"}]},
        {"frame_id": "../evil", "stop_on_change": True, "actions": [{"op": "click", "target_id": "n1"}]},
        {"frame_id": "f1", "stop_on_change": True, "actions": [{"op": "click", "target_id": f"n{i}"} for i in range(5)]},
    ):
        with pytest.raises(ValidationError):
            ActBatchArgs.model_validate(bad)


def test_managed_browser_driver_rejects_unknown_page_or_stale_frame() -> None:
    drv = ManagedBrowserDriver()
    with pytest.raises(ValueError, match="not found"):
        drv.execute_web_act(WebActArgs.model_validate({"frame_id": "f1", "page_id": "pg_missing", "action": {"op": "click", "target_id": "n1"}}))
