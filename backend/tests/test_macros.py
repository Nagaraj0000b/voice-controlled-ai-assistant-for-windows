"""Phase 5 tests: deterministic router priority and stop-on-change batch execution."""

from __future__ import annotations

import pytest

from app.browser_targets import ActBatchArgs
from app.macros import execute_act_batch
from app.router import select_execution_route


def test_router_priority_and_sensitive_vision_guard() -> None:
    assert select_execution_route("Mute system volume").route == "host_background"
    assert select_execution_route("Open chess.com and find Mira", has_managed_browser=True).route == "agent_browser"
    assert select_execution_route("Open chess.com", has_managed_browser=False, allow_host_assisted=False).route == "surface_unavailable"
    assert select_execution_route("Open Notepad", has_guest_pc=True).route == "agent_pc_guest"
    assert select_execution_route("Open Notepad", has_guest_pc=False, allow_host_assisted=True).route == "host_assisted"
    assert select_execution_route("Open Notepad", has_guest_pc=False, allow_host_assisted=False).requires_assisted_opt_in is True


def test_act_batch_stops_immediately_on_context_change() -> None:
    batch = ActBatchArgs.model_validate(
        {
            "frame_id": "f1",
            "stop_on_change": True,
            "actions": [
                {"op": "focus", "target_id": "t1"},
                {"op": "fill", "target_id": "t1", "value": "hello"},
                {"op": "click", "target_id": "t2"},
            ],
        }
    )
    ctx_state = {"val": "ctx_1"}
    ran: list[str] = []

    def run_one(act):
        ran.append(act.op)
        if act.op == "focus":
            # Simulate surprise popup changing context right after step 1!
            ctx_state["val"] = "ctx_popup"
        return {"status": "verified"}

    res = execute_act_batch(batch, run_one=run_one, context_fingerprint=lambda: ctx_state["val"])
    assert res.status == "stopped_on_change"
    assert ran == ["focus"]
    assert res.completed_count == 1
