"""Zero-trust Pydantic v2 schemas for the v0.4 Computer-Use & Drawing Windows Pill Bridge."""

from __future__ import annotations

import re
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _reject_nul(value: str, label: str = "Value") -> str:
    if "\x00" in value:
        raise ValueError(f"{label} must not contain NUL bytes.")
    return value


# ---------------------------------------------------------------------------
# Auth & Voices
# ---------------------------------------------------------------------------


class EphemeralTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = Field(default="gemini-live-1", min_length=3, max_length=128)
    expire_minutes: int = Field(default=30, ge=1, le=60)
    new_session_expire_seconds: int = Field(default=120, ge=15, le=300)

    @model_validator(mode="after")
    def _clamp_new_session_window(self) -> "EphemeralTokenRequest":
        max_window = self.expire_minutes * 60
        if self.new_session_expire_seconds > max_window:
            self.new_session_expire_seconds = max_window
        return self


class EphemeralTokenResponse(BaseModel):
    token: str
    model: str
    expires_at: str
    api_version: str = "v1beta"


class VoicePreset(BaseModel):
    name: str
    label: str
    description: str = ""


class VoicesResponse(BaseModel):
    valid: bool
    voices: list[VoicePreset]
    source: Literal["api", "fallback"]
    message: str = ""


# ---------------------------------------------------------------------------
# Desktop & Monitor Metadata
# ---------------------------------------------------------------------------


class MonitorInfo(BaseModel):
    index: int = Field(ge=1)
    left: int
    top: int
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    is_primary: bool


class WindowInfo(BaseModel):
    hwnd: int
    title: str
    process_name: str
    pid: int
    is_active: bool
    is_minimized: bool
    is_maximized: bool
    left: int
    top: int
    width: int
    height: int
    executable_path: str = ""
    window_class: str = ""


# ---------------------------------------------------------------------------
# Daily-Driver Tool Parameter Schemas (Zero Trust)
# ---------------------------------------------------------------------------


# Explicitly allowlisted safe Windows / desktop app protocol URI schemes.
# Never use a denylist here: schemes like javascript:, file:, data:, ms-msdt:,
# search-ms:, shell:, mhtml:, and ms-appinstaller: remain strictly blocked.
SAFE_APP_URI_SCHEMES: frozenset[str] = frozenset(
    {
        "ms-windows-store",
        "ms-settings",
        "ms-clock",
        "ms-screenclip",
        "ms-photos",
        "ms-calculator",
        "ms-paint",
        "ms-availablenetworks",
        "ms-actioncenter",
        "ms-gamingoverlay",
        "windowsdefender",
        "spotify",
        "xbox",
        "whatsapp",
        "discord",
        "slack",
        "steam",
        "mailto",
    }
)

_URI_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):(.*)$")
_BARE_HOST_PORT_RE = re.compile(
    r"^(localhost|(?:\d{1,3}\.){3}\d{1,3}|[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+):(\d{1,5})(?:[/?#].*)?$",
    re.IGNORECASE,
)
_WINDOWS_DRIVE_PATH_RE = re.compile(r"^[a-zA-Z]:[\\/]")
_DISALLOWED_URI_CHARS = frozenset("\r\n\t\x00\"'`;|<>")


