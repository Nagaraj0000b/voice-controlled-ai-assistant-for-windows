"""Host-side authenticated GuestLink client for optional Agent PC isolation (Sol Delivery 6).

When no guest worker is paired, `is_paired` is `False` and `GuestPCSurface` cleanly reports
`unavailable` without ever falling back to host input.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from typing import Any

from .surfaces.base import (
    BoundAction,
    Evidence,
    LeaseToken,
    Observation,
    Predicate,
    Receipt,
    Scope,
    StopReport,
    SurfaceBinding,
)


class GuestLink:
    """Paired HMAC-authenticated transport bridge to an isolated Windows Guest PC worker."""

    def __init__(
        self,
        *,
        worker_id: str | None = None,
        shared_secret: bytes | None = None,
        endpoint: str | None = None,
        transport: Any | None = None,
    ) -> None:
        self.worker_id = worker_id
        self._secret = shared_secret
        self.endpoint = endpoint
        self._transport = transport
        self._seq = 0
        self._connected = bool(worker_id and shared_secret and len(shared_secret) >= 32 and (endpoint or transport))

    @property
    def is_paired(self) -> bool:
        return self._connected

    def sign(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self._secret or not self.worker_id:
            raise RuntimeError("GuestLink is not paired with a shared secret.")
        self._seq += 1
        msg = {**payload, "v": 1, "worker_id": self.worker_id, "seq": self._seq}
        canonical = json.dumps({k: v for k, v in msg.items() if k != "hmac"}, sort_keys=True, separators=(",", ":")).encode("utf-8")
        msg["hmac"] = hmac.new(self._secret, canonical, hashlib.sha256).hexdigest()
        return msg

    async def observe(self, binding: SurfaceBinding, scope: Scope) -> Observation:
        if not self.is_paired or self._transport is None:
            raise RuntimeError("GuestLink is disconnected; cannot observe guest.")
        req = self.sign({"type": "observe", "include_image": scope.include_image})
        resp = await self._transport.send(req)
        return Observation(
            binding=binding,
            frame_id=str(resp.get("frame_id", f"gf_{uuid.uuid4().hex[:8]}")),
            monotonic_ns=time.monotonic_ns(),
            epoch=binding.instance_epoch,
            target_fingerprint=str(resp.get("target_fingerprint", "guest")),
            input_space="physical_px",
            width=int(resp.get("width", binding.width)),
            height=int(resp.get("height", binding.height)),
            image_png=resp.get("image_png"),
            observed_state=dict(resp.get("observed_state") or {}),
        )

    async def perform(self, binding: SurfaceBinding, action: BoundAction, lease: LeaseToken) -> Receipt:
        if not self.is_paired or self._transport is None:
            return Receipt(binding=binding, action_id=action.action_id, status="uncertain", detail="guest_disconnected")
        req = self.sign(
            {
                "type": "execute",
                "run_id": lease.run_id,
                "revision": lease.revision,
                "generation": lease.generation,
                "action_id": action.action_id,
                "op": action.op,
                "args": action.args,
                "lease_ttl_ms": 1000,
            }
        )
        try:
            resp = await self._transport.send(req)
            st = str(resp.get("status", "uncertain"))
            if st not in ("rejected", "issued", "uncertain"):
                st = "uncertain"
            return Receipt(
                binding=binding,
                action_id=action.action_id,
                status=st,  # type: ignore[arg-type]
                detail=str(resp.get("detail") or resp.get("reason") or "ok"),
                observed_before_frame_id=action.frame_id,
                data=dict(resp.get("data") or {}),
            )
        except Exception as exc:
            self._connected = False
            return Receipt(binding=binding, action_id=action.action_id, status="uncertain", detail=f"guest_link_lost: {exc}")

    async def verify(self, binding: SurfaceBinding, receipt: Receipt, expected: Predicate) -> Evidence:
        if not self.is_paired or self._transport is None:
            return Evidence(
                binding=binding,
                evidence_id=f"gev_{uuid.uuid4().hex[:8]}",
                predicate=expected,
                before_frame_id=receipt.observed_before_frame_id,
                after_frame_id="",
                outcome="unknown",
                summary="Guest contact lost; reconciliation is read-only until reconnected.",
            )
        req = self.sign({"type": "verify", "action_id": receipt.action_id, "predicate": expected.kind})
        resp = await self._transport.send(req)
        out = str(resp.get("outcome", "unknown"))
        if out not in ("verified", "contradicted", "unknown", "already_satisfied"):
            out = "unknown"
        return Evidence(
            binding=binding,
            evidence_id=str(resp.get("evidence_id", f"gev_{uuid.uuid4().hex[:8]}")),
            predicate=expected,
            before_frame_id=receipt.observed_before_frame_id,
            after_frame_id=str(resp.get("after_frame_id", "")),
            outcome=out,  # type: ignore[arg-type]
            summary=str(resp.get("summary", "")),
        )

    async def stop(self, binding: SurfaceBinding, generation: int) -> StopReport:
        if not self.is_paired or self._transport is None:
            return StopReport(binding=binding, generation=generation, fenced=False, detail="guest_disconnected_await_lease_expiry")
        req = self.sign({"type": "revoke", "generation": generation})
        try:
            resp = await self._transport.send(req)
            return StopReport(
                binding=binding,
                generation=generation,
                fenced=bool(resp.get("fenced", True)),
                released_owned=int(resp.get("released_owned", 0)),
            )
        except Exception:
            self._connected = False
            return StopReport(binding=binding, generation=generation, fenced=False, detail="guest_unreachable_lease_will_expire_1s")

    async def close(self) -> None:
        self._connected = False
