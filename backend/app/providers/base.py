"""Abstract Gemini Computer Use provider contracts (Phase 2).

The desktop executor deals strictly with these normalized Python dataclasses and
never imports or mutates raw SDK objects across turns.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Literal

from ..outcomes import ProviderDiagnostic

ProviderStatus = Literal[
    "requires_action",
    "completed",
    "incomplete",
    "blocked",
    "failed",
    "budget_exceeded",
    "cancelled",
    "requires_continuation",
]


@dataclass(frozen=True)
class ProviderUsage:
    input_tokens: int | None = None
    cached_tokens: int | None = None
    output_tokens: int | None = None
    thinking_tokens: int | None = None

    @property
    def total_tokens(self) -> int:
        return (self.input_tokens or 0) + (self.output_tokens or 0) + (self.thinking_tokens or 0)


@dataclass(frozen=True)
class ProviderCall:
    """Single normalized tool call emitted by either Interactions or GenerateContent."""

    ordinal: int
    provider_id: str | None
    name: str
    args: dict[str, Any]
    safety_decision: dict[str, Any] | None = None


@dataclass(frozen=True)
class ProviderResult:
    """Single ordered execution outcome returned back to the provider."""

    ordinal: int
    provider_id: str | None
    name: str
    status: str
    effect: str
    observed: dict[str, Any]
    post_jpeg: bytes
    image_mime_type: str = "image/png"
    approved_for_this_call: bool = False
    evidence_id: str | None = None
    error_code: str | None = None


@dataclass
class ProviderTurn:
    """Normalized turn emitted by `Provider.start()` or `Provider.advance()`."""

    provider: str
    model: str
    opaque_cursor: str | None
    status: ProviderStatus
    calls: list[ProviderCall] = field(default_factory=list)
    public_text: str = ""
    finish_reason: str | None = None
    usage: ProviderUsage = field(default_factory=ProviderUsage)
    diagnostic: ProviderDiagnostic | None = None
    request_bytes: int | None = None
    duration_ms: float = 0.0

    @property
    def has_calls(self) -> bool:
        return bool(self.calls)

    @property
    def is_terminal(self) -> bool:
        return self.status in ("completed", "blocked", "failed", "budget_exceeded", "cancelled")


@dataclass(frozen=True)
class ProviderProfile:
    """Immutable per-run route configuration passed to a provider adapter."""

    model: str
    system_instruction: str
    thinking_level: str | None = "medium"
    temperature: float | None = 0.1
    environment: Literal["desktop", "browser"] = "desktop"
    enable_prompt_injection_detection: bool = True
    named_image_refs: bool = False
    allow_server_storage: bool = False
    media_resolution: Literal["low", "medium", "high"] | None = None
    custom_tools: tuple[dict[str, Any], ...] = ()


class ComputerUseProvider(ABC):
    """Protocol-agnostic interface implemented by Interactions, GenerateContent, and Vision adapters."""

    route_name: str = "base"
    api_version: str = "v1"

    @abstractmethod
    def start(
        self,
        *,
        goal: str,
        jpeg_bytes: bytes,
        profile: ProviderProfile,
        deadline_s: float,
        image_mime_type: str = "image/png",
    ) -> ProviderTurn:
        """Issue turn 1 with the initial goal and observation PNG/JPEG bytes."""

    @abstractmethod
    def advance(
        self,
        *,
        turn: ProviderTurn,
        ordered_results: list[ProviderResult],
        deadline_s: float,
    ) -> ProviderTurn:
        """Submit ordered results for the previous turn and return the next turn."""

    @abstractmethod
    def close(self) -> None:
        """Close the underlying SDK HTTP transport cleanly."""

    def __enter__(self) -> "ComputerUseProvider":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()