def is_safe_app_uri(raw: str) -> bool:
    """Return True iff `raw` is a clean, allowlisted Windows desktop app protocol URI.

    Parameters
    ----------
    raw:
        Candidate URI string (for example ``ms-windows-store:`` or ``ms-settings:display``).

    Returns
    -------
    bool
        ``True`` when the scheme is in ``SAFE_APP_URI_SCHEMES`` and the string
        contains no whitespace, control characters, or shell metacharacters.
    """
    cleaned = raw.strip()
    if not cleaned:
        return False
    if any(ch in _DISALLOWED_URI_CHARS or ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return False
    if "&&" in cleaned or "||" in cleaned:
        return False
    match = _URI_SCHEME_RE.match(cleaned)
    if not match:
        return False
    return match.group(1).lower() in SAFE_APP_URI_SCHEMES


def _validate_http_url(raw: str, *, allow_safe_app_uri: bool = True) -> str:
    """Validate and normalize an HTTP(S) URL, bare domain, host:port, or safe app URI.

    Strategy
    --------
    - Rejects control characters, whitespace, quotes, backticks, pipes, redirects,
      semicolons, and shell chaining operators (`&&`, `||`) while permitting valid
      RFC 3986 single-ampersand (`&`) query-parameter separators.
    - Permits explicitly allowlisted Windows app protocol URIs (e.g.
      ``ms-windows-store:``, ``ms-settings:display``) when ``allow_safe_app_uri=True``.
    - Normalizes bare ``localhost:<port>`` / IPv4 ``<ip>:<port>`` to ``http://`` and
      bare domains (``example.com``) to ``https://``.

    Parameters
    ----------
    raw:
        Untrusted URL or domain string from a tool call.
    allow_safe_app_uri:
        When ``True``, allow schemes in ``SAFE_APP_URI_SCHEMES``.

    Returns
    -------
    str
        Normalized, validated URL or allowlisted app protocol URI.

    Raises
    ------
    ValueError
        If the string is empty, contains disallowed characters, uses an unapproved
        URI scheme, or lacks a valid hostname/port.
    """
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("URL cannot be empty.")
    if any(ch in _DISALLOWED_URI_CHARS or ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("URL contains disallowed characters or whitespace.")
    if "&&" in cleaned or "||" in cleaned:
        raise ValueError("URL contains disallowed shell chaining operators.")

    if allow_safe_app_uri and is_safe_app_uri(cleaned):
        return cleaned

    if "://" not in cleaned:
        host_port = _BARE_HOST_PORT_RE.match(cleaned)
        if host_port:
            host = host_port.group(1).lower()
            port = int(host_port.group(2))
            if not (1 <= port <= 65535):
                raise ValueError(f"Invalid port number in URL '{raw}'.")
            scheme = "http" if host == "localhost" or host[0].isdigit() else "https"
            cleaned = f"{scheme}://{cleaned}"
        elif ":" in cleaned:
            raise ValueError(
                "Unsupported URI scheme. Only http://, https://, or allowlisted Windows app URIs "
                "(e.g. ms-windows-store:, ms-settings:) are allowed."
            )
        else:
            host_only = cleaned.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].lower()
            scheme = "http" if host_only == "localhost" else "https"
            cleaned = f"{scheme}://{cleaned}"

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError(
            f"Unsupported URL scheme '{parsed.scheme}'. Only http://, https://, or allowlisted "
            "Windows app URIs are allowed."
        )
    hostname = (parsed.hostname or "").lower()
    if not parsed.netloc or ("." not in hostname and ":" not in hostname and hostname != "localhost"):
        raise ValueError(f"Invalid hostname in URL '{raw}'.")
    try:
        port_val = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in URL '{raw}'.") from exc
    if port_val is not None and not (1 <= port_val <= 65535):
        raise ValueError(f"Port out of range in URL '{raw}'.")
    return cleaned


class ListWindowsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filter_query: str | None = Field(default=None, max_length=120)
    max_results: int = Field(default=25, ge=1, le=50)


class FocusWindowArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hwnd: int | None = None
    title_or_process: str | None = Field(default=None, min_length=1, max_length=200)


class ManageWindowArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal[
        "minimize",
        "maximize",
        "restore",
        "center",
        "snap_left",
        "snap_right",
        "snap_top_left",
        "snap_top_right",
        "snap_bottom_left",
        "snap_bottom_right",
        "minimize_others",
        "move_resize",
        "always_on_top",
    ]
    hwnd: int | None = None
    title_or_process: str | None = Field(default=None, max_length=200)
    monitor_index: int = Field(default=1, ge=1, le=16)
    x: int | None = Field(default=None, ge=0, le=1000)
    y: int | None = Field(default=None, ge=0, le=1000)
    width: int | None = Field(default=None, ge=50, le=1000)
    height: int | None = Field(default=None, ge=50, le=1000)
    topmost: bool | None = None


class CloseWindowArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hwnd: int | None = None
    title_or_process: str | None = Field(default=None, min_length=1, max_length=200)


class OpenUrlArgs(BaseModel):
    """Open any website in a specific Windows browser (`edge`, `chrome`, `brave`, `firefox`, or `default`)."""

    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=2, max_length=2048)
    browser: Literal["default", "edge", "chrome", "brave", "firefox"] = "default"
    same_tab: bool = False
    new_window: bool = False
    incognito: bool = False

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str) -> str:
        return _validate_http_url(value)


