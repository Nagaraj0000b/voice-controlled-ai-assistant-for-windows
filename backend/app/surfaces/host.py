"""Host Windows Surface implementation (assisted & limited background modes, Sol Delivery 1 & 4)."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

from ..input_guard import InputGuard
from ..schemas import KeyboardHotkeyArgs, KeyboardTypeArgs, MouseClickArgs, MouseMoveDragArgs
from ..win32_controller import Win32Controller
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


class HostAssistedSurface:
    """Explicit opt-in host Windows surface backed by `Win32Controller` and `InputGuard`."""

    def __init__(
        self,
        *,
        owner_id: str,
        controller: Win32Controller,
        input_guard: InputGuard,
        monitor_index: int = 1,
        background_only: bool = False,
    ) -> None:
        self._controller = controller
        self._guard = input_guard
        self._monitor_index = monitor_index
        mon = controller.screen.get_monitor(monitor_index)
        self._binding = SurfaceBinding(
            surface_id=f"host_{uuid.uuid4().hex[:8]}",
            kind="host_background" if background_only else "host_assisted",
            isolation="background" if background_only else "assisted",
            owner_id=owner_id,
            instance_epoch=1,
            account_alias="host_user",
            capabilities=frozenset({"audio", "files"} if background_only else {"pointer", "keyboard", "uia", "capture", "overlay"}),
            input_space="physical_px",
            width=mon.width,
            height=mon.height,
        )

    @property
    def binding(self) -> SurfaceBinding:
        return self._binding

    async def observe(self, scope: Scope) -> Observation:
        def _capture() -> Observation:
            png_bytes: bytes | None = None
            w, h = self._binding.width, self._binding.height
            if scope.include_image:
                png_bytes, _img, w, h, _ms = self._controller.screen.capture_png_bytes(
                    monitor_index=self._monitor_index, max_width=1024, compress_level=3
                )
            hwnd = self._controller._get_active_hwnd()
            title = self._controller._get_window_title(hwnd) if hwnd else ""
            return Observation(
                binding=self._binding,
                frame_id=f"hf_{uuid.uuid4().hex[:10]}",
                monotonic_ns=time.monotonic_ns(),
                epoch=self._binding.instance_epoch,
                target_fingerprint=f"hwnd:{hwnd}",
                input_space="physical_px",
                width=w,
                height=h,
                image_png=png_bytes,
                observed_state={"active_hwnd": hwnd, "active_window": title},
            )

        return await asyncio.to_thread(_capture)

    async def resolve(self, obs: Observation, intent: Intent) -> BoundAction:
        return BoundAction(
            binding=self._binding,
            action_id=f"ha_{uuid.uuid4().hex[:8]}",
            frame_id=obs.frame_id,
            op=intent.op,
            target_id=intent.target_id,
            args=dict(intent.args),
            expected_effect=intent.expected_predicate,
            preconditions={"hwnd": obs.observed_state.get("active_hwnd")},
        )

    async def perform(self, action: BoundAction, lease: LeaseToken) -> Receipt:
        if not self._binding.allows_host_input:
            return Receipt(
                binding=self._binding,
                action_id=action.action_id,
                status="rejected",
                detail="Background-only host surface forbids synthesized mouse/keyboard input.",
                observed_before_frame_id=action.frame_id,
            )

        def _exec() -> Receipt:
            self._guard.assert_valid(lease.generation)
            self._controller.set_active_generation(lease.generation)
            try:
                if action.op == "click":
                    res = self._controller.mouse_click(
                        MouseClickArgs(
                            x=int(action.args["x"]),
                            y=int(action.args["y"]),
                            button=str(action.args.get("button", "left")),  # type: ignore[arg-type]
                            clicks=int(action.args.get("clicks", 1)),
                            monitor_index=self._monitor_index,
                        ),
                        show_ripple=False,
                    )
                    return Receipt(
                        binding=self._binding,
                        action_id=action.action_id,
                        status="issued",
                        detail="clicked",
                        observed_before_frame_id=action.frame_id,
                        cursor_x=res.get("pixel_x"),
                        cursor_y=res.get("pixel_y"),
                        data=res,
                    )
                if action.op == "drag":
                    res = self._controller.mouse_move_drag(
                        MouseMoveDragArgs(
                            x1=int(action.args["x1"]),
                            y1=int(action.args["y1"]),
                            x2=int(action.args["x2"]),
                            y2=int(action.args["y2"]),
                            drag=True,
                            monitor_index=self._monitor_index,
                        )
                    )
                    return Receipt(
                        binding=self._binding,
                        action_id=action.action_id,
                        status="issued",
                        detail="dragged",
                        observed_before_frame_id=action.frame_id,
                        data=res,
                    )
                if action.op == "type":
                    res = self._controller.keyboard_type(
                        KeyboardTypeArgs(
                            text=str(action.args["text"]),
                            press_enter=bool(action.args.get("press_enter", False)),
                        )
                    )
                    return Receipt(
                        binding=self._binding,
                        action_id=action.action_id,
                        status="issued",
                        detail="typed",
                        observed_before_frame_id=action.frame_id,
                        data=res,
                    )
                if action.op == "hotkey":
                    res = self._controller.keyboard_hotkey(KeyboardHotkeyArgs(keys=list(action.args["keys"])))
                    return Receipt(
                        binding=self._binding,
                        action_id=action.action_id,
                        status="issued",
                        detail="hotkey",
                        observed_before_frame_id=action.frame_id,
                        data=res,
                    )
                return Receipt(
                    binding=self._binding,
                    action_id=action.action_id,
                    status="rejected",
                    detail=f"Unsupported host operation '{action.op}'.",
                    observed_before_frame_id=action.frame_id,
                )
            finally:
                self._controller.set_active_generation(None)

        return await asyncio.to_thread(_exec)

    async def verify(self, receipt: Receipt, expected: Predicate) -> Evidence:
        after = await self.observe(Scope(include_image=False, include_candidates=False))
        return Evidence(
            binding=self._binding,
            evidence_id=f"hev_{uuid.uuid4().hex[:8]}",
            predicate=expected,
            before_frame_id=receipt.observed_before_frame_id,
            after_frame_id=after.frame_id,
            outcome="unknown",
            summary="Host visual/semantic verification requires explicit target predicate.",
            details=after.observed_state,
        )

    async def stop(self, generation: int) -> StopReport:
        res = self._guard.revoke(emergency=False, expected_gen=generation)
        return StopReport(
            binding=self._binding,
            generation=generation,
            fenced=bool(res.get("revoked")),
            released_owned=int(res.get("released_count", 0)),
            release_failures=tuple(res.get("release_failures", [])),
        )

    async def close(self) -> None:
        self._controller.set_active_generation(None)
