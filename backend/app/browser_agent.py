"""Fast Accessibility-Tree-First Independent Agent Browser Orchestrator (v0.7.0).

Design & Speed:
- Plans 1..4 batched DOM actions per turn from compact semantic accessibility JSON
  (~500-800 tokens, zero 170 KB PNG required unless `need_screenshot=True` or no DOM
  controls exist) -> typical web tasks finish in ~2-4 seconds total!
- Runs inside the isolated `AgentBrowserSurface` (`1440x900` CSS headless Edge/Chrome/Chromium):
  NEVER calls `win32_controller`, `SendInput`, `SetCursorPos`, host clipboard, or MSS capture.
- Streams `surface_bound`, `cursor_update`, `surface_frame`, and `effect_observed` events to
  the Pill's docked Agent View tab so the user can watch, Pause, Resume, Take Over, or Stop.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import threading
import time
from typing import Any, Callable, Literal
import uuid

from google import genai
from google.genai import types
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .gemini_schema import to_gemini_response_schema
from .surfaces.base import Intent, LeaseToken, Predicate, Receipt, Scope
from .surfaces.browser import AgentBrowserSurface
from .policy import SafetyMode, evaluate_policy
from .goal_verifier import infer_goal_spec

BROWSER_PLANNER_MODEL = "gemini-3.5-flash-lite"


class BrowserActionPlanItem(BaseModel):
    """One semantic DOM action inside a fast `1..4` turn batch."""

    model_config = ConfigDict(extra="ignore")

    op: Literal["navigate", "click", "fill", "press", "select", "scroll", "wait", "done", "needs_user"]
    target_id: str | None = Field(default=None, max_length=32)
    value: str | None = Field(default=None, max_length=1000)
    reason: str = Field(default="", max_length=160)

    @field_validator("reason", mode="before")
    @classmethod
    def _cap_reason(cls, v: Any) -> str:
        return str(v or "")[:160]


class BrowserTurnPlan(BaseModel):
    """Structured batch returned by Gemini for one Agent Browser planning step."""

    model_config = ConfigDict(extra="ignore")

    status: Literal["continue", "done", "needs_user"]
    summary: str = Field(default="", max_length=280)
    need_screenshot: bool = False
    actions: list[BrowserActionPlanItem] = Field(default_factory=list, max_length=4)
    completion: list["BrowserCompletionCheck"] = Field(default_factory=list, max_length=4)

    @field_validator("summary", mode="before")
    @classmethod
    def _cap_summary(cls, v: Any) -> str:
        return str(v or "")[:280]

    @field_validator("actions", "completion", mode="before")
    @classmethod
    def _cap_lists(cls, v: Any) -> Any:
        return v[:4] if isinstance(v, list) else v


class BrowserCompletionCheck(BaseModel):
    model_config = ConfigDict(extra="ignore")
    kind: Literal["text_visible", "url_contains", "target_selected", "field_value"]
    value: str = Field(default="", max_length=500)
    target_id: str | None = Field(default=None, max_length=32)


_BROWSER_SYSTEM_PROMPT = """You are an ultra-fast independent web browser agent.
You receive the current URL, title, and a numbered list of visible interactive DOM controls (`target_id`, `role`, `name`, `enabled`, `selected`).
Emit 1 to 4 sequential actions per turn to finish the goal in minimal round-trips!
Rules:
- Use exact `target_id` values (e.g. "el_3") from the current observation for click/fill/select.
- Prefer batching dependent steps like fill searchbox + press Enter in ONE turn.
- If login, CAPTCHA, or a missing user choice blocks progress, return `status="needs_user"` with a clear summary.
- When the goal is achieved, return `status="done"` with a factual summary and concrete `completion` predicates proving the requested result. Use visible result text, a relevant destination URL, an exact field value, or a selected target. Do not use generic page chrome as proof.
- If controls look empty or canvas-based, set `need_screenshot=true` to inspect visually on the next turn."""


def _plan_next_browser_turn(
    *,
    goal: str,
    url: str,
    title: str,
    candidates: list[dict[str, Any]],
    history: list[str],
    api_key: str,
    screenshot_png: bytes | None = None,
    memory_context: str = "",
    model: str = BROWSER_PLANNER_MODEL,
    timeout_ms: int = 15000,
    client: genai.Client | None = None,
) -> tuple[BrowserTurnPlan, dict[str, Any]]:
    """Call Gemini once in structured JSON mode to produce 1..4 batched DOM actions."""
    t0 = time.perf_counter()
    owns_client = client is None
    active = client or genai.Client(
        api_key=api_key.strip(),
        http_options=types.HttpOptions(
            api_version="v1",
            timeout=timeout_ms,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    try:
        compact_nodes = [
            {
                "id": c.get("target_id"),
                "role": c.get("role"),
                "name": str(c.get("name", ""))[:60],
                "enabled": c.get("enabled", True),
                **({"selected": c["selected"]} if c.get("selected") is not None else {}),
            }
            for c in candidates[:45]
        ]
        hist_text = "; ".join(history[-6:]) if history else "none"
        mem_block = f"\n<memory>\n{memory_context.strip()[:1000]}\n</memory>" if memory_context and memory_context.strip() else ""
        prompt = (
            f"Goal: {goal}{mem_block}\n"
            f"URL: {url}\n"
            f"Title: {title}\n"
            f"Recent actions: {hist_text}\n"
            f"Controls JSON:\n{json.dumps(compact_nodes, ensure_ascii=False)}"
        )
        parts: list[types.Part] = [types.Part.from_text(text=prompt)]
        if screenshot_png is not None:
            parts.append(types.Part.from_bytes(data=screenshot_png, mime_type="image/png"))

        cfg = types.GenerateContentConfig(
            system_instruction=_BROWSER_SYSTEM_PROMPT,
            response_mime_type="application/json",
            response_schema=to_gemini_response_schema(BrowserTurnPlan),
            thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW),
            temperature=0.1,
        )
        reply = active.models.generate_content(
            model=model,
            contents=[types.Content(role="user", parts=parts)],
            config=cfg,
        )
        raw_text = getattr(reply, "text", None) or ""
        if not raw_text and getattr(reply, "candidates", None):
            c_parts = getattr(reply.candidates[0].content, "parts", None) or []
            raw_text = "".join(p.text for p in c_parts if getattr(p, "text", None) and not getattr(p, "thought", False))
        plan = BrowserTurnPlan.model_validate(json.loads(raw_text))
        usage = getattr(reply, "usage_metadata", None)
        return plan, {
            "model": model,
            "inference_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "input_tokens": getattr(usage, "prompt_token_count", None),
            "cached_tokens": getattr(usage, "cached_content_token_count", None),
            "output_tokens": getattr(usage, "candidates_token_count", None),
            "thinking_tokens": getattr(usage, "thoughts_token_count", None),
        }
    finally:
        if owns_client:
            try:
                active.close()
            except Exception:
                pass


class AgentBrowserController:
    """Owns one persistent background asyncio loop thread hosting `AgentBrowserSurface`."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._surface: AgentBrowserSurface | None = None
        self._lock = threading.Lock()
        self._active_run_id: str | None = None
        self._active_revision: int = 1
        self._seq = 0
        self._emit_cb: Callable[[dict[str, Any]], None] | None = None

    def set_emitter(self, cb: Callable[[dict[str, Any]], None] | None) -> None:
        self._emit_cb = cb

    def _emit(self, payload: dict[str, Any]) -> None:
        if self._emit_cb is not None:
            try:
                self._emit_cb(payload)
            except Exception:
                pass

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and not self._loop.is_closed():
                return self._loop
            ready = threading.Event()
            box: dict[str, asyncio.AbstractEventLoop] = {}

            def _runner() -> None:
                lp = asyncio.new_event_loop()
                asyncio.set_event_loop(lp)
                box["loop"] = lp
                ready.set()
                lp.run_forever()
                lp.close()

            t = threading.Thread(target=_runner, name="agent-browser-loop", daemon=True)
            t.start()
            ready.wait(timeout=5.0)
            self._thread = t
            self._loop = box["loop"]
            return self._loop

    def _next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def _get_or_create_surface(self, owner_id: str) -> AgentBrowserSurface:
        if self._surface is None:
            self._surface = AgentBrowserSurface(
                owner_id=owner_id,
                on_cursor=lambda ev: self._emit(ev),
            )
        return self._surface

    def pause(self) -> dict[str, Any]:
        if self._surface is None or self._loop is None or self._loop.is_closed():
            return {"paused": False, "reason": "no_surface"}
        fut = asyncio.run_coroutine_threadsafe(
            self._surface.worker.pause(run_id=self._active_run_id or "none", revision=self._active_revision),
            self._loop,
        )
        res = fut.result(timeout=4.0)
        return {**res, "surface_id": self._surface.binding.surface_id}

    def resume(self) -> dict[str, Any]:
        if self._surface is None or self._loop is None or self._loop.is_closed():
            return {"resumed": False, "reason": "no_surface"}
        fut = asyncio.run_coroutine_threadsafe(self._surface.worker.resume(), self._loop)
        res = fut.result(timeout=4.0)
        return {"resumed": True, **res, "surface_id": self._surface.binding.surface_id}

    def take_over(self) -> dict[str, Any]:
        if self._surface is None or self._loop is None or self._loop.is_closed():
            return {"human_takeover": False, "reason": "no_surface"}
        fut = asyncio.run_coroutine_threadsafe(
            self._surface.worker.take_over(run_id=self._active_run_id or "none", revision=self._active_revision),
            self._loop,
        )
        res = fut.result(timeout=4.0)
        return {"human_takeover": True, **res, "surface_id": self._surface.binding.surface_id}

    def return_control(self) -> dict[str, Any]:
        if self._surface is None or self._loop is None or self._loop.is_closed():
            return {"returned": False, "reason": "no_surface"}
        fut = asyncio.run_coroutine_threadsafe(self._surface.worker.return_control(), self._loop)
        res = fut.result(timeout=4.0)
        return {"returned": True, **res, "surface_id": self._surface.binding.surface_id}

    def run_task_sync(
        self,
        *,
        goal: str,
        owner_id: str,
        run_id: str,
        api_key: str,
        url: str | None = None,
        max_turns: int = 8,
        emit_preview_frames: bool = True,
        cancel_event: threading.Event | None = None,
        planner_fn: Callable[..., tuple[BrowserTurnPlan, dict[str, Any]]] | None = None,
        surface_override: AgentBrowserSurface | None = None,
        safety_mode: SafetyMode = "tiered",
        memory_context: str = "",
        on_confirm: Callable[[str, str, dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        """Run a fast semantic DOM browser task synchronously from a worker thread."""
        loop = self._ensure_loop()
        cancel_event = cancel_event or threading.Event()
        fut = asyncio.run_coroutine_threadsafe(
            self._run_task_async(
                goal=goal,
                owner_id=owner_id,
                run_id=run_id,
                api_key=api_key,
                url=url,
                max_turns=max_turns,
                emit_preview_frames=emit_preview_frames,
                cancel_event=cancel_event,
                planner_fn=planner_fn,
                surface_override=surface_override,
                safety_mode=safety_mode,
                memory_context=memory_context,
                on_confirm=on_confirm,
            ),
            loop,
        )
        try:
            return fut.result(timeout=120.0)
        except TimeoutError:
            cancel_event.set()
            fut.cancel()
            return {"state": "timed_out", "ok": False, "completed": False, "summary": "Agent Browser reached its deadline."}

    async def _run_task_async(
        self,
        *,
        goal: str,
        owner_id: str,
        run_id: str,
        api_key: str,
        url: str | None = None,
        max_turns: int = 8,
        emit_preview_frames: bool = True,
        cancel_event: threading.Event | None = None,
        planner_fn: Callable[..., tuple[BrowserTurnPlan, dict[str, Any]]] | None = None,
        surface_override: AgentBrowserSurface | None = None,
        safety_mode: SafetyMode = "tiered",
        memory_context: str = "",
        on_confirm: Callable[[str, str, dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        surface = surface_override or self._get_or_create_surface(owner_id)
        self._active_run_id = run_id
        self._active_revision = 1
        plan_fn = planner_fn or _plan_next_browser_turn
        goal_spec = infer_goal_spec(goal)

        b = surface.binding
        self._emit(
            {
                "v": 2,
                "type": "surface_bound",
                "run_id": run_id,
                "revision": 1,
                "seq": self._next_seq(),
                "surface_id": b.surface_id,
                "kind": b.kind,
                "isolation": b.isolation,
                "epoch": b.instance_epoch,
                "input_space": b.input_space,
                "width": b.width,
                "height": b.height,
            }
        )

        if cancel_event and cancel_event.is_set():
            return {"state": "cancelled", "ok": False, "completed": False, "summary": "Cancelled before browser startup."}

        if url:
            clean_url = url.strip()
            if not clean_url.startswith(("http://", "https://", "file://")):
                clean_url = f"https://{clean_url}"
            decision = evaluate_policy("navigate", {"url": clean_url}, safety_mode=safety_mode)
            if decision.action != "allow" and (decision.action == "block" or not on_confirm or not await asyncio.to_thread(on_confirm, decision.explanation, "navigate", {"url": clean_url})):
                return {"state": "blocked" if decision.action == "block" else "denied", "ok": False, "completed": False, "summary": decision.explanation}
            if cancel_event and cancel_event.is_set():
                return {"state": "cancelled", "ok": False, "completed": False, "summary": "Cancelled before navigation."}
            await surface.worker.navigate(clean_url)

        history: list[str] = []
        verified_steps: list[dict[str, Any]] = []
        failed_steps: list[dict[str, Any]] = []
        actions_executed = 0
        need_image = emit_preview_frames
        last_summary = ""
        final_state = "partial"
        last_telemetry: dict[str, Any] = {}
        total_turns = 0

        for turn_idx in range(1, max(1, min(15, max_turns)) + 1):
            total_turns = turn_idx
            if cancel_event and cancel_event.is_set():
                final_state = "cancelled"
                last_summary = "Agent Browser task cancelled."
                break

            # Honor user Pause / Take Over cooperatively without busy-spinning host CPU
            while surface.worker.is_paused:
                if cancel_event and cancel_event.is_set():
                    final_state = "cancelled"
                    last_summary = "Cancelled while paused."
                    break
                await asyncio.sleep(0.15)
            if final_state == "cancelled":
                break

            obs = await surface.observe(Scope(include_image=need_image or emit_preview_frames, include_candidates=True, max_candidates=45))
            if emit_preview_frames and obs.image_png:
                self._emit(
                    {
                        "v": 2,
                        "type": "surface_frame",
                        "run_id": run_id,
                        "surface_id": surface.binding.surface_id,
                        "epoch": obs.epoch,
                        "frame_id": obs.frame_id,
                        "data": base64.b64encode(obs.image_png).decode("ascii"),
                    }
                )

            cur_url = str(obs.observed_state.get("url", ""))
            cur_title = str(obs.observed_state.get("title", ""))
            send_png = obs.image_png if (need_image or len(obs.candidates) == 0) else None
            need_image = False

            plan_kwargs: dict[str, Any] = {
                "goal": goal,
                "url": cur_url,
                "title": cur_title,
                "candidates": list(obs.candidates),
                "history": history,
                "api_key": api_key,
                "screenshot_png": send_png,
            }
            if planner_fn is None and memory_context:
                plan_kwargs["memory_context"] = memory_context
            planning = asyncio.create_task(asyncio.to_thread(plan_fn, **plan_kwargs))
            while not planning.done():
                if cancel_event and cancel_event.is_set():
                    planning.cancel()
                    break
                await asyncio.wait({planning}, timeout=0.04)
            if cancel_event and cancel_event.is_set():
                final_state = "cancelled"
                last_summary = "Agent Browser task cancelled while planning."
                break
            plan, tele = await planning
            last_telemetry = tele
            self._emit(
                {
                    "v": 2,
                    "type": "telemetry_update",
                    "run_id": run_id,
                    "turn": turn_idx,
                    "source": "agent_browser",
                    **tele,
                }
            )

            if cancel_event and cancel_event.is_set():
                final_state = "cancelled"
                last_summary = "Agent Browser task cancelled."
                break

            if plan.status == "done":
                checks = plan.completion
                receipt = Receipt(binding=surface.binding, action_id="observation", status="issued", observed_before_frame_id=obs.frame_id)
                verified = bool(checks)
                for check in checks:
                    evidence = await surface.verify(receipt, Predicate(kind=check.kind, target_id=check.target_id, expected_value=check.value))
                    verified = verified and evidence.outcome == "verified"
                if verified:
                    final_state = "succeeded"
                    last_summary = plan.summary or f"Verified completion on {cur_title or cur_url}."
                    break
                history.append("Completion not independently verified; provide specific evidence of the requested result.")
                need_image = True
                last_summary = "The claimed result could not be independently verified."
                continue
            if plan.status == "needs_user":
                final_state = "needs_user"
                last_summary = plan.summary or "User input or login required in Agent Browser."
                break
            if plan.need_screenshot:
                need_image = True
            if surface.worker.is_paused:
                history.append("User paused; re-observe after resume.")
                continue

            lease = LeaseToken(
                run_id=run_id,
                owner_id=owner_id,
                revision=self._active_revision,
                generation=obs.epoch,
                deadline_monotonic=time.monotonic() + 30.0,
            )
            stop_batch = False
            for item in plan.actions[:4]:
                if cancel_event and cancel_event.is_set():
                    final_state = "cancelled"
                    stop_batch = True
                    break
                if item.op == "done":
                    history.append("Use status=done and concrete completion predicates after re-observing.")
                    break
                if item.op == "needs_user":
                    final_state = "needs_user"
                    last_summary = item.reason or plan.summary or "Needs user input."
                    stop_batch = True
                    break
                if item.op == "wait":
                    await asyncio.sleep(0.25)
                    history.append("wait")
                    continue

                candidate = next((c for c in obs.candidates if c.get("target_id") == item.target_id), {})
                policy_args = {"url": item.value} if item.op == "navigate" else {"target": candidate.get("name", ""), "value": item.value}
                intent = f"{item.reason} {candidate.get('name', '')}"
                if goal_spec.forbid_submission and re.search(r"\b(send|submit|publish|purchase|pay|checkout|confirm order)\b", str(candidate.get("name", "")), re.I):
                    final_state = "blocked"
                    last_summary = "The user requested review without submitting. Stopped before submission."
                    stop_batch = True
                    break
                policy_name = {"press": "press_key", "select": "click", "fill": "type"}.get(item.op, item.op)
                pol = evaluate_policy(policy_name, policy_args, safety_mode=safety_mode, intent=intent)
                if pol.action == "block" or (pol.action == "confirm" and (not on_confirm or not await asyncio.to_thread(on_confirm, pol.explanation, item.op, policy_args))):
                    final_state = "blocked" if pol.action == "block" else "denied"
                    last_summary = pol.explanation
                    stop_batch = True
                    break
                if cancel_event and cancel_event.is_set():
                    final_state = "cancelled"
                    stop_batch = True
                    break

                if item.op == "navigate" and item.value:
                    if surface.worker.is_paused:
                        break
                    nav_url = item.value.strip()
                    if not nav_url.startswith(("http://", "https://", "file://")):
                        nav_url = f"https://{nav_url}"
                    await surface.worker.navigate(nav_url)
                    history.append(f"navigate({nav_url})")
                    verified_steps.append({"op": "navigate", "label": f"navigate {nav_url[:64]}", "args": {"url": nav_url}, "evidence": "navigated"})
                    actions_executed += 1
                    break  # DOM changed — re-observe before next call!

                if item.op == "fill":
                    mapped_op = "fill"
                elif item.op == "press":
                    mapped_op = "press_key"
                else:
                    mapped_op = item.op

                bound = await surface.resolve(
                    obs,
                    Intent(
                        op=mapped_op,
                        target_id=item.target_id,
                        args={"value": item.value} if item.value is not None else {},
                    ),
                )
                receipt = await surface.perform(bound, lease)
                actions_executed += 1
                history.append(f"{item.op}({item.target_id or item.value or ''})->{receipt.status}")
                cand_name = str(candidate.get("name") or "")[:80]
                is_password_field = "password" in cand_name.lower() or "password" in str(candidate.get("role") or "").lower()
                is_step_verified = receipt.data.get("verified") is True or receipt.data.get("readback_match") is True
                if is_step_verified:
                    step_args: dict[str, Any] = {}
                    if item.value is not None and not is_password_field:
                        step_args["value"] = str(item.value)[:120]
                    verified_steps.append(
                        {
                            "op": item.op,
                            "label": (item.reason or f"{item.op} {cand_name}").strip()[:120],
                            "target_name": cand_name or None,
                            "args": step_args,
                            "evidence": "verified",
                        }
                    )
                elif receipt.status == "rejected":
                    failed_steps.append(
                        {
                            "op": item.op,
                            "target_name": cand_name or None,
                            "detail": str(receipt.detail or "rejected")[:180],
                        }
                    )
                self._emit(
                    {
                        "v": 2,
                        "type": "effect_observed",
                        "run_id": run_id,
                        "revision": self._active_revision,
                        "seq": self._next_seq(),
                        "surface_id": surface.binding.surface_id,
                        "epoch": surface.binding.instance_epoch,
                        "action_id": receipt.action_id,
                        "frame_id": obs.frame_id,
                        "predicate": item.op,
                        "result": "verified" if receipt.data.get("verified") is True or receipt.data.get("readback_match") is True else ("rejected" if receipt.status == "rejected" else "unknown"),
                        "evidence_id": f"ev_{uuid.uuid4().hex[:8]}",
                        "detail": item.reason or receipt.detail,
                    }
                )
                if receipt.status == "uncertain":
                    final_state = "partial"
                    last_summary = "An action might have been issued. Verify its result before continuing."
                    stop_batch = True
                    break
                if receipt.status == "rejected":
                    break

            if stop_batch and final_state in ("succeeded", "needs_user", "cancelled", "blocked", "denied", "partial"):
                break

        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        final_url = ""
        try:
            final_url = str(surface.worker._page.url) if surface.worker._page else ""
        except Exception:
            pass

        return {
            "state": final_state,
            "ok": final_state == "succeeded",
            "completed": final_state == "succeeded",
            "summary": last_summary or f"Stopped after {total_turns} turn(s) in Agent Browser.",
            "surface_id": surface.binding.surface_id,
            "isolation": "independent",
            "url": final_url,
            "turns": total_turns,
            "actions_executed": actions_executed,
            "execution_ms": elapsed_ms,
            "telemetry": last_telemetry,
            "verified_steps": verified_steps[:12],
            "failed_steps": failed_steps[:8],
        }

    def close(self) -> None:
        if self._surface is not None and self._loop is not None and not self._loop.is_closed():
            try:
                fut = asyncio.run_coroutine_threadsafe(self._surface.close(), self._loop)
                fut.result(timeout=4.0)
            except Exception:
                pass
            self._surface = None
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._loop.stop)
