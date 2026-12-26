"""Optional isolated Windows Guest PC Surface (`Agent PC`, Sol Delivery 6).

When no paired Windows VM or second PC is configured, cleanly reports `unavailable`
and NEVER falls back to host input or host desktop control.
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

from .base import (
    BoundAction,
    Evidence,
    Intent,
    LeaseToken,
    Observation,
    Predicate,
    Receipt,
    Scope,
    StopReport,
    SurfaceBinding,
)

logger = logging.getLogger(__name__)


class GuestUnavailableError(RuntimeError):
    """Raised when an Agent PC guest surface is requested without a healthy paired worker."""


class GuestPCSurface:
    """Surface wrapper delegating exclusively to a paired `GuestLink` worker with strict binding checks."""

    def __init__(self, *, owner_id: str, guest_link: Any | None = None, account_alias: str = "guest") -> None:
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("GuestPCSurface requires a non-empty owner_id.")
        self._link = guest_link
        self._binding = SurfaceBinding(
            surface_id=f"guest_{uuid.uuid4().hex[:8]}",
            kind="guest",
            isolation="independent",
            owner_id=owner_id.strip(),
            instance_epoch=1,
            account_alias=account_alias,
            capabilities=frozenset({"pointer", "keyboard", "capture", "native_apps"} if guest_link and guest_link.is_paired else set()),
            input_space="physical_px",
            width=1920,
            height=1080,
        )

    @property
    def binding(self) -> SurfaceBinding:
        return self._binding

    @property
    def available(self) -> bool:
        return bool(self._link is not None and self._link.is_paired)

    def _require_link(self) -> Any:
        if not self.available:
            raise GuestUnavailableError(
                "No paired Agent PC guest worker is available. Pair a guest Windows session or opt into This PC (assisted)."
            )
        return self._link

    def _binding_matches(self, other: SurfaceBinding) -> bool:
        return (
            other.surface_id == self._binding.surface_id
            and other.owner_id == self._binding.owner_id
            and other.instance_epoch == self._binding.instance_epoch
        )

    async def observe(self, scope: Scope) -> Observation:
        link = self._require_link()
        return await link.observe(self._binding, scope)

    async def resolve(self, obs: Observation, intent: Intent) -> BoundAction:
        if not self._binding_matches(obs.binding) or obs.epoch != self._binding.instance_epoch:
            raise ValueError("Observation binding/epoch does not match this GuestPCSurface.")
        return BoundAction(
            binding=self._binding,
            action_id=f"ga_{uuid.uuid4().hex[:8]}",
            frame_id=obs.frame_id,
            op=intent.op,
            target_id=intent.target_id,
            args=dict(intent.args),
            expected_effect=intent.expected_predicate,
        )

    async def perform(self, action: BoundAction, lease: LeaseToken) -> Receipt:
        if not self._binding_matches(action.binding):
            logger.warning("guest_surface.binding_mismatch surface=%s action=%s", self._binding.surface_id, action.action_id)
            return Receipt(binding=self._binding, action_id=action.action_id, status="rejected", detail="surface_binding_mismatch")
        if lease.owner_id != self._binding.owner_id:
            logger.warning("guest_surface.owner_mismatch surface=%s action=%s", self._binding.surface_id, action.action_id)
            return Receipt(binding=self._binding, action_id=action.action_id, status="rejected", detail="lease_owner_mismatch")
        if time.monotonic() >= lease.deadline_monotonic:
            return Receipt(binding=self._binding, action_id=action.action_id, status="rejected", detail="lease_deadline_expired")
        link = self._require_link()
        return await link.perform(self._binding, action, lease)

    async def verify(self, receipt: Receipt, expected: Predicate) -> Evidence:
        if not self._binding_matches(receipt.binding):
            return Evidence(
                binding=self._binding,
                evidence_id=f"gev_{uuid.uuid4().hex[:8]}",
                predicate=expected,
                before_frame_id=receipt.observed_before_frame_id,
                after_frame_id="",
                outcome="unknown",
                summary="Receipt surface binding/epoch mismatch; refusing cross-surface verification.",
            )
        link = self._require_link()
        return await link.verify(self._binding, receipt, expected)

    async def stop(self, generation: int) -> StopReport:
        if not self.available:
            return StopReport(binding=self._binding, generation=generation, fenced=True, detail="guest_not_connected")
        return await self._link.stop(self._binding, generation)

    async def close(self) -> None:
        if self._link is not None and hasattr(self._link, "close"):
            await self._link.close()

    def debug_snapshot(self) -> dict[str, Any]:
        return {
            "surface_id": self._binding.surface_id,
            "owner_id": self._binding.owner_id,
            "epoch": self._binding.instance_epoch,
            "available": self.available,
            "link": self._link.debug_snapshot() if self._link is not None and hasattr(self._link, "debug_snapshot") else None,
        }
