"""Core `Surface` protocol and immutable `SurfaceBinding` contracts for Sol independent execution.

Guarantees:
- `SurfaceBinding` is server-issued and immutable for a run (`surface_id, kind, isolation,
  owner_id, instance_epoch, account_alias, capabilities`).
- Independent surfaces (`browser`, `guest`) NEVER fall back to host Win32 input, focus,
  clipboard, shell, or host screen capture.
- Every observation, action, receipt, evidence, and cursor event carries its surface binding
  and epoch so stale or cross-surface mutations are structurally impossible.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

SurfaceKind = Literal["browser", "host_background", "host_assisted", "guest"]
SurfaceIsolation = Literal["independent", "background", "assisted"]
ReceiptStatus = Literal["rejected", "issued", "uncertain"]
EvidenceOutcome = Literal["verified", "contradicted", "unknown", "already_satisfied"]
CursorPhase = Literal[
    "idle",
    "targeting",
    "moving",
    "pressed",
    "dragging",
    "released",
    "paused",
    "hidden",
]


@dataclass(frozen=True)
class SurfaceBinding:
    """Server-issued immutable binding scoping a run to exactly one execution surface."""

    surface_id: str
    kind: SurfaceKind
    isolation: SurfaceIsolation
    owner_id: str
    instance_epoch: int
    account_alias: str = "default"
    capabilities: frozenset[str] = field(default_factory=frozenset)
    input_space: Literal["css", "physical_px"] = "css"
    width: int = 1440
    height: int = 900

    @property
    def allows_host_input(self) -> bool:
        return self.kind == "host_assisted" and self.isolation == "assisted"

    def to_surface_bound_event(self, *, run_id: str, revision: int, seq: int) -> dict[str, Any]:
        return {
            "v": 2,
            "type": "surface_bound",
            "run_id": run_id,
            "revision": revision,
            "seq": seq,
            "surface_id": self.surface_id,
            "kind": self.kind,
            "isolation": self.isolation,
            "epoch": self.instance_epoch,
            "input_space": self.input_space,
            "width": self.width,
            "height": self.height,
        }


@dataclass(frozen=True)
class Scope:
    """Observation scope requested from a surface."""

    include_image: bool = True
    include_candidates: bool = True
    max_candidates: int = 40
    url_hint: str | None = None


@dataclass(frozen=True)
class Observation:
    """Immutable point-in-time snapshot of a bound surface."""

    binding: SurfaceBinding
    frame_id: str
    monotonic_ns: int
    epoch: int
    target_fingerprint: str
    input_space: Literal["css", "physical_px"]
    width: int
    height: int
    image_png: bytes | None = None
    candidates: tuple[dict[str, Any], ...] = ()
    observed_state: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Intent:
    """High-level or structured operation proposed against an observation."""

    op: str
    target_id: str | None = None
    args: dict[str, Any] = field(default_factory=dict)
    expected_predicate: str = "state_changed"
    description: str = ""


@dataclass(frozen=True)
class BoundAction:
    """Validated, frame-bound, risk-classified action ready for broker approval & execution."""

    binding: SurfaceBinding
    action_id: str
    frame_id: str
    op: str
    target_id: str | None
    args: dict[str, Any]
    expected_effect: str
    preconditions: dict[str, Any] = field(default_factory=dict)
    risk: Literal["safe", "confirm", "block"] = "safe"


@dataclass(frozen=True)
class LeaseToken:
    """Immutable run lease token enforced at every surface mutation boundary."""

    run_id: str
    owner_id: str
    revision: int
    generation: int
    deadline_monotonic: float


@dataclass(frozen=True)
class Receipt:
    """Execution receipt emitted immediately after `perform` (never claims goal completion)."""

    binding: SurfaceBinding
    action_id: str
    status: ReceiptStatus
    detail: str = ""
    observed_before_frame_id: str = ""
    cursor_x: int | None = None
    cursor_y: int | None = None
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Predicate:
    """Objective verifiable post-condition checked independently of model assertions."""

    kind: str
    target_id: str | None = None
    expected_value: Any = None
    forbid_submission: bool = False
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Evidence:
    """Independent verification evidence linking before/after observations to a predicate."""

    binding: SurfaceBinding
    evidence_id: str
    predicate: Predicate
    before_frame_id: str
    after_frame_id: str
    outcome: EvidenceOutcome
    summary: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StopReport:
    """Report emitted when a surface fences input and releases any owned presses."""

    binding: SurfaceBinding
    generation: int
    fenced: bool
    released_owned: int = 0
    release_failures: tuple[str, ...] = ()
    detail: str = ""


@dataclass(frozen=True)
class CursorUpdateEvent:
    """Monotonic virtual pointer event rendered in the Pill's Agent View (never fed to models)."""

    run_id: str
    revision: int
    surface_id: str
    epoch: int
    frame_id: str
    cursor_seq: int
    action_id: str | None
    space: Literal["css", "physical_px"]
    x: int
    y: int
    phase: CursorPhase
    buttons: tuple[str, ...] = ()
    semantic_label: str | None = None

    def to_wire(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "v": 2,
            "type": "cursor_update",
            "run_id": self.run_id,
            "revision": self.revision,
            "surface_id": self.surface_id,
            "epoch": self.epoch,
            "frame_id": self.frame_id,
            "cursor_seq": self.cursor_seq,
            "action_id": self.action_id,
            "space": self.space,
            "x": self.x,
            "y": self.y,
            "phase": self.phase,
            "buttons": list(self.buttons),
        }
        if self.semantic_label:
            payload["semantic_label"] = self.semantic_label
        return payload


@runtime_checkable
class Surface(Protocol):
    """Unified surface interface implemented by Agent Browser, Host Assisted, and Guest PC."""

    @property
    def binding(self) -> SurfaceBinding: ...

    async def observe(self, scope: Scope) -> Observation: ...

    async def resolve(self, obs: Observation, intent: Intent) -> BoundAction: ...

    async def perform(self, action: BoundAction, lease: LeaseToken) -> Receipt: ...

    async def verify(self, receipt: Receipt, expected: Predicate) -> Evidence: ...

    async def stop(self, generation: int) -> StopReport: ...

    async def close(self) -> None: ...
