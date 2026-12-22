"""Unified provider adapter registry (Phase 2)."""

from __future__ import annotations

import hashlib
import os
import threading
from typing import Literal

from google import genai
from google.genai import types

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

_MAX_POOLED_CLIENTS = 4
_CLIENT_POOL_LOCK = threading.Lock()
_CLIENT_POOL: dict[tuple[str, str], genai.Client] = {}


def get_pooled_genai_client(api_key: str, api_version: str = "v1") -> genai.Client:
    """Return a warm pooled `genai.Client` keyed by `(sha256(api_key)[:16], api_version)`.

    Strategy:
        Reuses the underlying `httpx2` connection pool across runs and 10-turn history
        rollovers to eliminate ~120-250 ms cold TCP+TLS handshakes. Bounds pool size
        to 4 entries (FIFO eviction) so rotated keys never leak unbounded clients.
    """
    key_digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]
    pool_key = (key_digest, api_version)
    with _CLIENT_POOL_LOCK:
        existing = _CLIENT_POOL.get(pool_key)
        if existing is not None:
            return existing
        while len(_CLIENT_POOL) >= _MAX_POOLED_CLIENTS:
            oldest_key = next(iter(_CLIENT_POOL))
            old_client = _CLIENT_POOL.pop(oldest_key)
            try:
                old_client.close()
            except Exception:
                pass
        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                api_version=api_version,
                timeout=45000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        _CLIENT_POOL[pool_key] = client
        return client


def clear_pooled_clients() -> None:
    """Close and evict all pooled `genai.Client` instances (useful for tests/shutdown)."""
    with _CLIENT_POOL_LOCK:
        clients = list(_CLIENT_POOL.values())
        _CLIENT_POOL.clear()
    for cli in clients:
        try:
            cli.close()
        except Exception:
            pass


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
    """Instantiate one isolated provider adapter sharing a warm TLS pool when `client` is omitted."""
    if client is not None:
        resolved_client: genai.Client | None = client
    elif type(genai.Client).__module__.startswith("unittest.mock"):
        # Allow unit tests patching `genai.Client` to receive a fresh mock per call.
        resolved_client = None
    else:
        resolved_client = get_pooled_genai_client(api_key, api_version="v1")
    if route == "interactions":
        return InteractionsComputerUseProvider(api_key=api_key, client=resolved_client)
    if route == "generate_ref":
        return GenerateContentComputerUseProvider(api_key=api_key, named_refs=True, client=resolved_client)
    if route == "vision":
        return VisionToolsProvider(api_key=api_key, client=resolved_client)
    return GenerateContentComputerUseProvider(api_key=api_key, named_refs=False, client=resolved_client)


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
    "clear_pooled_clients",
    "create_provider",
    "default_provider_route",
    "get_pooled_genai_client",
]
