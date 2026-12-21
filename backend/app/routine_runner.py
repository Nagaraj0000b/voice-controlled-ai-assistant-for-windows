"""Deterministic One-Voice Routine Runner (v1.2.0).

Executes saved multi-step `Routine` sequences locally in <1s through `Win32Controller`
and `BrowserExtensionBridge` with zero LLM round-trips, enforcing:
- `evaluate_policy(...)` safety checks before every step (confirming high-stakes steps).
- `InputArbiter` human-input priority and instant `cancel_event` / emergency-stop checks.
- Optional per-step `fallback_goal` calling `gemini-3.5-flash-lite` Computer Use ONLY
  when a deterministic Win32/UIA/DOM step misses.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

from .browser_ext_bridge import BrowserExtensionBridge
from .computer_use_agent import ComputerUseAgent
from .input_arbiter import InputArbiter
from .memory_store import MemoryStore, Routine, RoutineStep
from .policy import SafetyMode, evaluate_policy
from .schemas import (
    ClickUiElementArgs,
    FocusWindowArgs,
    KeyboardHotkeyArgs,
    KeyboardTypeArgs,
    LaunchAppArgs,
    OpenUrlArgs,
    UiaSetValueArgs,
    WebSearchArgs,
)
from .win32_controller import Win32Controller


class RoutineRunner:
    """Executes persisted deterministic multi-step routines safely with optional CU fallback."""

    def __init__(
        self,
        *,
        controller: Win32Controller,
        memory: MemoryStore,
        browser_ext: BrowserExtensionBridge | None = None,
        computer_use: ComputerUseAgent | None = None,
        arbiter: InputArbiter | None = None,
    ) -> None:
        self._controller = controller
        self._memory = memory
        self._browser_ext = browser_ext
        self._computer_use = computer_use
        self._arbiter = arbiter

    def _interruptible_wait(self, ms: int, cancel_event: threading.Event | None) -> bool:
        secs = max(0.0, min(10.0, float(ms) / 1000.0))
        deadline = time.perf_counter() + secs
        while time.perf_counter() < deadline:
            if self._controller._abort_event.is_set() or (cancel_event and cancel_event.is_set()):
                return False
            time.sleep(min(0.05, max(0.0, deadline - time.perf_counter())))
        return not (self._controller._abort_event.is_set() or (cancel_event and cancel_event.is_set()))

    def _execute_step(self, step: RoutineStep, *, cancel_event: threading.Event | None) -> dict[str, Any]:
        kind = step.kind
        args = dict(step.args or {})

        if kind == "launch_app":
            return self._controller.launch_app(LaunchAppArgs.model_validate(args))
        if kind == "focus_window":
            return self._controller.focus_window(FocusWindowArgs.model_validate(args))
        if kind == "open_url":
            parsed = OpenUrlArgs.model_validate(args)
            if self._browser_ext is not None and self._browser_ext.is_connected and parsed.url.lower().startswith(("http://", "https://")):
                ext_res = self._browser_ext.navigate_tab_sync(parsed.url, same_tab=parsed.same_tab)
                if ext_res.get("ok"):
                    return {"opened": True, "url": parsed.url, "same_tab": parsed.same_tab, "via": "extension"}
            return self._controller.open_url(parsed)
        if kind == "web_search":
            parsed_ws = WebSearchArgs.model_validate(args)
            if self._browser_ext is not None and self._browser_ext.is_connected and parsed_ws.same_tab:
                from urllib.parse import quote_plus
                q_enc = quote_plus(parsed_ws.query)
                urls = {
                    "google": f"https://www.google.com/search?q={q_enc}",
                    "youtube": f"https://www.youtube.com/results?search_query={q_enc}",
                    "bing": f"https://www.bing.com/search?q={q_enc}",
                    "duckduckgo": f"https://duckduckgo.com/?q={q_enc}",
                    "github": f"https://github.com/search?q={q_enc}",
                }
                u = urls.get(parsed_ws.engine, urls["google"])
                ext_res = self._browser_ext.navigate_tab_sync(u, same_tab=True)
                if ext_res.get("ok"):
                    return {"opened": True, "url": u, "same_tab": True, "via": "extension"}
            return self._controller.web_search(parsed_ws)
        if kind == "browser_switch_tab":
            if self._browser_ext is not None and self._browser_ext.is_connected:
                res = self._browser_ext.switch_tab_sync(
                    tab_id=args.get("tab_id"),
                    query=args.get("query"),
                )
                if res.get("ok"):
                    return res
                raise ValueError(str(res.get("error") or "Tab not found."))
            # Graceful Win32 fallback when extension isn't connected
            return self._controller.focus_window(FocusWindowArgs(title_or_process=str(args.get("query") or "chrome")))
        if kind == "browser_act":
            if self._browser_ext is None or not self._browser_ext.is_connected:
                raise RuntimeError("Browser Companion Extension is not connected.")
            act = str(args.get("action") or "click")
            op = "dom_click" if act == "click" else "dom_type"
            res = self._browser_ext.dom_act_sync(
                op,
                tab_id=args.get("tab_id"),
                ref=args.get("ref"),
                target=args.get("target") or ("search" if act == "search" else None),
                selector=args.get("selector"),
                text=args.get("text"),
                press_enter=True if act == "search" else bool(args.get("press_enter", False)),
                clear_first=bool(args.get("clear_first", True)),
            )
            if not res.get("ok"):
                raise ValueError(str(res.get("error") or "browser_act failed."))
            return res
        if kind == "click_ui_element":
            return self._controller.click_ui_element(ClickUiElementArgs.model_validate(args))
        if kind == "uia_set_value":
            return self._controller.uia_set_value(UiaSetValueArgs.model_validate(args))
        if kind == "keyboard_hotkey":
            return self._controller.keyboard_hotkey(KeyboardHotkeyArgs.model_validate(args))
        if kind == "keyboard_type":
            return self._controller.keyboard_type(KeyboardTypeArgs.model_validate(args))
        if kind == "wait":
            ms = int(args.get("ms") or int(float(args.get("seconds", 0.5)) * 1000))
            if not self._interruptible_wait(ms, cancel_event):
                raise RuntimeError("Routine cancelled during wait.")
            return {"waited_ms": ms}
        raise ValueError(f"Unsupported routine step kind: {kind}")

    def run(
        self,
        routine: Routine,
        *,
        api_key: str | None = None,
        safety_mode: SafetyMode = "tiered",
        cancel_event: threading.Event | None = None,
        on_step: Callable[[dict[str, Any]], None] | None = None,
        on_confirm: Callable[[str, str, dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        """Execute `routine` deterministically and return a structured execution report."""
        started = time.perf_counter()
        total = len(routine.steps)
        step_reports: list[dict[str, Any]] = []
        completed_steps = 0
        fallback_used = 0

        for idx, step in enumerate(routine.steps, start=1):
            if self._controller._abort_event.is_set() or (cancel_event and cancel_event.is_set()):
                return {
                    "ok": False,
                    "state": "cancelled",
                    "routine_id": routine.id,
                    "routine_name": routine.name,
                    "completed_steps": completed_steps,
                    "total_steps": total,
                    "fallback_used": fallback_used,
                    "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
                    "steps": step_reports,
                    "summary": f"Routine '{routine.name}' cancelled before step {idx}.",
                }

            # Honor Skydive physical human-input preemption between steps
            if self._arbiter is not None and self._arbiter.is_preempted:
                wait_st = self._arbiter.wait_if_preempted(cancel_event=cancel_event, max_wait_s=30.0)
                if wait_st != "resumed":
                    return {
                        "ok": False,
                        "state": "cancelled" if wait_st == "cancelled" else "partial",
                        "routine_id": routine.id,
                        "routine_name": routine.name,
                        "completed_steps": completed_steps,
                        "total_steps": total,
                        "fallback_used": fallback_used,
                        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
                        "steps": step_reports,
                        "summary": f"Routine '{routine.name}' paused because you took physical control.",
                    }

            label = step.label or step.kind
            if on_step:
                on_step(
                    {
                        "step": idx,
                        "max_steps": total,
                        "phase": "acting",
                        "action": step.kind,
                        "intent": f"[{routine.name}] {label}",
                        "mode": "routine",
                    }
                )

            # Enforce unified safety policy on every routine step
            pol = evaluate_policy(
                step.kind,
                step.args,
                safety_mode=safety_mode,
                intent=f"Routine '{routine.name}': {label}",
            )
            if pol.action == "block":
                step_reports.append({"step": idx, "kind": step.kind, "ok": False, "status": "blocked", "error": pol.explanation})
                return {
                    "ok": False,
                    "state": "blocked",
                    "routine_id": routine.id,
                    "routine_name": routine.name,
                    "completed_steps": completed_steps,
                    "total_steps": total,
                    "fallback_used": fallback_used,
                    "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
                    "steps": step_reports,
                    "summary": f"Step {idx} blocked by safety policy: {pol.explanation}",
                }
            if pol.action == "confirm":
                approved = bool(on_confirm(pol.explanation, step.kind, step.args)) if on_confirm else False
                if not approved:
                    step_reports.append({"step": idx, "kind": step.kind, "ok": False, "status": "denied", "error": pol.explanation})
                    return {
                        "ok": False,
                        "state": "denied",
                        "routine_id": routine.id,
                        "routine_name": routine.name,
                        "completed_steps": completed_steps,
                        "total_steps": total,
                        "fallback_used": fallback_used,
                        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
                        "steps": step_reports,
                        "summary": f"Routine '{routine.name}' stopped: user declined step {idx}.",
                    }

            step_t0 = time.perf_counter()
            try:
                if step.kind == "computer_use_step":
                    goal_txt = str(step.args.get("goal") or step.fallback_goal or step.label).strip()
                    if not self._computer_use or not api_key or not goal_txt:
                        raise RuntimeError("Computer Use fallback requires an active Gemini API key and goal.")
                    cu_out = self._computer_use.run(
                        goal=goal_txt,
                        api_key=api_key,
                        safety_mode=safety_mode,
                        max_steps=min(8, int(step.args.get("max_steps", 6))),
                        arbiter=self._arbiter,
                        cancel_event=cancel_event,
                        on_step=on_step,
                        on_confirm=on_confirm,
                    )
                    fallback_used += 1
                    if not cu_out.ok:
                        raise RuntimeError(cu_out.summary)
                    res_data = cu_out.to_dict()
                else:
                    res_data = self._execute_step(step, cancel_event=cancel_event)
                completed_steps += 1
                step_reports.append(
                    {
                        "step": idx,
                        "kind": step.kind,
                        "label": label,
                        "ok": True,
                        "via": "deterministic" if step.kind != "computer_use_step" else "computer_use",
                        "ms": round((time.perf_counter() - step_t0) * 1000.0, 2),
                        "result": res_data,
                    }
                )
            except Exception as exc:
                # Optional automatic fallback to gemini-3.5-flash-lite CU if a deterministic step misses!
                if step.fallback_goal and self._computer_use and api_key:
                    cu_out = self._computer_use.run(
                        goal=step.fallback_goal,
                        api_key=api_key,
                        safety_mode=safety_mode,
                        max_steps=6,
                        arbiter=self._arbiter,
                        cancel_event=cancel_event,
                        on_step=on_step,
                        on_confirm=on_confirm,
                    )
                    fallback_used += 1
                    if cu_out.ok:
                        completed_steps += 1
                        step_reports.append(
                            {
                                "step": idx,
                                "kind": step.kind,
                                "label": label,
                                "ok": True,
                                "via": "computer_use_fallback",
                                "ms": round((time.perf_counter() - step_t0) * 1000.0, 2),
                                "result": cu_out.to_dict(),
                            }
                        )
                        continue
                step_reports.append(
                    {
                        "step": idx,
                        "kind": step.kind,
                        "label": label,
                        "ok": False,
                        "optional": step.optional,
                        "ms": round((time.perf_counter() - step_t0) * 1000.0, 2),
                        "error": str(exc)[:220],
                    }
                )
                if not step.optional:
                    return {
                        "ok": False,
                        "state": "partial" if completed_steps > 0 else "failed",
                        "routine_id": routine.id,
                        "routine_name": routine.name,
                        "completed_steps": completed_steps,
                        "total_steps": total,
                        "fallback_used": fallback_used,
                        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
                        "steps": step_reports,
                        "summary": f"Routine '{routine.name}' failed at step {idx} ({label}): {str(exc)[:180]}",
                    }

            if idx < total and step.delay_ms > 0:
                if not self._interruptible_wait(step.delay_ms, cancel_event):
                    return {
                        "ok": False,
                        "state": "cancelled",
                        "routine_id": routine.id,
                        "routine_name": routine.name,
                        "completed_steps": completed_steps,
                        "total_steps": total,
                        "fallback_used": fallback_used,
                        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
                        "steps": step_reports,
                        "summary": f"Routine '{routine.name}' cancelled after step {idx}.",
                    }

        self._memory.record_routine_run(routine.id)
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return {
            "ok": True,
            "state": "succeeded",
            "routine_id": routine.id,
            "routine_name": routine.name,
            "completed_steps": completed_steps,
            "total_steps": total,
            "fallback_used": fallback_used,
            "elapsed_ms": elapsed_ms,
            "steps": step_reports,
            "summary": f"Ran routine '{routine.name}' ({completed_steps}/{total} steps in {elapsed_ms:.0f} ms).",
        }
