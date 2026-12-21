"""Isolated two-turn Gemini Desktop CU diagnostic for google-genai 3.12.0.
Default = offline, dummy key, real SDK serialization and mocked HTTP responses.
--live {gc,ref,ia} uses GEMINI_API_KEY and can incur charges. ia stores the
synthetic interaction at Google. No real screen, input, or application imports.
"""
import argparse
import base64
import io
import json
import logging
import os
import re
import socket
import sys
import time
from contextlib import ExitStack
from unittest.mock import patch

import httpx2
from google import genai
from google.genai import types as t
from PIL import Image, ImageDraw

MODEL = "gemini-3.5-flash-lite"
SYSTEM = ("This is a simulated desktop test. Use normalized integer coordinates "
          "0 through 999. Do not call other tools.")
GOAL = ("Click once at the center of the large green button with the click tool. "
        "When it becomes blue, answer only DONE and stop.")
TURN = 0


def emit(**fields):
    print(json.dumps(fields, ensure_ascii=True), flush=True)


def require(test, reason):
    if not test:
        raise ValueError(reason)


def frame(done):
    im = Image.new("RGB", (1440, 810), "#f4f4f4")
    ImageDraw.Draw(im).rounded_rectangle((360, 202, 1080, 608), 26,
                                        fill="#1848d0" if done else "#008832")
    out = io.BytesIO()
    im.save(out, "PNG", compress_level=1)
    return out.getvalue()


def ia_image(raw):
    return dict(type="image", mime_type="image/png",
                data=base64.b64encode(raw).decode("ascii"))


def dispatch(fn, **kwargs):
    global TURN
    TURN += 1
    start = time.perf_counter()
    try:
        return fn(**kwargs)
    finally:
        emit(turn=TURN, elapsed_ms=round(1000*(time.perf_counter()-start), 1))


def simulate(calls, ia=False):
    require(len(calls) == 1, "expected_one_call")
    call = calls[0]
    args = (call.arguments if ia else call.args) or {}
    require(call.name == "click" and "safety_decision" not in args, "unexpected_call_or_safety")
    x, y = args.get("x"), args.get("y")
    require(all(type(n) is int and 0 <= n <= 999 for n in (x, y)), "bad_coordinates")
    px, py = x * 1440 // 1000, y * 810 // 1000
    require(390 <= px <= 1050 and 232 <= py <= 578, "missed_button_interior")
    return call, dict(status="clicked", x=x, y=y, pixel=[px, py], active_window="Fixture")


def test_gc(client, named):
    config = t.GenerateContentConfig(
        tools=[t.Tool(computer_use=t.ComputerUse(
            environment=t.Environment.ENVIRONMENT_DESKTOP,
            enable_prompt_injection_detection=True))],
        system_instruction=SYSTEM, temperature=0.1,
        thinking_config=t.ThinkingConfig(thinking_level=t.ThinkingLevel.MEDIUM))
    history = [t.Content(role="user", parts=[
        t.Part.from_text(text=GOAL), t.Part.from_bytes(data=frame(False), mime_type="image/png")])]

    def predict():
        r = dispatch(client.models.generate_content, model=MODEL, contents=history, config=config)
        require(r.candidates and len(r.candidates) == 1, "missing_candidate")
        c = r.candidates[0]
        require(c.finish_reason == t.FinishReason.STOP and c.content and c.content.parts,
                "incomplete_or_blocked")
        return c.content

    answer = predict()
    call, result = simulate([p.function_call for p in answer.parts if p.function_call])
    history.append(answer)
    if named:
        result["image_ref"] = {"$ref": "after.png"}
        image = t.FunctionResponsePart(inline_data=t.FunctionResponseBlob(
            data=frame(True), mime_type="image/png", display_name="after.png"))
    else:
        image = t.FunctionResponsePart(inline_data=t.FunctionResponseBlob(
            data=frame(True), mime_type="image/png"))
    fr = t.FunctionResponse(id=call.id, name=call.name, response=result, parts=[image])
    history.append(t.Content(role="user", parts=[t.Part(function_response=fr)]))
    final = predict()
    require(not any(p.function_call for p in final.parts), "additional_call")
    return "".join(p.text or "" for p in final.parts if not p.thought)