class WebSearchArgs(BaseModel):
    """Search Google, YouTube, GitHub, Maps, or Perplexity directly in a chosen browser (new tab or same_tab)."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=500)
    engine: Literal["google", "youtube", "github", "maps", "perplexity"] = "google"
    browser: Literal["default", "edge", "chrome", "brave", "firefox"] = "default"
    same_tab: bool = False


class LaunchAppArgs(BaseModel):
    """Launch a Windows app by name/alias with optional clean arguments."""

    model_config = ConfigDict(extra="forbid")

    target: str = Field(min_length=1, max_length=1024)
    args: list[str] | None = Field(default=None, max_length=10)
    wait_for_window: bool = Field(default=True)

    @field_validator("target")
    @classmethod
    def validate_target(cls, value: str) -> str:
        """Validate a desktop app name, executable path, HTTP(S) URL, or safe Windows app URI.

        Parameters
        ----------
        value:
            Raw target string supplied by the model or caller.

        Returns
        -------
        str
            Stripped, validated launch target.

        Raises
        ------
        ValueError
            If the target is empty, contains shell metacharacters, or uses an unapproved URI scheme.
        """
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Target cannot be empty.")
        forbidden = set(";&|`$<>\"'\n\r\x00")
        if ":" in cleaned:
            if _WINDOWS_DRIVE_PATH_RE.match(cleaned):
                if any(ch in forbidden or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
                    raise ValueError("Target path contains disallowed shell metacharacters.")
                return cleaned
            return _validate_http_url(cleaned, allow_safe_app_uri=True)
        if any(ch in forbidden or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise ValueError("Target contains disallowed shell metacharacters.")
        return cleaned

    @field_validator("args")
    @classmethod
    def validate_args(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        cleaned: list[str] = []
        for raw in values:
            item = str(raw)
            if len(item) > 512:
                raise ValueError("Individual launch argument exceeds 512 characters.")
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in item):
                raise ValueError("Launch argument contains disallowed control characters.")
            cleaned.append(item)
        return cleaned


class InspectUiArgs(BaseModel):
    """Inspect interactive controls across active window, Windows Taskbar, Desktop, or all."""

    model_config = ConfigDict(extra="forbid")

    scope: Literal["active_window", "taskbar", "desktop", "all"] = "all"
    title_or_process: str | None = Field(default=None, max_length=200)
    filter_query: str | None = Field(default=None, max_length=120)
    max_elements: int = Field(default=45, ge=5, le=90)


class ClickUiElementArgs(BaseModel):
    """Find and invoke/click a button, tab, taskbar icon, tray item, link, or input by label."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    scope: Literal["active_window", "taskbar", "desktop", "all"] = "all"
    control_type: str | None = Field(default=None, max_length=32)
    title_or_process: str | None = Field(default=None, max_length=200)
    prefer_invoke: bool = Field(default=True)


class GetCursorInfoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ComputerUseArgs(BaseModel):
    """Run the autonomous Gemini Computer Use agent on the active desktop/browser."""

    model_config = ConfigDict(extra="forbid")

    goal: str = Field(min_length=2, max_length=1200)
    max_steps: int = Field(default=14, ge=1, le=25)
    monitor_index: int = Field(default=1, ge=1, le=16)
    model: str | None = Field(default=None, max_length=120)
    provider: Literal["generate", "generate_ref", "interactions", "vision"] | None = None
    allow_server_storage: bool = Field(default=False)
    task_id: str | None = Field(default=None, max_length=64)
    resume: bool = Field(default=False)
    speed_mode: Literal["turbo", "balanced", "precise"] = "turbo"
    action_speed: Literal["deliberate", "balanced", "fast"] | None = None
    capture_scope: Literal["auto", "window", "monitor"] = "auto"


class DrawInCanvasArgs(BaseModel):
    """Draw any subject into MS Paint, the active canvas app, or Agent Canvas via AI vector planning."""

    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=2, max_length=240)
    mode: Literal["auto", "strokes", "render_paste"] = "auto"
    target: Literal["paint", "active_canvas", "agent_canvas"] = "paint"
    monitor_index: int = Field(default=1, ge=1, le=16)
    width_px: int = Field(default=960, ge=256, le=1600)
    height_px: int = Field(default=640, ge=256, le=1200)
    speed_px_s: int = Field(default=1200, ge=300, le=2000)
    dry_run: bool = False


