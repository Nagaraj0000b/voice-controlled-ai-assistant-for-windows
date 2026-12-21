"""Independent Agent Browser Surface implementation (`isolation="independent"`, Sol Delivery 3).

Wraps `AgentBrowserWorker` behind the unified `Surface` protocol with:
- Zero host Win32 input, focus, clipboard, shell, or MSS capture calls.
- Immutable `SurfaceBinding(kind="browser", isolation="independent", input_space="css")`.
- Independent DOM predicate verification (`review_visible`, `target_selected`, `no_submission`, etc.).
"""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any, Callable
import uuid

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
from ..browser_worker import AgentBrowserWorker


class AgentBrowserSurface:
    """Headless isolated browser surface with its own virtual pointer & keyboard."""

    def __init__(
        self,
        *,
        owner_id: str,
        account_alias: str = "agent_default",
        width: int = 1440,
        height: int = 900,
        profile_dir: Path | None = None,
        channel: str | None = None,
        on_cursor: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        sid = f"browser_{uuid.uuid4().hex[:8]}"
        self._worker = AgentBrowserWorker(
            surface_id=sid,
            width=width,
            height=height,
            profile_dir=profile_dir,
            channel=channel,
            on_cursor=on_cursor,
        )
        self._binding = SurfaceBinding(
            surface_id=sid,
            kind="browser",
            isolation="independent",
            owner_id=owner_id,
            instance_epoch=1,
            account_alias=account_alias,
            capabilities=frozenset({"navigate", "dom_act", "page_pointer", "canvas_mouse", "screenshot"}),
            input_space="css",
            width=width,
            height=height,
        )

    @property
    def binding(self) -> SurfaceBinding:
        return SurfaceBinding(
            surface_id=self._binding.surface_id,
            kind=self._binding.kind,
            isolation=self._binding.isolation,
            owner_id=self._binding.owner_id,
            instance_epoch=self._worker.epoch,
            account_alias=self._binding.account_alias,
            capabilities=self._binding.capabilities,
            input_space=self._binding.input_space,
            width=self._binding.width,
            height=self._binding.height,
        )

    @property
    def worker(self) -> AgentBrowserWorker:
        return self._worker

    async def observe(self, scope: Scope) -> Observation:
        if scope.url_hint and not self._worker.is_started:
            await self._worker.navigate(scope.url_hint)
        snap = await self._worker.observe(
            include_image=scope.include_image,
            max_candidates=scope.max_candidates,
        )
        b = self.binding
        return Observation(
            binding=b,
            frame_id=snap["frame_id"],
            monotonic_ns=time.monotonic_ns(),
            epoch=snap["epoch"],
            target_fingerprint=f"url:{snap['url']}",
            input_space="css",
            width=snap["width"],
            height=snap["height"],
            image_png=snap["image_png"],
            candidates=tuple(snap["candidates"]),
            observed_state={"url": snap["url"], "title": snap["title"]},
        )

    async def resolve(self, obs: Observation, intent: Intent) -> BoundAction:
        return BoundAction(
            binding=self.binding,
            action_id=f"ba_{uuid.uuid4().hex[:8]}",
            frame_id=obs.frame_id,
            op=intent.op,
            target_id=intent.target_id,
            args=dict(intent.args),
            expected_effect=intent.expected_predicate,
            preconditions={"epoch": obs.epoch, "url": obs.observed_state.get("url")},
        )

    async def perform(self, action: BoundAction, lease: LeaseToken) -> Receipt:
        if (time.monotonic() >= lease.deadline_monotonic or lease.owner_id != self.binding.owner_id
                or action.binding.surface_id != self.binding.surface_id
                or action.binding.instance_epoch != self.binding.instance_epoch
                or (self._worker._page is not None and action.preconditions.get("url") != self._worker._page.url)):
            return Receipt(
                binding=self.binding,
                action_id=action.action_id,
                status="rejected",
                detail="Lease expired or target surface changed.",
                observed_before_frame_id=action.frame_id,
            )
        try:
            res = await self._worker.execute_action(
                run_id=lease.run_id,
                revision=lease.revision,
                action_id=action.action_id,
                frame_id=action.frame_id,
                op=action.op,
                target_id=action.target_id,
                value=action.args.get("value") or action.args.get("url"),
                state=action.args.get("state"),
                x=action.args.get("x"),
                y=action.args.get("y"),
            )
            st = res["status"] if res.get("status") in ("rejected", "uncertain") else "issued"
            return Receipt(
                binding=self.binding,
                action_id=action.action_id,
                status=st,
                detail=str(res.get("error") or res.get("op") or "ok"),
                observed_before_frame_id=action.frame_id,
                cursor_x=res.get("x"),
                cursor_y=res.get("y"),
                data=res,
            )
        except Exception as exc:
            return Receipt(
                binding=self.binding,
                action_id=action.action_id,
                status="rejected",
                detail=str(exc),
                observed_before_frame_id=action.frame_id,
            )

    async def verify(self, receipt: Receipt, expected: Predicate) -> Evidence:
        after = await self.observe(Scope(include_image=False, include_candidates=True))
        page = self._worker._page
        outcome = "unknown"
        summary = f"Checked predicate '{expected.kind}'."
        details: dict[str, Any] = {"url": after.observed_state.get("url")}

        if expected.kind == "url_contains" and expected.expected_value:
            ok = str(expected.expected_value).lower() in str(after.observed_state.get("url", "")).lower()
            outcome = "verified" if ok else "contradicted"
            summary = f"URL {'contains' if ok else 'does not contain'} '{expected.expected_value}'."
        elif expected.kind == "selector_visible" and expected.expected_value and page is not None:
            vis = await page.locator(str(expected.expected_value)).first.is_visible()
            outcome = "verified" if vis else "contradicted"
            summary = f"Selector '{expected.expected_value}' visible={vis}."
        elif expected.kind == "text_visible" and expected.expected_value and page is not None:
            locators = page.get_by_text(str(expected.expected_value), exact=True)
            ok = any([await locators.nth(i).is_visible() for i in range(min(await locators.count(), 20))])
            outcome = "verified" if ok else "contradicted"
            summary = f"Expected text '{expected.expected_value}' visible={ok}."
        elif expected.kind == "field_value" and expected.target_id and page is not None:
            try:
                node = self._worker._resolve_node(receipt.observed_before_frame_id, expected.target_id)
                locator = await self._worker._locate_unique(node)
                ok = await locator.input_value(timeout=1000) == str(expected.expected_value)
                outcome = "verified" if ok else "contradicted"
                summary = "Field value matched." if ok else "Field value did not match."
            except Exception:
                outcome = "unknown"
        elif expected.kind == "no_submission" and page is not None:
            # Verify via DOM fixture state if exposed or absence of submitted marker
            sub = await page.evaluate(
                "() => { const s = window.__FIXTURE_STATE || window.__fixtureState; return s && typeof s.submitted === 'boolean' ? s.submitted : null; }"
            )
            outcome = "unknown" if sub is None else ("contradicted" if sub else "verified")
            summary = "Submission state unavailable." if sub is None else ("Unexpected submission detected!" if sub else "No submission occurred.")
            details["submitted"] = sub
        elif expected.kind == "target_selected" and expected.target_id:
            try:
                node = self._worker._resolve_node(receipt.observed_before_frame_id, expected.target_id)
                locator = await self._worker._locate_unique(node)
                selected = any([(await locator.get_attribute(a)) == "true" for a in ("aria-selected", "aria-checked", "aria-pressed")])
            except Exception:
                selected = False
            if selected:
                outcome = "verified"
                summary = "Requested target is selected."
            else:
                outcome = "contradicted"
                summary = f"Target '{expected.target_id}' is not selected."

        return Evidence(
            binding=self.binding,
            evidence_id=f"bev_{uuid.uuid4().hex[:8]}",
            predicate=expected,
            before_frame_id=receipt.observed_before_frame_id,
            after_frame_id=after.frame_id,
            outcome=outcome,  # type: ignore[arg-type]
            summary=summary,
            details=details,
        )

    async def stop(self, generation: int) -> StopReport:
        released = await self._worker.release_held_buttons()
        return StopReport(
            binding=self.binding,
            generation=generation,
            fenced=True,
            released_owned=released,
            detail="Agent Browser fenced and page buttons released (zero host input touched).",
        )

    async def close(self) -> None:
        await self._worker.close()