def test_ia(client):
    common = dict(model=MODEL, store=True, system_instruction=SYSTEM, timeout=20.0,
                  automatic_continuation=False, generation_config={"thinking_level": "medium"},
                  tools=[dict(type="computer_use", environment="desktop",
                              enable_prompt_injection_detection=True)])
    create = client.interactions.create
    first = dispatch(create, **common, input=[dict(type="text", text=GOAL), ia_image(frame(False))])
    require(first.status == "requires_action" and first.id, "unexpected_first_status")
    call, result = simulate([s for s in first.steps or [] if s.type == "function_call"], True)
    require(call.id, "missing_id")
    block = dict(type="function_result", name=call.name, call_id=call.id,
                 result=[dict(type="text", text=json.dumps(result)), ia_image(frame(True))])
    final = dispatch(create, **common, previous_interaction_id=first.id, input=[block])
    require(final.status == "completed", "unexpected_final_status")
    require(not any(s.type == "function_call" for s in final.steps or []), "additional_call")
    return "".join(c.text for s in final.steps or [] if s.type == "model_output"
                   for c in s.content if c.type == "text")


def mock_send(client, request, *args, **kwargs):
    p = json.loads(request.content)
    emit(path=request.url.path, body_bytes=len(request.content))
    a = {"x": 500, "y": 500, "intent": "test"}
    if "input" in p:
        if TURN == 1:
            require(p["input"][0]["type"] == "user_input", "bad_input")
            body = dict(id="i1", status="requires_action", steps=[
                dict(type="function_call", id="c1", name="click", arguments=a)])
        else:
            block, = p["input"]
            require(p["previous_interaction_id"] == "i1" and block["call_id"] == "c1"
                    and block["type"] == "function_result" and
                    block["result"][1] == ia_image(frame(True)), "bad_result")
            body = dict(id="i2", status="completed", steps=[
                dict(type="model_output", content=[dict(type="text", text="DONE")])])
    else:
        if TURN == 1:
            part = dict(functionCall=dict(id="c1", name="click", args=a), thoughtSignature="YWJj")
        else:
            _, middle, last = p["contents"]
            require(middle["parts"][0]["thoughtSignature"] == "YWJj", "lost_signature")
            fr = last["parts"][0]["functionResponse"]
            blob = fr["parts"][0]
            image = blob.get("inlineData") or blob.get("inline_data")
            mime = image.get("mimeType") or image.get("mime_type")
            require(mime == "image/png", "expected_png_mime")
            require(fr["id"] == "c1" and base64.urlsafe_b64decode(image["data"]) == frame(True),
                    "bad_result")
            if "image_ref" in fr["response"]:
                require((image.get("displayName") or image.get("display_name")) ==
                        fr["response"]["image_ref"]["$ref"], "bad_ref")
            part = dict(text="DONE")
        body = dict(candidates=[dict(finishReason="STOP", content=dict(role="model", parts=[part]))])
    return httpx2.Response(200, json=body, request=request)


def offline_only(*args, **kwargs):
    raise RuntimeError("offline_guard")


def diagnostic(exc, key):
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", {}) or {}
    status = getattr(response, "status_code", None) or getattr(exc, "code", None)
    message = str(getattr(exc, "message", None) or
                  (str(exc) if isinstance(exc, ValueError) else "No safe message"))
    message = message.replace(key, "[redacted]")
    message = re.sub(r"https?://\S+|[\w+/=_-]{48,}|AIza[\w-]+", "[redacted]", message)
    emit(turn=TURN, error=type(exc).__name__, http=status if isinstance(status, int) else None,
         retry_after=headers.get("retry-after"), message=message[:1200])


def main():
    global TURN
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", choices=["gc", "ref", "ia"])
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    key = os.environ.get("GEMINI_API_KEY") if args.live else "dummy-key-offline"
    if not key:
        parser.error("Set GEMINI_API_KEY in the process environment for live runs")
    success = True
    with ExitStack() as ctx:
        if not args.live:
            ctx.enter_context(patch.object(socket, "getaddrinfo", offline_only))
            ctx.enter_context(patch.object(socket.socket, "connect", offline_only))
            ctx.enter_context(patch.object(httpx2.Client, "send", mock_send))
        for mode in ([args.live] if args.live else ["gc", "ref", "ia"]):
            TURN = 0
            emit(mode=mode, live=bool(args.live), sdk=genai.__version__, model=MODEL)
            try:
                with genai.Client(api_key=key, http_options=t.HttpOptions(
                        api_version="v1", timeout=20000, retry_options=t.HttpRetryOptions(attempts=1))) as c:
                    final = test_ia(c) if mode == "ia" else test_gc(c, mode == "ref")
                    require(TURN == 2 and final.strip() == "DONE", "unexpected_final_text")
                    emit(passed=True)
            except Exception as exc:
                diagnostic(exc, key)
                success = False
    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
