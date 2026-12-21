"""Phase 2 wire tests: real google-genai 3.12.0 serialization across GC plain, GC named $ref, Interactions, and Vision."""

from __future__ import annotations

import base64
import io
import json
from unittest.mock import patch

import httpx2
from PIL import Image
import pytest

from app.providers import (
    ProviderProfile,
    ProviderResult,
    create_provider,
)


def _png(color: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (128, 72), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def test_wire_gc_plain_named_ref_and_two_simultaneous_calls() -> None:
    f1 = _png((10, 140, 40))
    f2 = _png((30, 80, 210))
    f3 = _png((200, 180, 20))

    for route, named in (("generate", False), ("generate_ref", True)):
        captured_bodies: list[dict] = []

        def fake_send(_client, request, *_args, **_kwargs):
            body = json.loads(request.content)
            captured_bodies.append(body)
            if len(captured_bodies) == 1:
                # Model emits 2 simultaneous calls + thoughtSignature!
                resp_body = {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {"id": "c1", "name": "click", "args": {"x": 200, "y": 300}},
                                        "thoughtSignature": "c2lnMQ==",
                                    },
                                    {
                                        "functionCall": {"id": "c2", "name": "type", "args": {"text": "Mira"}},
                                        "thoughtSignature": "c2lnMg==",
                                    },
                                ],
                            },
                        }
                    ]
                }
            else:
                # Verify thoughtSignatures retained verbatim and BOTH ordered FunctionResponses sent
                middle = body["contents"][1]["parts"]
                assert middle[0]["thoughtSignature"] == "c2lnMQ=="
                assert middle[1]["thoughtSignature"] == "c2lnMg=="
                fr_parts = body["contents"][2]["parts"]
                assert len(fr_parts) == 2
                fr0 = fr_parts[0]["functionResponse"]
                fr1 = fr_parts[1]["functionResponse"]
                assert fr0["id"] == "c1" and fr0["name"] == "click"
                assert fr1["id"] == "c2" and fr1["name"] == "type"
                assert fr1["response"]["safety_acknowledgement"] is True
                blob0 = fr0["parts"][0].get("inlineData") or fr0["parts"][0].get("inline_data")
                assert (blob0.get("mimeType") or blob0.get("mime_type")) == "image/png"
                assert base64.urlsafe_b64decode(blob0["data"]).startswith(b"\x89PNG\r\n\x1a\n")
                if named:
                    ref0 = fr0["response"]["image_ref"]["$ref"]
                    ref1 = fr1["response"]["image_ref"]["$ref"]
                    assert ref0 != ref1
                    assert ref0.endswith(".png")
                    assert (blob0.get("displayName") or blob0.get("display_name")) == ref0
                resp_body = {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {"role": "model", "parts": [{"text": "DONE"}]},
                        }
                    ]
                }
            return httpx2.Response(200, json=resp_body, request=request)

        profile = ProviderProfile(model="gemini-3.5-flash-lite", system_instruction="Test", named_image_refs=named)
        with patch.object(httpx2.Client, "send", fake_send):
            prov = create_provider(route, api_key="dummy-offline-key-12345")
            try:
                t1 = prov.start(goal="Run two actions", jpeg_bytes=f1, profile=profile, deadline_s=15.0)
                assert t1.status == "requires_action" and len(t1.calls) == 2
                results = [
                    ProviderResult(ordinal=0, provider_id="c1", name="click", status="verified", effect="verified", observed={"status": "clicked"}, post_jpeg=f2),
                    ProviderResult(ordinal=1, provider_id="c2", name="type", status="verified", effect="verified", observed={"status": "typed"}, post_jpeg=f3, approved_for_this_call=True),
                ]
                t2 = prov.advance(turn=t1, ordered_results=results, deadline_s=15.0)
                assert t2.status == "completed" and t2.public_text == "DONE"
            finally:
                prov.close()


