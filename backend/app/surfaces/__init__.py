"""Surface abstraction package for isolated Agent Browser, Host Assisted, and Guest PC execution."""

from .base import (
    BoundAction,
    CursorUpdateEvent,
    Evidence,
    Intent,
    LeaseToken,
    Observation,
    Predicate,
    Receipt,
    Scope,
    StopReport,
    Surface,
    SurfaceBinding,
    SurfaceIsolation,
    SurfaceKind,
)
from .registry import SurfaceRegistry

__all__ = [
    "BoundAction",
    "CursorUpdateEvent",
    "Evidence",
    "Intent",
    "LeaseToken",
    "Observation",
    "Predicate",
    "Receipt",
    "Scope",
    "StopReport",
    "Surface",
    "SurfaceBinding",
    "SurfaceIsolation",
    "SurfaceKind",
    "SurfaceRegistry",
]