class BrowserTaskArgs(BaseModel):
    """Run a web task in the independent browser, or an explicitly requested visible tab."""

    model_config = ConfigDict(extra="forbid")

    goal: str = Field(min_length=2, max_length=1000)
    url: str | None = Field(default=None, max_length=2048)
    use_visible_browser: bool = False
    browser: Literal["default", "edge", "chrome", "brave", "firefox"] = "default"
    same_tab: bool = False
    max_turns: int = Field(default=8, ge=1, le=15)

    @field_validator("url")
    @classmethod
    def check_optional_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return _validate_http_url(value, allow_safe_app_uri=False)


class MemoryManageArgs(BaseModel):
    """Save, search, list, or forget persistent local user preferences, workspace facts, or learned procedures."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["save", "search", "forget", "list"]
    category: Literal["user_preference", "workspace_fact", "app_card", "procedure", "failure_note"] = "workspace_fact"
    key: str | None = Field(default=None, max_length=120)
    title: str | None = Field(default=None, max_length=140)
    content: str | None = Field(default=None, max_length=2000)
    query: str | None = Field(default=None, max_length=240)
    app_process: str | None = Field(default=None, max_length=96)


class InspectAppCapabilitiesArgs(BaseModel):
    """Reverse-engineer the active or named Windows app's UIA tree, shortcuts, and stack into an App Card."""

    model_config = ConfigDict(extra="forbid")

    title_or_process: str | None = Field(default=None, max_length=200)
    deep: bool = False
    save_to_memory: bool = True


class UiaSetValueArgs(BaseModel):
    """Set text directly on a native Windows input/combobox via UI Automation ValuePattern (<15ms)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    value: str = Field(max_length=2000)
    automation_id: str | None = Field(default=None, max_length=96)
    scope: Literal["active_window", "taskbar", "desktop", "all"] = "active_window"
    title_or_process: str | None = Field(default=None, max_length=200)
    press_enter: bool = False

    @field_validator("value")
    @classmethod
    def _check_value(cls, v: str) -> str:
        return _reject_nul(v, "Value")


class SetOverlayThemeArgs(BaseModel):
    """Customize on-screen overlay background, text, and accent colors (WCAG AA contrast enforced)."""

    model_config = ConfigDict(extra="forbid")

    bg_color: str | None = Field(default=None, max_length=24)
    text_color: str | None = Field(default=None, max_length=24)
    accent_color: str | None = Field(default=None, max_length=24)
    persist: bool = True


class OpenWindowsSettingArgs(BaseModel):
    """Open an allowlisted Windows 11 Settings page instantly via `ms-settings:*` URI (<80ms)."""

    model_config = ConfigDict(extra="forbid")

    page: Literal[
        "home",
        "display",
        "sound",
        "bluetooth",
        "wifi",
        "network",
        "ethernet",
        "apps",
        "defaultapps",
        "startup",
        "privacy",
        "camera",
        "microphone",
        "update",
        "personalization",
        "colors",
        "themes",
        "taskbar",
        "battery",
        "power",
        "storage",
        "multitasking",
        "notifications",
        "about",
        "accessibility",
        "datetime",
        "mouse",
        "keyboard",
        "clipboard",
    ] = "home"


class QuickReadScreenArgs(BaseModel):
    """Read or summarize the active screen, clipboard, or a local text file in one fast shot."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["active_window", "screen", "clipboard", "file"] = "active_window"
    question: str = Field(
        default="Summarize the key information and any actionable text or code visible.",
        max_length=600,
    )
    path: str | None = Field(default=None, max_length=512)
    monitor_index: int = Field(default=1, ge=1, le=16)


class DeepThinkArgs(BaseModel):
    """Run a high-thinking task on gemini-3.5-flash-lite for long prompts, writing, code, or deep analysis."""

    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(..., min_length=1, max_length=12000)
    context: str = Field(default="", max_length=16000)
    include_screen: bool = Field(default=False)
    include_clipboard: bool = Field(default=False)
    paste_into_active_app: bool = Field(default=False)
    press_enter: bool = Field(default=False)
    monitor_index: int = Field(default=1, ge=1, le=16)


class OrganizeWindowsArgs(BaseModel):
    """Deterministically organize visible windows in one fast call with zero screenshots."""

    model_config = ConfigDict(extra="forbid")

    layout: Literal["side_by_side", "focus_main", "minimize_others"] = "side_by_side"
    monitor_index: int = Field(default=1, ge=1, le=16)


class AgentStatusArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentStopArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentSteerArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instruction: str = Field(min_length=1, max_length=1200)


class StoreCredentialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key: str = Field(min_length=8, max_length=256)
    remember: bool = Field(default=False)

    @field_validator("api_key")
    @classmethod
    def _validate_api_key(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 8:
            raise ValueError("API key must be at least 8 characters.")
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise ValueError("API key must not contain whitespace or control characters.")
        return cleaned


class DrawOnScreenArgs(BaseModel):
    """Draw crisp, scalable boxes, text banners, circles, ellipses, arrows, lines, freehand, or labels over screen & taskbar."""

    model_config = ConfigDict(extra="forbid")

    action: Literal[
        "text_box",
        "label",
        "highlight_box",
        "rectangle",
        "circle",
        "ellipse",
        "arrow",
        "line",
        "freehand",
        "clear",
        "erase",
        "batch",
    ]
    shape_id: str | None = Field(default=None, max_length=64)
    items: list[dict[str, Any]] | None = Field(default=None, max_length=12)
    x: int | None = Field(default=None, ge=0, le=1000)
    y: int | None = Field(default=None, ge=0, le=1000)
    x2: int | None = Field(default=None, ge=0, le=1000)
    y2: int | None = Field(default=None, ge=0, le=1000)
    radius: int = Field(default=48, ge=8, le=450)
    points: list[list[int]] | None = Field(default=None, max_length=120)
    label: str = Field(default="", max_length=400)
    color: str = Field(default="emerald", max_length=24)
    bg_color: str | None = Field(default=None, max_length=24)
    text_color: str | None = Field(default=None, max_length=24)
    font_size: int | None = Field(default=None, ge=14, le=240)
    auto_fit: bool = Field(default=True)
    thickness: int = Field(default=4, ge=1, le=28)
    filled: bool = Field(default=False)
    fill_opacity: float = Field(default=0.25, ge=0.0, le=1.0, allow_inf_nan=False)
    bold: bool = Field(default=True)
    duration_seconds: float = Field(default=10.0, ge=0.0, le=120.0, allow_inf_nan=False)
    monitor_index: int = Field(default=1, ge=1, le=16)

    @field_validator("points")
    @classmethod
    def _validate_points(cls, pts: list[list[int]] | None) -> list[list[int]] | None:
        if pts is None:
            return None
        for pt in pts:
            if len(pt) != 2 or not (0 <= pt[0] <= 1000 and 0 <= pt[1] <= 1000):
                raise ValueError("Each freehand point must be a [x, y] pair within 0..1000.")
        return pts


class CaptureScreenArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    monitor_index: int = Field(default=1, ge=1, le=16)
    max_width: int = Field(default=1024, ge=640, le=1600)


class MouseClickArgs(BaseModel):
    """Click at normalized `(x, y)` OR directly at the live hovered cursor when `at_cursor=True` or x/y omitted."""

    model_config = ConfigDict(extra="forbid")

    x: int | None = Field(default=None, ge=0, le=1000)
    y: int | None = Field(default=None, ge=0, le=1000)
    at_cursor: bool = False
    button: Literal["left", "right", "middle"] = "left"
    clicks: int = Field(default=1, ge=1, le=3)
    monitor_index: int = Field(default=1, ge=1, le=16)


class MouseMoveDragArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x1: int = Field(ge=0, le=1000)
    y1: int = Field(ge=0, le=1000)
    x2: int | None = Field(default=None, ge=0, le=1000)
    y2: int | None = Field(default=None, ge=0, le=1000)
    drag: bool = False
    monitor_index: int = Field(default=1, ge=1, le=16)


class MouseScrollArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    delta_y: int = Field(default=0, ge=-30, le=30)
    delta_x: int = Field(default=0, ge=-30, le=30)
    x: int | None = Field(default=None, ge=0, le=1000)
    y: int | None = Field(default=None, ge=0, le=1000)
    monitor_index: int = Field(default=1, ge=1, le=16)


class KeyboardTypeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=2000)
    press_enter: bool = False
    clear_first: bool = False
    use_clipboard_paste: bool = True
    target_window: str | None = Field(default=None, max_length=200)

    @field_validator("text")
    @classmethod
    def _check_text(cls, v: str) -> str:
        return _reject_nul(v, "Text")


class CalculatorComputeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expression: str = Field(min_length=3, max_length=60)

    @field_validator("expression")
    @classmethod
    def validate_expression(cls, value: str) -> str:
        clean = value.strip().replace("×", "*").replace("÷", "/").replace("−", "-")
        if not re.fullmatch(r"\d{1,12}(?:\.\d{1,8})?\s*[+*/-]\s*\d{1,12}(?:\.\d{1,8})?", clean):
            raise ValueError("Use two nonnegative decimal operands and one arithmetic operator (+, -, *, /).")
        return clean


class KeyboardHotkeyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keys: list[str] = Field(min_length=1, max_length=5)

    @field_validator("keys")
    @classmethod
    def normalize_keys(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for key in values:
            token = key.strip().lower()
            if not token or len(token) > 24:
                raise ValueError(f"Invalid key token: '{key}'")
            cleaned.append(token)
        return cleaned


class MediaControlArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal[
        "play_pause",
        "next_track",
        "prev_track",
        "volume_up",
        "volume_down",
        "volume_mute",
        "set_volume",
    ]
    volume_percent: int | None = Field(default=None, ge=0, le=100)


class ClipboardActionArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["read", "write"]
    text: str | None = Field(default=None, max_length=20000)


class FileActionArgs(BaseModel):
    """Open user folders, search files in user directories, or open a specific file."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["open_folder", "search_files", "open_file"]
    path_or_alias: str = Field(default="downloads", min_length=1, max_length=512)
    query: str | None = Field(default=None, max_length=120)

    @field_validator("path_or_alias")
    @classmethod
    def _check_path(cls, v: str) -> str:
        return _reject_nul(v, "path_or_alias")


class GetSystemInfoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunCommandArgs(BaseModel):
    """Run a PowerShell command (Protected destructive action — requires hands-free voice confirmation in Tiered mode)."""

    model_config = ConfigDict(extra="forbid")

    command: str = Field(min_length=1, max_length=1000)
    timeout_seconds: int = Field(default=10, ge=1, le=30)

    @field_validator("command")
    @classmethod
    def _check_command(cls, v: str) -> str:
        return _reject_nul(v, "Command")


class SystemPowerArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["lock_screen", "sleep"]


# ---------------------------------------------------------------------------
# Instant Real-Browser Companion Extension Tool Schemas (v1.1.0)
# ---------------------------------------------------------------------------


class BrowserTabsArgs(BaseModel):
    """Arguments for listing, switching, or closing real browser tabs via MV3 companion."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["list", "switch", "close"] = "list"
    tab_id: int | None = Field(default=None, ge=1)
    query: str | None = Field(default=None, max_length=200)


class BrowserReadPageArgs(BaseModel):
    """Arguments for reading a compact interactive DOM map of a real browser tab."""

    model_config = ConfigDict(extra="forbid")

    tab_id: int | None = Field(default=None, ge=1)
    max_elements: int = Field(default=60, ge=5, le=120)


class BrowserActArgs(BaseModel):
    """Arguments for instant (<100 ms) click, type, or same-tab search in a real browser tab."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["click", "type", "search"]
    tab_id: int | None = Field(default=None, ge=1)
    ref: str | None = Field(default=None, max_length=32)
    target: str | None = Field(default=None, max_length=200)
    selector: str | None = Field(default=None, max_length=200)
    text: str | None = Field(default=None, max_length=2000)
    press_enter: bool = False
    clear_first: bool = True


class RoutineManageArgs(BaseModel):
    """Arguments for managing or executing Deterministic & Parameterized One-Voice Routines."""

    model_config = ConfigDict(extra="forbid")

    action: Literal[
        "list",
        "run",
        "save",
        "delete",
        "save_last_process",
        "start_recording",
        "stop_recording",
        "recording_status",
        "cancel_recording",
    ]
    name: str | None = Field(default=None, max_length=120)
    id: str | None = Field(default=None, max_length=64)
    trigger_phrases: list[str] = Field(default_factory=list, max_length=12)
    steps: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    parameters: list[dict[str, Any]] = Field(default_factory=list, max_length=12)
    params: dict[str, str] = Field(default_factory=dict)
    icon: Literal["paint", "browser", "scan", "layout", "settings", "zap"] = "zap"


class TeachTaskArgs(BaseModel):
    """Zero-trust arguments for Teach-by-Demonstration task recording (v1.10.0)."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["start", "stop", "status", "cancel", "narrate"]
    task_name: str | None = Field(default=None, max_length=80)
    narration: str | None = Field(default=None, max_length=320)
    trigger_phrases: list[str] = Field(default_factory=list, max_length=10)
    auto_parameterize: bool = True


class RecordCorrectionArgs(BaseModel):
    """Zero-trust arguments for capturing a user's verbal correction into pinned rules & preferences."""

    model_config = ConfigDict(extra="forbid")

    mistake: str = Field(min_length=2, max_length=240)
    correct_behavior: str = Field(min_length=2, max_length=320)
    app_process: str | None = Field(default=None, max_length=96)
    domain: str | None = Field(default=None, max_length=120)
    preferred_browser: Literal["default", "edge", "chrome", "brave", "firefox"] | None = None
    save_as_preference: bool = True


class AppManageArgs(BaseModel):
    """Zero-trust arguments for Teach-by-Demonstration app binding and installed-app search (v1.10.0)."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["bind_window", "bind_installed", "search_installed", "rescan_installed", "list", "delete"]
    canonical_name: str | None = Field(default=None, max_length=120)
    aliases: list[str] = Field(default_factory=list, max_length=12)
    hwnd: int | None = None
    title_or_process: str | None = Field(default=None, max_length=200)
    query: str | None = Field(default=None, max_length=200)
    launch_target: str | None = Field(default=None, max_length=1024)
    launch_kind: Literal["executable", "shortcut", "aumid", "app_uri"] | None = None
    window_title_hint: str | None = Field(default=None, max_length=160)
    id_or_alias: str | None = Field(default=None, max_length=120)
    from_cursor: bool = False
    replace_aliases: bool = False


# ---------------------------------------------------------------------------
# WebSocket Control Protocol Envelopes
# ---------------------------------------------------------------------------


class ScreenStreamConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    monitor_index: int = Field(default=1, ge=1, le=16)
    fps: float = Field(default=1.0, ge=0.2, le=4.0, allow_inf_nan=False)
    max_width: int = Field(default=960, ge=512, le=1280)
    jpeg_quality: int = Field(default=62, ge=40, le=90)
    skip_if_unchanged: bool = Field(default=True)
    adaptive_fps: bool = Field(default=True)


class ToolExecutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1, max_length=128)
    tool_name: str = Field(min_length=1, max_length=64)
    args: dict[str, Any] = Field(default_factory=dict)
    live_call_id: str | None = Field(default=None, max_length=128)
    # Prefer opaque backend credential handle (`cred_...`); loopback `api_key` kept for transition
    credential_id: str | None = Field(default=None, max_length=128)
    api_key: str | None = Field(default=None, max_length=256)
    safety_mode: Literal["tiered", "auto", "confirm_all"] = "auto"


class ToolExecutionResult(BaseModel):
    request_id: str
    tool_name: str
    ok: bool
    execution_ms: float
    data: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    image_base64: str | None = None


DESTRUCTIVE_HOTKEY_SETS: tuple[frozenset[str], ...] = (
    frozenset({"win", "l"}),
    frozenset({"ctrl", "shift", "delete"}),
    frozenset({"ctrl", "alt", "delete"}),
)

_DESTRUCTIVE_KEY_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "control_l": "ctrl",
    "control_r": "ctrl",
    "windows": "win",
    "lwin": "win",
    "rwin": "win",
    "meta": "win",
    "super": "win",
    "menu": "alt",
    "alt_l": "alt",
    "alt_r": "alt",
    "del": "delete",
}


def is_destructive_tool(tool_name: str, args: dict[str, Any]) -> bool:
    """Classify whether a tool call requires user confirmation under Tiered Safety."""
    if tool_name in {"system_power", "run_command"}:
        return True
    if tool_name == "keyboard_hotkey":
        raw_keys = args.get("keys")
        if isinstance(raw_keys, list):
            normalized = frozenset(
                _DESTRUCTIVE_KEY_ALIASES.get(str(k).strip().lower(), str(k).strip().lower())
                for k in raw_keys
            )
            return any(danger.issubset(normalized) for danger in DESTRUCTIVE_HOTKEY_SETS)
    return False
