"""Unit tests for hardened schemas.py Zero-Trust validators and alias classification (v1.17.32)."""

from __future__ import annotations

from pydantic import ValidationError
import pytest

from app.schemas import (
    BrowserTaskArgs,
    DrawOnScreenArgs,
    EphemeralTokenRequest,
    FileActionArgs,
    KeyboardTypeArgs,
    LaunchAppArgs,
    OpenUrlArgs,
    RunCommandArgs,
    ScreenStreamConfig,
    StoreCredentialRequest,
    UiaSetValueArgs,
    is_destructive_tool,
)


def test_schemas_zero_trust_url_arg_nul_and_float_guards() -> None:
    # BrowserTaskArgs.url enforces http/https only (blocks javascript:/file:/chrome:)
    assert BrowserTaskArgs(goal="check site", url="example.com/app").url == "https://example.com/app"
    for bad_url in ("javascript:alert(1)", "file:///C:/Windows/win.ini", "chrome://settings", "ms-settings:display"):
        with pytest.raises(ValidationError):
            BrowserTaskArgs(goal="check site", url=bad_url)

    # IPv6 loopback URL is accepted cleanly
    assert OpenUrlArgs(url="http://[::1]:8765/api/health").url == "http://[::1]:8765/api/health"

    # LaunchAppArgs.args rejects control chars and oversized args
    assert LaunchAppArgs(target="notepad", args=["--new-window"]).args == ["--new-window"]
    with pytest.raises(ValidationError):
        LaunchAppArgs(target="notepad", args=["bad\x00arg"])
    with pytest.raises(ValidationError):
        LaunchAppArgs(target="notepad", args=["a" * 600])

    # NUL byte & control-char rejections
    with pytest.raises(ValidationError):
        KeyboardTypeArgs(text="hello\x00world")
    with pytest.raises(ValidationError):
        UiaSetValueArgs(name="Search", value="bad\x00val")
    with pytest.raises(ValidationError):
        RunCommandArgs(command="dir\x00whoami")
    with pytest.raises(ValidationError):
        FileActionArgs(action="open_file", path_or_alias="a\x00b.txt")
    with pytest.raises(ValidationError):
        StoreCredentialRequest(api_key="AIzaSyKey\r\nInject: 1")

    # DrawOnScreenArgs validates freehand points & rejects NaN/Inf
    with pytest.raises(ValidationError):
        DrawOnScreenArgs(action="freehand", points=[[10, 20, 30]])
    with pytest.raises(ValidationError):
        DrawOnScreenArgs(action="freehand", points=[[-5, 20]])
    with pytest.raises(ValidationError):
        ScreenStreamConfig(fps=float("nan"))

    # EphemeralTokenRequest clamps new_session_expire_seconds <= expire_minutes * 60
    req = EphemeralTokenRequest(expire_minutes=1, new_session_expire_seconds=120)
    assert req.new_session_expire_seconds == 60


def test_is_destructive_tool_normalizes_hotkey_aliases() -> None:
    assert is_destructive_tool("keyboard_hotkey", {"keys": ["windows", "L"]}) is True
    assert is_destructive_tool("keyboard_hotkey", {"keys": ["Control_L", "Alt_L", "del"]}) is True
    assert is_destructive_tool("keyboard_hotkey", {"keys": ["super", "l"]}) is True
    assert is_destructive_tool("keyboard_hotkey", {"keys": ["ctrl", "c"]}) is False
