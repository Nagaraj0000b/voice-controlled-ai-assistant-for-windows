"""Unit tests for the v1.14.0 high-thinking Deep Think worker (`deep_thinker.py`)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from google.genai import types

from app.deep_thinker import DEEP_THINK_MODEL, run_deep_think


class _FakeModels:
    def __init__(self, reply_text: str) -> None:
        self.reply_text = reply_text
        self.calls: list[dict[str, Any]] = []

    def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
        self.calls.append({"model": model, "contents": contents, "config": config})
        return SimpleNamespace(
            text=self.reply_text,
            candidates=[],
            usage_metadata=SimpleNamespace(
                prompt_token_count=120,
                cached_content_token_count=0,
                candidates_token_count=480,
                thoughts_token_count=900,
            ),
        )


class _FakeClient:
    def __init__(self, reply_text: str) -> None:
        self.models = _FakeModels(reply_text)


class _FakeController:
    def __init__(self, clip_text: str = "") -> None:
        self.clip_text = clip_text
        self.written: list[str] = []
        self.hotkeys: list[list[str]] = []

    def clipboard_action(self, args: Any) -> dict[str, Any]:
        if args.action == "read":
            return {"text": self.clip_text}
        if args.action == "write":
            self.written.append(args.text)
            return {"ok": True}
        return {}

    def keyboard_hotkey(self, args: Any) -> dict[str, Any]:
        self.hotkeys.append(list(args.keys))
        return {"ok": True}


def test_deep_think_uses_35_flash_lite_with_high_thinking() -> None:
    fake_client = _FakeClient("Detailed, well-structured prompt output.")
    res = run_deep_think(
        prompt="Write a thorough system prompt for a code reviewer.",
        memory_brief="User prefers concise bullet points.",
        client=fake_client,  # type: ignore[arg-type]
    )

    assert res["ok"] is True
    assert res["output"] == "Detailed, well-structured prompt output."
    assert res["model"] == DEEP_THINK_MODEL == "gemini-3.5-flash-lite"
    assert res["thinking_level"] == "high"
    assert res["pasted"] is False
    assert res["pressed_enter"] is False

    assert len(fake_client.models.calls) == 1
    call = fake_client.models.calls[0]
    assert call["model"] == "gemini-3.5-flash-lite"
    cfg = call["config"]
    assert cfg.thinking_config.thinking_level == types.ThinkingLevel.HIGH
    # Ensure deprecated sampling params are not passed on gemini-3.5-flash-lite
    assert getattr(cfg, "temperature", None) is None
    assert "User prefers concise bullet points." in str(cfg.system_instruction)


def test_deep_think_paste_into_active_app_without_pressing_enter_by_default() -> None:
    fake_client = _FakeClient("Long prompt ready to paste.")
    ctrl = _FakeController(clip_text="Existing clipboard notes")

    res = run_deep_think(
        prompt="Expand my clipboard notes into a full prompt.",
        include_clipboard=True,
        paste_into_active_app=True,
        controller=ctrl,
        client=fake_client,  # type: ignore[arg-type]
    )

    assert res["ok"] is True
    assert res["pasted"] is True
    assert res["pressed_enter"] is False
    assert ctrl.written == ["Long prompt ready to paste."]
    assert ctrl.hotkeys == [["ctrl", "v"]]
    # Clipboard content was included in prompt sent to Gemini
    sent_parts = fake_client.models.calls[0]["contents"][0].parts
    assert "Existing clipboard notes" in sent_parts[0].text


def test_deep_think_unpacks_five_tuple_capture_png_bytes() -> None:
    fake_client = _FakeClient("Analyzed screen.")
    png_bytes = b"\x89PNG\r\n\x1a\nfake-png-payload"

    class _FakeScreen:
        def capture_png_bytes(self, *, monitor_index: int = 1) -> tuple[bytes, object, int, int, float]:
            assert monitor_index == 1
            return (png_bytes, None, 1280, 720, 4.2)

    res = run_deep_think(
        prompt="Explain what is on my screen.",
        include_screen=True,
        screen_service=_FakeScreen(),
        client=fake_client,  # type: ignore[arg-type]
    )

    assert res["ok"] is True
    sent_parts = fake_client.models.calls[0]["contents"][0].parts
    assert len(sent_parts) == 2
    assert sent_parts[1].inline_data is not None
    assert sent_parts[1].inline_data.data == png_bytes
    assert sent_parts[1].inline_data.mime_type == "image/png"
