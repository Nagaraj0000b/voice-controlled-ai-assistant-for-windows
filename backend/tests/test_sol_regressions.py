"""Offline release gates for the audited v0.5.0 checkout. Expected failures before fixes.
Run with backend/.venv Python and pytest. No desktop, network or real credentials.
These are behavioral contracts. Adapt API bindings as modules evolve. Keep the assertions.
"""
from pathlib import Path
from types import SimpleNamespace
import sys
from unittest.mock import MagicMock
import io

import pytest
from PIL import Image

local = Path(__file__).resolve().parents[1]
backend = local if (local / "app" / "providers").is_dir() else Path(
    r"C:\Users\nagga\Desktop\ai agent\test\gemini-live-windows\backend")
sys.path.insert(0, str(backend))

from google.genai import types as t
from app.canvas import CanvasRegistration
from app.geometry import RectPx
from app.outcomes import evaluate_no_call_outcome
from app.providers import GenerateContentComputerUseProvider, ProviderProfile, ProviderResult
from app.providers.generate_cu import parse_gc_response
from app.strokes import MouseDrawStrokesArgs, execute_stroke_batch
from app.verify import verify_roi_change
from app.browser_driver import ManagedBrowserDriver
from app.browser_targets import WebActArgs

def reply(reason="STOP"):
    content = t.Content(role="model", parts=[
        t.Part(function_call=t.FunctionCall(id="probe1", name="click", args={"x":500,"y":500}))
    ])
    return SimpleNamespace(candidates=[SimpleNamespace(content=content, finish_reason=reason)])

def test_prior_action_is_not_goal_evidence():
    state, *_ = evaluate_no_call_outcome(public_text="Done.", verified_actions=1,
        issued_mutations=1, finish_reason="STOP", has_independent_evidence=False)
    assert state != "succeeded", "One intermediate action cannot establish the final goal"

@pytest.mark.parametrize("reason", ["MAX_TOKENS", "SAFETY"])
def test_incomplete_response_never_dispatches(reason):
    turn, _ = parse_gc_response(reply(reason), provider="generate_cu", model="fixture", duration_ms=1)
    assert turn.status in ("failed","blocked","incomplete") and not turn.calls

def test_retry_does_not_append_duplicate_results():
    im = io.BytesIO()
    Image.new("RGB",(32,18)).save(im, format="PNG")
    png = im.getvalue()
    client = MagicMock()
    sent = []
    def capture(**kw):
        sent.append(tuple(c.model_dump_json(exclude_none=True) for c in kw["contents"]))
        if len(sent) == 2:
            raise TimeoutError("scripted")
        return reply()
    client.models.generate_content.side_effect = capture
    gc = GenerateContentComputerUseProvider(api_key="unused",client=client)
    turn = gc.start(goal="fixture", jpeg_bytes=png, deadline_s=5,
        profile=ProviderProfile(model="fixture",system_instruction="fixture"))
    out = ProviderResult(0,"probe1","click","issued","issued",{"status":"issued"},png)
    with pytest.raises(TimeoutError):
        gc.advance(turn=turn,ordered_results=[out],deadline_s=5)
    gc.advance(turn=turn,ordered_results=[out],deadline_s=5)
    lengths = [len(s) for s in sent]
    assert lengths == [1,3,3] and sent[1] == sent[2], f"History lengths were {lengths}"

def stroke_args(frame_id):
    return MouseDrawStrokesArgs.model_validate(dict(canvas_id="surface",frame_id=frame_id,
        strokes=[dict(id="path1",start=dict(x=2000,y=2000),
                      segments=[dict(kind="L",end=dict(x=7000,y=7000))])],dry_run=False))

def dry_driver(frame_id, events):
    reg = CanvasRegistration("surface","current",123,RectPx(0,0,500,500))
    return execute_stroke_batch(stroke_args(frame_id), reg, move_fn=lambda *_:events.append("move"),
        down_fn=lambda *_:events.append("down"),up_fn=lambda *_:events.append("up"),
        sleep_fn=lambda _:None,check_focus_fn=lambda:True)

