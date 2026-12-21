"""Unit tests for the fast Accessibility-Tree-First Independent Agent Browser (v0.7.0)."""

from __future__ import annotations

import threading
from types import SimpleNamespace

from app.browser_agent import AgentBrowserController, BrowserActionPlanItem, BrowserCompletionCheck, BrowserTurnPlan
from app.surfaces.base import Receipt, SurfaceBinding


class _FakeWorker:
    def __init__(self) -> None:
        self.epoch = 1
        self.is_paused = False
        self.navigated: list[str] = []
        self._page = SimpleNamespace(url="https://example.test/friends")

    async def navigate(self, url: str) -> dict:
        self.epoch += 1
        self.navigated.append(url)
        self._page.url = url
        return {"navigated": True, "url": url, "epoch": self.epoch}


class _FakeSurface:
    def __init__(self) -> None:
        self.worker = _FakeWorker()
        self.binding = SurfaceBinding(
            surface_id="browser_test",
            kind="browser",
            isolation="independent",
            owner_id="owner1",
            instance_epoch=1,
            account_alias="agent_default",
            capabilities=frozenset({"navigate", "dom_act"}),
            input_space="css",
            width=1440,
            height=900,
        )
        self.performed: list[str] = []

    async def observe(self, _scope):
        return SimpleNamespace(
            binding=self.binding,
            frame_id="bf_1",
            epoch=self.worker.epoch,
            image_png=b"\x89PNG\r\n\x1a\nfake",
            candidates=(
                {"target_id": "el_1", "role": "textbox", "name": "Search", "enabled": True, "selected": None},
                {"target_id": "el_2", "role": "button", "name": "Go", "enabled": True, "selected": None},
            ),
            observed_state={"url": self.worker._page.url, "title": "Friends"},
        )

    async def resolve(self, obs, intent):
        return SimpleNamespace(
            binding=self.binding,
            action_id=f"ba_{intent.op}_{intent.target_id}",
            frame_id=obs.frame_id,
            op=intent.op,
            target_id=intent.target_id,
            args=dict(intent.args),
        )

    async def perform(self, action, _lease):
        self.performed.append(f"{action.op}:{action.target_id}")
        return Receipt(
            binding=self.binding,
            action_id=action.action_id,
            status="issued",
            detail="ok",
            observed_before_frame_id=action.frame_id,
        )

    async def verify(self, _receipt, predicate):
        return SimpleNamespace(outcome="verified" if predicate.kind == "text_visible" and predicate.expected_value == "Mira" else "contradicted")


def test_browser_agent_batches_dom_actions_and_emits_surface_events() -> None:
    events: list[dict] = []
    ctrl = AgentBrowserController()
    ctrl.set_emitter(events.append)
    fake_surface = _FakeSurface()

    calls = [0]

    def _planner(**_kwargs):
        calls[0] += 1
        if calls[0] == 1:
            return (
                BrowserTurnPlan(
                    status="continue",
                    summary="Search and submit",
                    actions=[
                        BrowserActionPlanItem(op="fill", target_id="el_1", value="Mira"),
                        BrowserActionPlanItem(op="click", target_id="el_2", reason="Run search"),
                    ],
                ),
                {"model": "gemini-3.5-flash-lite", "inference_ms": 120.0, "input_tokens": 500, "cached_tokens": 0},
            )
        return (
            BrowserTurnPlan(status="done", summary="Found Mira on Friends page.", completion=[BrowserCompletionCheck(kind="text_visible", value="Mira")]),
            {"model": "gemini-3.5-flash-lite", "inference_ms": 95.0, "input_tokens": 420, "cached_tokens": 200},
        )

    try:
        res = ctrl.run_task_sync(
            goal="Find Mira",
            owner_id="owner1",
            run_id="r_test",
            api_key="test-key-1234",
            url="example.test/friends",
            planner_fn=_planner,
            surface_override=fake_surface,  # type: ignore[arg-type]
        )
    finally:
        ctrl.close()

    assert res["ok"] is True
    assert res["state"] == "succeeded"
    assert res["isolation"] == "independent"
    assert res["actions_executed"] == 2
    assert fake_surface.performed == ["fill:el_1", "click:el_2"]
    assert fake_surface.worker.navigated == ["https://example.test/friends"]

    event_types = [e["type"] for e in events]
    assert "surface_bound" in event_types
    assert event_types.count("effect_observed") == 2
    assert event_types.count("telemetry_update") == 2


def test_browser_agent_honors_cancel_event() -> None:
    ctrl = AgentBrowserController()
    fake_surface = _FakeSurface()
    cancel = threading.Event()
    cancel.set()

    try:
        res = ctrl.run_task_sync(
            goal="Anything",
            owner_id="owner1",
            run_id="r_cancel",
            api_key="test-key-1234",
            cancel_event=cancel,
            surface_override=fake_surface,  # type: ignore[arg-type]
        )
    finally:
        ctrl.close()

    assert res["state"] == "cancelled"
    assert res["ok"] is False
    assert fake_surface.performed == []


def test_browser_agent_does_not_claim_unverified_completion() -> None:
    ctrl = AgentBrowserController()
    try:
        result = ctrl.run_task_sync(goal="Find Mira", owner_id="owner1", run_id="r_no_proof", api_key="test-key-1234",
                                   max_turns=2, surface_override=_FakeSurface(),
                                   planner_fn=lambda **_kwargs: (BrowserTurnPlan(status="done", summary="Finished"), {}))
    finally:
        ctrl.close()
    assert not result["completed"]
    assert result["state"] == "partial"