def test_wire_interactions_storage_gate_continuation_and_two_calls() -> None:
    f1 = _png((10, 140, 40))
    f2 = _png((30, 80, 210))

    # Must refuse store=True when allow_server_storage is False!
    prov_blocked = create_provider("interactions", api_key="dummy-offline-key-12345")
    try:
        with pytest.raises(ValueError, match="consent"):
            prov_blocked.start(
                goal="Test",
                jpeg_bytes=f1,
                profile=ProviderProfile(model="gemini-3.5-flash-lite", system_instruction="S", allow_server_storage=False),
                deadline_s=15.0,
            )
    finally:
        prov_blocked.close()

    # Valid stateful two-turn Interactions exchange
    seen_req: list[dict] = []

    def fake_send(_client, request, *_args, **_kwargs):
        p = json.loads(request.content)
        seen_req.append(p)
        if len(seen_req) == 1:
            assert p["store"] is True
            body = {
                "id": "int_1",
                "status": "requires_action",
                "steps": [{"type": "function_call", "id": "call_1", "name": "click", "arguments": {"x": 500, "y": 500}}],
            }
        else:
            assert p["previous_interaction_id"] == "int_1"
            block = p["input"][0]
            assert block["type"] == "function_result" and block["call_id"] == "call_1"
            assert block["result"][1]["mime_type"] == "image/png"
            assert block["result"][1]["data"] == base64.b64encode(f2).decode("ascii")
            body = {
                "id": "int_2",
                "status": "completed",
                "steps": [{"type": "model_output", "content": [{"type": "text", "text": "DONE"}]}],
            }
        return httpx2.Response(200, json=body, request=request)

    profile = ProviderProfile(model="gemini-3.5-flash-lite", system_instruction="S", allow_server_storage=True)
    with patch.object(httpx2.Client, "send", fake_send):
        prov = create_provider("interactions", api_key="dummy-offline-key-12345")
        try:
            t1 = prov.start(goal="Click", jpeg_bytes=f1, profile=profile, deadline_s=15.0)
            assert t1.status == "requires_action" and t1.opaque_cursor == "int_1"
            t2 = prov.advance(
                turn=t1,
                ordered_results=[
                    ProviderResult(ordinal=0, provider_id="call_1", name="click", status="verified", effect="verified", observed={"status": "clicked"}, post_jpeg=f2)
                ],
                deadline_s=15.0,
            )
            assert t2.status == "completed" and t2.public_text == "DONE"
        finally:
            prov.close()


def test_wire_vision_fallback_non_interleaved_parts() -> None:
    f1 = _png((10, 140, 40))
    f2 = _png((30, 80, 210))
    seen: list[dict] = []

    def fake_send(_client, request, *_args, **_kwargs):
        p = json.loads(request.content)
        seen.append(p)
        if len(seen) == 1:
            body = {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "role": "model",
                            "parts": [
                                {"functionCall": {"name": "click", "args": {"x": 100, "y": 100}}},
                                {"functionCall": {"name": "wait", "args": {"seconds": 1}}},
                            ],
                        },
                    }
                ]
            }
        else:
            # Verify ALL FunctionResponse parts come first, followed by 1 text label + 1 final image!
            parts = p["contents"][2]["parts"]
            assert "functionResponse" in parts[0] and "functionResponse" in parts[1]
            assert "text" in parts[2]
            assert "inlineData" in parts[3] or "inline_data" in parts[3]
            body = {"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [{"text": "OK"}]}}]}
        return httpx2.Response(200, json=body, request=request)

    profile = ProviderProfile(model="gemini-3.5-flash-lite", system_instruction="S")
    with patch.object(httpx2.Client, "send", fake_send):
        prov = create_provider("vision", api_key="dummy-offline-key-12345")
        try:
            t1 = prov.start(goal="Click then wait", jpeg_bytes=f1, profile=profile, deadline_s=15.0)
            assert len(t1.calls) == 2 and t1.calls[0].provider_id is None
            t2 = prov.advance(
                turn=t1,
                ordered_results=[
                    ProviderResult(ordinal=0, provider_id=None, name="click", status="verified", effect="verified", observed={"status": "clicked"}, post_jpeg=f2),
                    ProviderResult(ordinal=1, provider_id=None, name="wait", status="verified", effect="verified", observed={"status": "waited"}, post_jpeg=f2),
                ],
                deadline_s=15.0,
            )
            assert t2.status == "completed" and t2.public_text == "OK"
        finally:
            prov.close()
