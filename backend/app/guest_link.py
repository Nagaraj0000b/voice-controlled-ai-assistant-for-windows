"""Host-side authenticated GuestLink client for optional Agent PC isolation (Sol Delivery 6).

When no guest worker is paired, `is_paired` is `False` and `GuestPCSurface` cleanly reports
`unavailable` without ever falling back to host input.
"""

from __future__ import annotations

from collections import deque
import hashlib
import hmac
import json
import logging
import os
import threading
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

logger = logging.getLogger(__name__)

MIN_SHARED_SECRET_BYTES = 32


def _is_guest_link_debug_enabled() -> bool:
    flag = os.environ.get("PILL_DEBUG_GUEST", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


class GuestLink:
    """Thread-safe paired HMAC-authenticated transport bridge to an isolated Windows Guest PC worker."""

    def __init__(
        self,
        *,
        worker_id: str | None = None,
        shared_secret: bytes | None = None,
        endpoint: str | None = None,
        transport: Any | None = None,
        debug_mode: bool | None = None,
        max_debug_events: int = 128,
    ) -> None:
        self.worker_id = worker_id.strip() if isinstance(worker_id, str) and worker_id.strip() else None
        self._secret = bytes(shared_secret) if isinstance(shared_secret, (bytes, bytearray)) else None
        self.endpoint = endpoint
        self._transport = transport
        self._debug_mode = _is_guest_link_debug_enabled() if debug_mode is None else bool(debug_mode)
        self._lock = threading.Lock()
        self._seq = 0
        self._connected = bool(
            self.worker_id
            and self._secret is not None
            and len(self._secret) >= MIN_SHARED_SECRET_BYTES
            and (endpoint or transport)
        )
        self._started = time.monotonic()
        self._trace: deque[dict[str, Any]] = deque(maxlen=max(16, int(max_debug_events)))
        self._stats: dict[str, int] = {
            "signed_messages": 0,
            "observes": 0,
            "performs": 0,
            "verifies": 0,
            "stops": 0,
            "transport_errors": 0,
        }

    def _trace_locked(self, kind: str, **detail: Any) -> None:
        if self._debug_mode:
            self._trace.append(
                {
                    "t_ms": round((time.monotonic() - self._started) * 1000.0, 3),
                    "kind": kind,
                    **({"detail": detail} if detail else {}),
                }
            )
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("guest_link.%s worker=%s %s", kind, self.worker_id or "-", detail or "")

    def _mark_disconnected(self, context: str, exc: Exception) -> None:
        logger.warning("guest_link.%s transport_lost worker=%s error=%s", context, self.worker_id or "-", exc)
        with self._lock:
            self._connected = False
            self._stats["transport_errors"] += 1
            self._trace_locked("transport_error", context=context, error=str(exc))

    @property
    def is_paired(self) -> bool:
        with self._lock:
            return self._connected

    def sign(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("GuestLink payload must be a dict.")
        with self._lock:
            if not self._secret or len(self._secret) < MIN_SHARED_SECRET_BYTES or not self.worker_id:
                raise RuntimeError("GuestLink is not paired with a valid 32+ byte shared secret.")
            self._seq += 1
            seq = self._seq
            secret = self._secret
            worker_id = self.worker_id
            self._stats["signed_messages"] += 1
        msg = {**payload, "v": 1, "worker_id": worker_id, "seq": seq}
        canonical = json.dumps(
            {k: v for k, v in msg.items() if k != "hmac"},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        msg["hmac"] = hmac.new(secret, canonical, hashlib.sha256).hexdigest()
        return msg

    async def observe(self, binding: SurfaceBinding, scope: Scope) -> Observation:
        if not self.is_paired or self._transport is None:
            raise RuntimeError("GuestLink is disconnected; cannot observe guest.")
        req = self.sign({"type": "observe", "include_image": scope.include_image})
        try:
            resp = await self._transport.send(req)
            if not isinstance(resp, dict):
                raise RuntimeError(f"Guest observe returned non-dict response ({type(resp).__name__}).")
        except Exception as exc:
            self._mark_disconnected("observe", exc)
            raise
        with self._lock:
            self._stats["observes"] += 1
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
            if not isinstance(resp, dict):
                raise RuntimeError(f"Guest perform returned non-dict response ({type(resp).__name__}).")
            st = str(resp.get("status", "uncertain"))
            if st not in ("rejected", "issued", "uncertain"):
                st = "uncertain"
            with self._lock:
                self._stats["performs"] += 1
            return Receipt(
                binding=binding,
                action_id=action.action_id,
                status=st,  # type: ignore[arg-type]
                detail=str(resp.get("detail") or resp.get("reason") or "ok"),
                observed_before_frame_id=action.frame_id,
                data=dict(resp.get("data") or {}),
            )
        except Exception as exc:
            self._mark_disconnected("perform", exc)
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
        try:
            resp = await self._transport.send(req)
            if not isinstance(resp, dict):
                raise RuntimeError(f"Guest verify returned non-dict response ({type(resp).__name__}).")
        except Exception as exc:
            self._mark_disconnected("verify", exc)
            return Evidence(
                binding=binding,
                evidence_id=f"gev_{uuid.uuid4().hex[:8]}",
                predicate=expected,
                before_frame_id=receipt.observed_before_frame_id,
                after_frame_id="",
                outcome="unknown",
                summary=f"Guest contact lost during verify ({exc}); reconciliation is read-only.",
            )
        out = str(resp.get("outcome", "unknown"))
        if out not in ("verified", "contradicted", "unknown", "already_satisfied"):
            out = "unknown"
        with self._lock:
            self._stats["verifies"] += 1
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
            if not isinstance(resp, dict):
                raise RuntimeError(f"Guest stop returned non-dict response ({type(resp).__name__}).")
            with self._lock:
                self._stats["stops"] += 1
            return StopReport(
                binding=binding,
                generation=generation,
                fenced=bool(resp.get("fenced", True)),
                released_owned=int(resp.get("released_owned", 0)),
            )
        except Exception as exc:
            self._mark_disconnected("stop", exc)
            return StopReport(binding=binding, generation=generation, fenced=False, detail="guest_unreachable_lease_will_expire_1s")

    async def close(self) -> None:
        with self._lock:
            self._connected = False
            self._trace_locked("closed")

    def debug_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "worker_id": self.worker_id,
                "paired": self._connected,
                "seq": self._seq,
                "debug_mode": self._debug_mode,
                "stats": dict(self._stats),
                "recent_trace": list(self._trace),
            }

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"[GuestLink] worker={snap['worker_id'] or '-'} paired={snap['paired']} seq={snap['seq']} "
            f"signed={s['signed_messages']} obs={s['observes']} perf={s['performs']} "
            f"ver={s['verifies']} stop={s['stops']} err={s['transport_errors']}"
        )
