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


def test_act_batch_empty_driver_exception_and_context_error_preserve_steps() -> None:
    from types import SimpleNamespace

    # Empty batch must fail closed, never "verified"
    empty = SimpleNamespace(actions=[], stop_on_change=True)
    r_empty = execute_act_batch(empty, run_one=lambda _: {"status": "verified"}, context_fingerprint=lambda: "c")  # type: ignore[arg-type]
    assert r_empty.status == "failed" and r_empty.stop_reason == "empty_batch"

    # Exception on step 1 preserves step 0 receipt and returns partial
    batch2 = SimpleNamespace(
        actions=[SimpleNamespace(op="focus", target_id="t1"), SimpleNamespace(op="click", target_id="t2")],
        stop_on_change=True,
    )

    def _run_fail_second(act):
        if act.op == "click":
            raise RuntimeError("target detached")
        return {"status": "verified"}

    r_part = execute_act_batch(batch2, run_one=_run_fail_second, context_fingerprint=lambda: "same")  # type: ignore[arg-type]
    assert r_part.status == "partial" and r_part.completed_count == 1
    assert len(r_part.steps) == 2 and r_part.steps[0]["status"] == "verified" and r_part.steps[1]["status"] == "error"

    # context_fingerprint raising mid-batch stops cleanly preserving step 0
    ctx_calls = {"n": 0}

    def _flaky_ctx():
        ctx_calls["n"] += 1
        if ctx_calls["n"] > 1:
            raise RuntimeError("window closed")
        return "ctx_0"

    r_ctx = execute_act_batch(batch2, run_one=lambda _: {"status": "verified"}, context_fingerprint=_flaky_ctx)  # type: ignore[arg-type]
    assert r_ctx.status == "stopped_on_change" and r_ctx.completed_count == 1
    assert r_ctx.stop_reason == "context_fingerprint_error"


def test_gemini_schema_cycle_breaking_description_preservation_const_and_cache_isolation() -> None:
    from app.gemini_schema import (
        clear_schema_cache,
        get_schema_cache_debug_snapshot,
        sanitize_json_schema,
        to_gemini_response_schema,
    )

    clear_schema_cache()

    raw_cyclic = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": {
            "Node": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "kind": {"type": "string", "const": "node"},
                    "score": {"type": "number", "exclusiveMinimum": 0, "examples": [0.5]},
                    "child": {
                        "anyOf": [{"$ref": "#/$defs/Node"}, {"type": "null"}],
                        "description": "Optional recursive child node",
                    },
                },
            }
        },
        "$ref": "#/$defs/Node",
    }

    cleaned = sanitize_json_schema(raw_cyclic)
    assert "additionalProperties" not in cleaned
    assert "$schema" not in cleaned
    assert cleaned["properties"]["kind"]["enum"] == ["node"]
    assert "const" not in cleaned["properties"]["kind"]
    assert "exclusiveMinimum" not in cleaned["properties"]["score"]
    assert "examples" not in cleaned["properties"]["score"]
    # Recursive child broke cycle without RecursionError and preserved description + nullable!
    assert cleaned["properties"]["child"]["nullable"] is True
    assert cleaned["properties"]["child"]["description"] == "Optional recursive child node"

    # Model caching returns isolated deep copies (caller mutation cannot poison cache)
    calls = {"n": 0}

    class _FakeModel:
        @classmethod
        def model_json_schema(cls):
            calls["n"] += 1
            return {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": False}

    s1 = to_gemini_response_schema(_FakeModel)  # type: ignore[arg-type]
    s1["required"] = ["a"]
    s2 = to_gemini_response_schema(_FakeModel)  # type: ignore[arg-type]
    assert calls["n"] == 1
    assert "required" not in s2
    snap = get_schema_cache_debug_snapshot()
    assert snap["stats"]["hits"] == 1 and snap["stats"]["misses"] == 1 and snap["stats"]["cycles_broken"] >= 1


def test_validate_desktop_action_nan_wait_nul_text_literal_plus_and_telemetry() -> None:
    from app.actions import get_actions_debug_snapshot, reset_actions_debug_stats, validate_desktop_action
    from app.geometry import RectPx

    reset_actions_debug_stats()
    rect = RectPx(0, 0, 1920, 1080)

    # Literal `+` chord and tuple + windows alias
    assert validate_desktop_action("hotkey", {"keys": "ctrl++"}, rect).keys == ("ctrl", "plus")
    assert validate_desktop_action("hotkey", {"keys": "+"}, rect).keys == ("plus",)
    assert validate_desktop_action("hotkey", {"keys": ("windows", "l")}, rect).keys == ("win", "l")

    # Reject NaN/inf wait, NUL-byte text, non-str button/direction/name
    for bad_name, bad_args in (
        ("wait", {"seconds": float("nan")}),
        ("wait", {"seconds": float("inf")}),
        ("wait", {"seconds": True}),
        ("type", {"text": "hello\x00world"}),
        ("click", {"x": 500, "y": 500, "button": 123}),
        ("scroll", {"x": 500, "y": 500, "direction": None}),
        ("", {}),
    ):
        with pytest.raises(ValueError):
            validate_desktop_action(bad_name, bad_args, rect)

    stats = get_actions_debug_snapshot()
    assert stats["validated"] == 3 and stats["rejected"] == 7


def test_canvas_registry_bounds_validation_owner_invalidation_and_telemetry() -> None:
    from app.canvas_registry import CanvasRegistry
    from app.geometry import RectPx

    for bad_ttl in (0, -5.0, float("nan"), True):
        with pytest.raises(ValueError):
            CanvasRegistry(ttl_seconds=bad_ttl)  # type: ignore[arg-type]

    creg = CanvasRegistry(ttl_seconds=60.0, max_entries=2)
    with pytest.raises(ValueError):
        creg.register(owner_id="", hwnd=1, safe_rect=RectPx(0, 0, 100, 100))
    with pytest.raises(ValueError):
        creg.register(owner_id="o1", hwnd=1, safe_rect=RectPx(0, 0, 0, 100))
    with pytest.raises(ValueError):
        creg.register(owner_id="o1", hwnd=1, safe_rect=RectPx(0, 0, 100, 100), zoom_percent=float("nan"))

    c1 = creg.register(owner_id="o1", hwnd=10, safe_rect=RectPx(0, 0, 400, 300))
    c2 = creg.register(owner_id="o1", hwnd=10, safe_rect=RectPx(0, 0, 400, 300))
    c3 = creg.register(owner_id="o2", hwnd=20, safe_rect=RectPx(0, 0, 400, 300))
    # max_entries=2 evicted c1
    with pytest.raises(ValueError, match="Unknown"):
        creg.resolve_and_validate(owner_id="o1", canvas_id=c1.canvas_id, frame_id=c1.frame_id)

    # Foreign owner cannot invalidate c2
    assert creg.invalidate(c2.canvas_id, owner_id="o2") is False
    assert creg.invalidate(c2.canvas_id, owner_id="o1") is True
    assert creg.forget_owner("o2") == 1
    assert creg.debug_snapshot()["active_entries"] == 0
    assert "[CanvasRegistry]" in creg.format_debug_report()
