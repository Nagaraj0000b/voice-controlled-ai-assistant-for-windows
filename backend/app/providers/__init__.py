"""Unified provider adapter registry (Phase 2)."""

from __future__ import annotations

import os
from typing import Literal

from google import genai

from .base import (
    ComputerUseProvider,
    ProviderCall,
    ProviderProfile,
    ProviderResult,
    ProviderStatus,
    ProviderTurn,
    ProviderUsage,
)
from .capabilities import CapabilityCache, CapabilityKey, DEFAULT_CAPABILITY_CACHE
from .generate_cu import GenerateContentComputerUseProvider
from .interactions_cu import InteractionsComputerUseProvider
from .retry import DEFAULT_COOLDOWNS, ProviderCallFailed, QuotaCooldownRegistry, call_with_bounded_retry
from .vision_tools import VisionToolsProvider

RouteKind = Literal["generate", "generate_ref", "interactions", "vision"]


def default_provider_route() -> RouteKind:
    raw = os.environ.get("CU_PROVIDER", "generate").strip().lower()
    if raw in ("generate", "generate_ref", "interactions", "vision"):
        return raw  # type: ignore[return-value]
    return "generate"


def create_provider(
    route: RouteKind,
    *,
    api_key: str,
    client: genai.Client | None = None,
) -> ComputerUseProvider:
    """Instantiate one isolated provider adapter for a single run."""
    if route == "interactions":
        return InteractionsComputerUseProvider(api_key=api_key, client=client)
    if route == "generate_ref":
        return GenerateContentComputerUseProvider(api_key=api_key, named_refs=True, client=client)
    if route == "vision":
        return VisionToolsProvider(api_key=api_key, client=client)
    return GenerateContentComputerUseProvider(api_key=api_key, named_refs=False, client=client)


__all__ = [
    "CapabilityCache",
    "CapabilityKey",
    "ComputerUseProvider",
    "DEFAULT_CAPABILITY_CACHE",
    "DEFAULT_COOLDOWNS",
    "GenerateContentComputerUseProvider",
    "InteractionsComputerUseProvider",
    "ProviderCall",
    "ProviderCallFailed",
    "ProviderProfile",
    "ProviderResult",
    "ProviderStatus",
    "ProviderTurn",
    "ProviderUsage",
    "QuotaCooldownRegistry",
    "RouteKind",
    "VisionToolsProvider",
    "call_with_bounded_retry",
    "create_provider",
    "default_provider_route",
]