def test_stale_frame_cannot_draw():
    events = []
    try:
        dry_driver("stale", events)
    except ValueError:
        pass
    assert not events, f"Dispatched {len(events)} events on a stale frame"

def test_completed_pointer_path_needs_ink_readback():
    events = []
    result = dry_driver("current",events)
    assert result["status"] != "verified" and not result["verified_ids"]

def test_unselected_visible_tab_is_not_selected():
    driver = ManagedBrowserDriver(profile_dir=Path("unused"))
    page, locator = MagicMock(), MagicMock()
    page.get_by_role.return_value = locator
    locator.count.return_value = 1
    locator.nth.return_value = locator
    locator.inner_text.return_value = "Choice"
    locator.get_attribute.return_value = "false"
    locator.is_visible.return_value = True
    locator.is_enabled.return_value = True
    locator.bounding_box.return_value = dict(x=0,y=0,width=100,height=40)
    page.url = "https://example.invalid/"
    driver._pages["p"] = page
    frame, nodes = driver.enumerate_visible_nodes("p")
    tab = next(n for n in nodes if n.role == "tab")
    try:
        result = driver.execute_web_act(WebActArgs(page_id="p",frame_id=frame,
             action={"op":"wait_for","target_id":tab.target_id,"state":"selected"}))
    except TimeoutError:
        return
    assert result["status"] != "verified", "Visibility cannot prove selection"

def test_roi_signal_is_not_goal_evidence():
    # Passing control. Demonstrates opposite errors under the existing full-frame threshold.
    before = Image.new("RGB",(1024,576))
    def current_rule(box):
        after = before.copy()
        after.paste("white",box)
        return verify_roi_change(before, after, RectPx(0,0,1024,576),
            mask_rects=[RectPx(0,0,1024,68)], min_changed_ratio=0.002).changed
    assert not current_rule((120,120,136,136))
    assert current_rule((800,400,880,480))

def test_cancel_between_focus_and_typing_stops_text():
    from app.computer_use_agent import ComputerUseAgent
    import threading
    ctrl = MagicMock()
    ctrl._abort_event = threading.Event()
    cancel = threading.Event()
    ctrl.mouse_click.side_effect = lambda *a,**kw: cancel.set()
    agent = ComputerUseAgent(ctrl)
    monitor = SimpleNamespace(index=1,left=0,top=0,width=1920,height=1080)
    agent._execute_action("type_text_at",dict(text="fixture",x=250,y=250),monitor,cancel)
    assert not ctrl.keyboard_type.called, "Typed after cancellation during focus"

def test_model_cannot_hold_host_mouse_across_predictions():
    from app.computer_use_agent import ComputerUseAgent
    import threading
    ctrl = MagicMock()
    ctrl._abort_event = threading.Event()
    ctrl.mouse_button_hold.return_value = {}
    agent = ComputerUseAgent(ctrl)
    monitor = SimpleNamespace(index=1,left=0,top=0,width=1920,height=1080)
    agent._execute_action("mouse_down",dict(x=250,y=250),monitor,threading.Event())
    assert not ctrl.mouse_button_hold.called, "Standalone host mouse_down reached driver"

def test_browser_suite_cannot_substitute_replay(monkeypatch):
    # Do not use --desktop here, even when a real desktop runner becomes available.
    import runpy
    bench = backend.parent / "bench"
    monkeypatch.syspath_prepend(str(bench))
    runner = runpy.run_path(str(bench/"run.py"),run_name="sol_regression_fixture")
    monkeypatch.setattr(sys,"argv",["run.py","--suite","browser","--trials","1"])
    try:
        result = runner["main"]()
    except SystemExit as e:
        result = e.code
    assert result not in (None,0), "Unperformed browser suite reported success"
