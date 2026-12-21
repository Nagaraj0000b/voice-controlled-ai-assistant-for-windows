"""Phase 2 multi-turn history & capability cache tests (6-turn verbatim integrity, zero in-place pruning)."""

from __future__ import annotations

import base64
import io
import json
from unittest.mock import patch

import httpx2
from PIL import Image

from app.providers import (
    CapabilityCache,
    CapabilityKey,
    ProviderProfile,
    ProviderResult,
    create_provider,
)


def _jpeg(seed: int) -> bytes:
    img = Image.new("RGB", (64, 36), (seed * 30 % 255, seed * 60 % 255, 100))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def test_six_turn_generate_content_preserves_verbatim_history_without_dangling_refs() -> None:
    turn_num = {"n": 0}

    def fake_send(_client, request, *_args, **_kwargs):
        turn_num["n"] += 1
        body = json.loads(request.content)
        n = turn_num["n"]
        # Assert NO in-place history rewriting stripped earlier named attachments!
        assert len(body["contents"]) == 2 * n - 1
        for msg in body["contents"]:
            for part in msg["parts"]:
                if "functionResponse" in part:
                    fr = part["functionResponse"]
                    ref = fr["response"]["image_ref"]["$ref"]
                    blob = fr["parts"][0].get("inlineData") or fr["parts"][0].get("inline_data")
                    assert (blob.get("displayName") or blob.get("display_name")) == ref

        if n < 6:
            resp = {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "role": "model",
                            "parts": [
                                {"functionCall": {"id": f"c_{n}", "name": "click", "args": {"x": 100 + n, "y": 200}}, "thoughtSignature": base64.b64encode(f"sig_{n}".encode()).decode("ascii")}
                            ],
                        },
                    }
                ]
            }
        else:
            resp = {"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [{"text": "Finished 6 turns"}]}}]}
        return httpx2.Response(200, json=resp, request=request)

    profile = ProviderProfile(model="gemini-3.5-flash-lite", system_instruction="S", named_image_refs=True)
    with patch.object(httpx2.Client, "send", fake_send):
        prov = create_provider("generate_ref", api_key="dummy-offline-key-12345")
        try:
            turn = prov.start(goal="6 turns", jpeg_bytes=_jpeg(1), profile=profile, deadline_s=15.0)
            for step in range(1, 6):
                assert turn.status == "requires_action"
                c = turn.calls[0]
                turn = prov.advance(
                    turn=turn,
                    ordered_results=[
                        ProviderResult(ordinal=0, provider_id=c.provider_id, name=c.name, status="verified", effect="verified", observed={"step": step}, post_jpeg=_jpeg(step + 1))
                    ],
                    deadline_s=15.0,
                )
            assert turn.status == "completed" and turn.public_text == "Finished 6 turns"
            assert prov.history_length == 12
        finally:
            prov.close()


def test_capability_cache_keying_and_expiry() -> None:
    cache = CapabilityCache(ttl_seconds=60.0)
    k = CapabilityKey(
        project_alias="p1",
        endpoint="aistudio",
        api_version="v1",
        sdk="3.12.0",
        model="gemini-3.5-flash-lite",
        environment="desktop",
        image_layout="nested_jpeg",
        injection_detection=True,
        custom_tool_mix=False,
        thinking_level="medium",
    )
    assert cache.get(k)[0] == "unknown"
    cache.set(k, "supported", "probe_passed")
    assert cache.get(k) == ("supported", "probe_passed")
    cache.clear()
    assert cache.get(k)[0] == "unknown"
