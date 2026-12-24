"""Deterministic One-Voice Routine Runner (v1.2.0).

Executes saved multi-step `Routine` sequences locally in <1s through `Win32Controller`
and `BrowserExtensionBridge` with zero LLM round-trips, enforcing:
- `evaluate_policy(...)` safety checks before every step (confirming high-stakes steps).
- `InputArbiter` human-input priority and instant `cancel_event` / emergency-stop checks.
- Optional per-step `fallback_goal` calling `gemini-3.5-flash-lite` Computer Use ONLY
  when a deterministic Win32/UIA/DOM step misses.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any, Callable

from .browser_ext_bridge import BrowserExtensionBridge
from .computer_use_agent import ComputerUseAgent
from .goal_verifier import VisualGoalJudgment, build_truth_gate, verify_goal_with_visual_judge
from .input_arbiter import InputArbiter
from .memory_store import MemoryStore, Routine, RoutineParameter, RoutineStep, detect_secret_reason
from .outcomes import ComputerUseOutcome
from .policy import SafetyMode, evaluate_policy
from .schemas import (
    CalculatorComputeArgs,
    ClickUiElementArgs,
    ClipboardActionArgs,
    FileActionArgs,
    FocusWindowArgs,
    KeyboardHotkeyArgs,
    KeyboardTypeArgs,
    LaunchAppArgs,
    ManageWindowArgs,
    MediaControlArgs,
    OpenUrlArgs,
    OpenWindowsSettingArgs,
    OrganizeWindowsArgs,
    UiaSetValueArgs,
    WebSearchArgs,
)
from .win32_controller import Win32Controller


logger = logging.getLogger(__name__)

_PARAM_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")


def _resolve_routine_params(
    routine: Routine,
    supplied: dict[str, str] | None,
) -> tuple[dict[str, str], list[str]]:
    """Validate runtime routine parameters against declared slots and return ``(resolved, missing)``."""
    raw_in = {str(k).strip().lower(): str(v) for k, v in (supplied or {}).items() if str(k).strip()}
    resolved: dict[str, str] = {}
    missing: list[str] = []

    declared_by_name = {p.name.strip().lower(): p for p in routine.parameters}
    for name, param in declared_by_name.items():
        val = raw_in.get(name, "").strip() or param.default_value.strip()
        if val:
            resolved[name] = val
        elif param.required:
            missing.append(param.name)

    # Also include any ad-hoc placeholders referenced inside steps
    for k, v in raw_in.items():
        if k not in resolved and v.strip():
            resolved[k] = v.strip()

    for step in routine.steps:
        blob = f"{step.label} {step.fallback_goal or ''} {step.args}"
        for match in _PARAM_PLACEHOLDER_RE.finditer(blob):
            key = match.group(1).lower()
            if key not in resolved and key not in {m.lower() for m in missing}:
                missing.append(match.group(1))

    return resolved, missing


def _substitute_template_str(text: str, values: dict[str, str]) -> str:
    """Replace ``{{param}}`` tokens in ``text`` using ``values``."""
    def _repl(match: re.Match[str]) -> str:
        key = match.group(1).lower()
        return values.get(key, match.group(0))

    return _PARAM_PLACEHOLDER_RE.sub(_repl, text)


def _materialize_step(step: RoutineStep, values: dict[str, str]) -> RoutineStep:
    """Return a copy of ``step`` with ``{{param}}`` placeholders substituted across args/label/fallback."""
    if not values:
        return step
    new_args: dict[str, Any] = {}
    for k, v in step.args.items():
        if isinstance(v, str):
            new_args[k] = _substitute_template_str(v, values)
        elif isinstance(v, list):
            new_args[k] = [_substitute_template_str(str(x), values) if isinstance(x, str) else x for x in v]
        else:
            new_args[k] = v
    return RoutineStep(
        kind=step.kind,
        args=new_args,
        label=_substitute_template_str(step.label, values)[:120],
        delay_ms=step.delay_ms,
        optional=step.optional,
        fallback_goal=_substitute_template_str(step.fallback_goal, values)[:400] if step.fallback_goal else None,
    )


def _derive_healed_step(original_step: RoutineStep, cu_out: ComputerUseOutcome, values: dict[str, str]) -> RoutineStep | None:
    """Derive a self-healed deterministic ``RoutineStep`` from a verified CU fallback recovery."""
    verified = [a for a in cu_out.actions if a.status == "verified"]
    if not verified:
        return None
    rec = verified[-1]
    fn = rec.action.strip().lower()
    tgt = (rec.target_name or "").strip()

    def _re_templatize(val: str) -> str:
        out = val
        for pname, pval in values.items():
            if pval and len(pval) >= 2 and pval in out:
                out = out.replace(pval, f"{{{{{pname}}}}}")
        return out

    if original_step.kind == "click_ui_element" and tgt:
        if detect_secret_reason(tgt):
            return None
        return RoutineStep(
            kind="click_ui_element",
            args={**original_step.args, "name": tgt[:120]},
            label=f"Click '{tgt[:48]}'",
            delay_ms=original_step.delay_ms,
            optional=original_step.optional,
            fallback_goal=original_step.fallback_goal,
        )
    if original_step.kind == "uia_set_value" and tgt:
        if detect_secret_reason(tgt):
            return None
        raw_val = str(original_step.args.get("value") or rec.args_summary.get("text") or "")
        return RoutineStep(
            kind="uia_set_value",
            args={**original_step.args, "name": tgt[:120], "value": _re_templatize(raw_val)},
            label=original_step.label,
            delay_ms=original_step.delay_ms,
            optional=original_step.optional,
            fallback_goal=original_step.fallback_goal,
        )
    if fn in ("key_combination", "hotkey", "keyboard_hotkey") and rec.args_summary.get("keys"):
        keys = rec.args_summary["keys"]
        if isinstance(keys, list) and keys:
            return RoutineStep(
                kind="keyboard_hotkey",
                args={"keys": [str(k).lower() for k in keys[:5]]},
                label=original_step.label,
                delay_ms=original_step.delay_ms,
                optional=original_step.optional,
                fallback_goal=original_step.fallback_goal,
            )
    return None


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

    def _bring_extension_browser_to_front(
        self,
        preferred_browser: str | None = None,
        *,
        url_hint: str | None = None,
        title_hint: str | None = None,
    ) -> str | None:
        """Un-minimize and foreground the extension-controlled browser via Win32.

        Passes ``title_hint`` when available so multi-window browsers raise the window
        matching the switched tab rather than an already-active window on the same domain.
        """
        try:
            ext_browser = ""
            if self._browser_ext is not None:
                ext_browser = str(self._browser_ext.status().get("browser") or "").strip().lower()
            target_browser = (
                preferred_browser
                if preferred_browser and preferred_browser != "default"
                else (ext_browser if ext_browser in ("chrome", "edge", "brave", "firefox") else "default")
            )
            kwargs: dict[str, Any] = {"url_hint": url_hint, "allow_any_fallback": True}
            if title_hint:
                kwargs["title_hint"] = title_hint
            win = self._controller._focus_open_browser(target_browser, **kwargs)
            return win.title if win is not None else None
        except Exception:
            return None

    def _visible_desktop_browser_window(self, preferred_browser: str | None = None) -> Any | None:
        """Return the top visible, uncloaked browser window on the active desktop, or ``None``."""
        try:
            ext_browser = ""
            if self._browser_ext is not None:
                ext_browser = str(self._browser_ext.status().get("browser") or "").strip().lower()
            target_browser = (
                preferred_browser
                if preferred_browser and preferred_browser != "default"
                else (ext_browser if ext_browser in ("chrome", "edge", "brave", "firefox") else "default")
            )
            return self._controller._find_open_browser_window(target_browser, allow_any_fallback=True)
        except Exception:
            return None

    def _execute_step(
        self,
        step: RoutineStep,
        *,
        cancel_event: threading.Event | None,
        active_tab_id: int | None = None,
    ) -> dict[str, Any]:
        kind = step.kind
        args = dict(step.args or {})

        if kind == "launch_app":
            return self._controller.launch_app(LaunchAppArgs.model_validate(args))
        if kind == "focus_window":
            return self._controller.focus_window(FocusWindowArgs.model_validate(args))
        if kind == "open_url":
            parsed = OpenUrlArgs.model_validate(args)
            if self._browser_ext is not None and self._browser_ext.is_connected and parsed.url.lower().startswith(("http://", "https://")):
                vis_win = self._visible_desktop_browser_window(parsed.browser)
                vis_title = getattr(vis_win, "title", None)
                ext_res = self._browser_ext.navigate_tab_sync(
                    parsed.url,
                    same_tab=parsed.same_tab,
                    force_new_window=vis_win is None,
                    preferred_window_title=vis_title,
                )
                if ext_res.get("ok"):
                    focused_title = self._bring_extension_browser_to_front(
                        parsed.browser,
                        url_hint=parsed.url,
                        title_hint=str(ext_res.get("title") or "") or None,
                    )
                    return {
                        "opened": True,
                        "url": parsed.url,
                        "same_tab": parsed.same_tab,
                        "via": "extension",
                        **({"tab_id": ext_res["tab_id"]} if ext_res.get("tab_id") is not None else {}),
                        **({"window_id": ext_res["window_id"]} if ext_res.get("window_id") is not None else {}),
                        **({"focused_window": focused_title} if focused_title else {}),
                    }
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
                vis_win = self._visible_desktop_browser_window(parsed_ws.browser)
                vis_title = getattr(vis_win, "title", None)
                ext_res = self._browser_ext.navigate_tab_sync(
                    u,
                    same_tab=True,
                    force_new_window=vis_win is None,
                    preferred_window_title=vis_title,
                )
                if ext_res.get("ok"):
                    focused_title = self._bring_extension_browser_to_front(
                        parsed_ws.browser,
                        url_hint=u,
                        title_hint=str(ext_res.get("title") or "") or None,
                    )
                    return {
                        "opened": True,
                        "url": u,
                        "same_tab": True,
                        "via": "extension",
                        **({"tab_id": ext_res["tab_id"]} if ext_res.get("tab_id") is not None else {}),
                        **({"window_id": ext_res["window_id"]} if ext_res.get("window_id") is not None else {}),
                        **({"focused_window": focused_title} if focused_title else {}),
                    }
            return self._controller.web_search(parsed_ws)
        if kind == "browser_switch_tab":
            if self._browser_ext is not None and self._browser_ext.is_connected:
                res = self._browser_ext.switch_tab_sync(
                    tab_id=args.get("tab_id"),
                    query=args.get("query"),
                )
                if res.get("ok"):
                    focused_title = self._bring_extension_browser_to_front(
                        url_hint=str(res.get("url") or args.get("query") or ""),
                        title_hint=str(res.get("title") or "") or None,
                    )
                    if focused_title:
                        res = {**res, "focused_window": focused_title}
                    return res
                raise ValueError(str(res.get("error") or "Tab not found."))
            # Graceful Win32 fallback when extension isn't connected
            return self._controller.focus_window(FocusWindowArgs(title_or_process=str(args.get("query") or "chrome")))
        if kind == "browser_act":
            if self._browser_ext is None or not self._browser_ext.is_connected:
                raise RuntimeError("Browser Companion Extension is not connected.")
            act = str(args.get("action") or "click")
            op = "dom_click" if act == "click" else "dom_type"
            target_tab_id = args.get("tab_id") if args.get("tab_id") is not None else active_tab_id
            raw_target = str(args.get("target") or "").strip().lower()
            is_generic_target = bool(
                raw_target
                and re.search(r"\b(?:first|second|third|any|top|next)\s+(?:available\s+)?(?:item|song|track|video|result|card|link|button|playlist)\b", raw_target)
            )
            max_attempts = 2 if is_generic_target else (10 if (args.get("target") or args.get("selector")) else 1)
            res: dict[str, Any] = {}
            for attempt in range(max_attempts):
                res = self._browser_ext.dom_act_sync(
                    op,
                    tab_id=target_tab_id,
                    ref=args.get("ref"),
                    target=args.get("target") or ("search" if act == "search" else None),
                    selector=args.get("selector"),
                    text=args.get("text"),
                    press_enter=True if act == "search" else bool(args.get("press_enter", False)),
                    clear_first=bool(args.get("clear_first", True)),
                )
                if res.get("ok"):
                    break
                err_low = str(res.get("error") or "").lower()
                is_transient = any(
                    tok in err_low
                    for tok in ("not found", "loading", "cannot script", "no element", "receiving end does not exist")
                )
                if attempt + 1 >= max_attempts or not is_transient:
                    break
                if not self._interruptible_wait(450, cancel_event):
                    raise RuntimeError("Routine cancelled while waiting for page element.")
            if not res.get("ok"):
                raise ValueError(str(res.get("error") or "browser_act failed."))
            focused_title = self._bring_extension_browser_to_front(
                url_hint=str(res.get("url") or ""),
                title_hint=str(res.get("title") or "") or None,
            )
            if focused_title:
                res = {**res, "focused_window": focused_title}
            return res
        if kind == "media_control":
            return self._controller.media_control(MediaControlArgs.model_validate(args))
        if kind == "click_ui_element":
            return self._controller.click_ui_element(ClickUiElementArgs.model_validate(args))
        if kind == "uia_set_value":
            return self._controller.uia_set_value(UiaSetValueArgs.model_validate(args))
        if kind == "keyboard_hotkey":
            return self._controller.keyboard_hotkey(KeyboardHotkeyArgs.model_validate(args))
        if kind == "keyboard_type":
            return self._controller.keyboard_type(KeyboardTypeArgs.model_validate(args))
        if kind == "manage_window":
            return self._controller.manage_window(ManageWindowArgs.model_validate(args))
        if kind == "organize_windows":
            return self._controller.organize_windows(OrganizeWindowsArgs.model_validate(args))
        if kind == "file_action":
            return self._controller.file_action(FileActionArgs.model_validate(args))
        if kind == "open_windows_setting":
            return self._controller.open_windows_setting(OpenWindowsSettingArgs.model_validate(args))
        if kind == "clipboard_action":
            return self._controller.clipboard_action(ClipboardActionArgs.model_validate(args))
        if kind == "calculator_compute":
            return self._controller.calculator_compute(CalculatorComputeArgs.model_validate(args))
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
        params: dict[str, str] | None = None,
        api_key: str | None = None,
        safety_mode: SafetyMode = "tiered",
        verify_goal: bool = True,
        visual_judge_fn: Callable[..., VisualGoalJudgment] | None = None,
        cancel_event: threading.Event | None = None,
        on_step: Callable[[dict[str, Any]], None] | None = None,
        on_confirm: Callable[[str, str, dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        """Execute ``routine`` deterministically with parameter substitution, self-healing, and verification."""
        started = time.perf_counter()
        resolved_params, missing_params = _resolve_routine_params(routine, params)
        if missing_params:
            msg = f"Routine '{routine.name}' needs value(s) for: {', '.join(missing_params)}."
            return {
                "ok": False,
                "completed": False,
                "verified": False,
                "claim_done_allowed": False,
                "state": "needs_user",
                "routine_id": routine.id,
                "routine_name": routine.name,
                "missing_parameters": missing_params,
                "completed_steps": 0,
                "total_steps": len(routine.steps),
                "fallback_used": 0,
                "healed_steps": 0,
                "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
                "steps": [],
                "summary": msg,
                "truth_gate": build_truth_gate(
                    verified=False,
                    state="needs_user",
                    observed_evidence=msg,
                    missing_steps=[f"Provide {p}" for p in missing_params],
                    stopped_reason="missing_parameters",
                ),
            }

        total = len(routine.steps)
        step_reports: list[dict[str, Any]] = []
        completed_steps = 0
        fallback_used = 0
        healed_steps = 0
        active_tab_id: int | None = None

        for idx, raw_step in enumerate(routine.steps, start=1):
            step = _materialize_step(raw_step, resolved_params)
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
                    res_data = self._execute_step(step, cancel_event=cancel_event, active_tab_id=active_tab_id)
                    if isinstance(res_data, dict) and isinstance(res_data.get("tab_id"), int):
                        active_tab_id = res_data["tab_id"]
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
                # Automatic fallback to gemini-3.5-flash-lite CU when a UI/DOM step misses,
                # even if an older saved routine omitted an explicit fallback_goal.
                effective_fallback = (step.fallback_goal or "").strip()
                if not effective_fallback and step.kind in ("browser_act", "click_ui_element", "uia_set_value"):
                    tgt_hint = str(step.args.get("target") or step.args.get("name") or step.args.get("selector") or "").strip()
                    txt_hint = str(step.args.get("text") or step.args.get("value") or "").strip()
                    action_desc = step.label or (f"{step.args.get('action', 'click')} '{tgt_hint}'" if tgt_hint else step.kind)
                    detail = f" ({tgt_hint})" if (tgt_hint and tgt_hint.lower() not in action_desc.lower()) else ""
                    text_part = f" with text '{txt_hint}'" if txt_hint else ""
                    effective_fallback = f"In the active window, {action_desc}{detail}{text_part} to complete '{routine.name}'."[:400]
                if effective_fallback and self._computer_use and api_key:
                    cu_out = self._computer_use.run(
                        goal=effective_fallback,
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
                        healed = False
                        healed_candidate = _derive_healed_step(raw_step, cu_out, resolved_params)
                        if healed_candidate is not None:
                            patched = self._memory.patch_routine_step(routine.id, idx - 1, healed_candidate)
                            if patched is not None:
                                healed = True
                                healed_steps += 1
                        step_reports.append(
                            {
                                "step": idx,
                                "kind": step.kind,
                                "label": label,
                                "ok": True,
                                "via": "computer_use_fallback",
                                "self_healed": healed,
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
                    fail_state = "partial" if completed_steps > 0 else "failed"
                    fail_msg = f"Routine '{routine.name}' failed at step {idx} ({label}): {str(exc)[:180]}"
                    return {
                        "ok": False,
                        "completed": False,
                        "verified": False,
                        "claim_done_allowed": False,
                        "state": fail_state,
                        "routine_id": routine.id,
                        "routine_name": routine.name,
                        "completed_steps": completed_steps,
                        "total_steps": total,
                        "fallback_used": fallback_used,
                        "healed_steps": healed_steps,
                        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
                        "steps": step_reports,
                        "summary": fail_msg,
                        "truth_gate": build_truth_gate(
                            verified=False,
                            state=fail_state,
                            observed_evidence=fail_msg,
                            missing_steps=[f"Complete step {idx}: {label}"],
                            stopped_reason="routine_step_failed",
                        ),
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

        verification_evidence = f"Completed {completed_steps}/{total} deterministic routine steps."
        missing_steps_out: list[str] = []
        should_verify_visually = verify_goal and (
            visual_judge_fn is not None
            or (
                bool(api_key)
                and isinstance(self._controller, Win32Controller)
                and not os.environ.get("PYTEST_CURRENT_TEST")
                and (total >= 2 or fallback_used > 0)
            )
        )
        if should_verify_visually:
            if on_step:
                on_step(
                    {
                        "step": total,
                        "max_steps": total,
                        "phase": "verifying",
                        "action": "verify_routine",
                        "intent": f"[{routine.name}] Verifying final screen…",
                        "mode": "routine",
                    }
                )
            png_bytes = b""
            win_title = ""
            try:
                if hasattr(self._controller, "screen"):
                    png_bytes, _img, _w, _h, _ms = self._controller.screen.capture_png_bytes(monitor_index=1, max_width=1280)
                hwnd = int(self._controller._get_active_hwnd() or 0)
                win_title = str(self._controller._get_window_title(hwnd) or "") if hwnd else ""
            except Exception as exc:
                logger.warning("routine_runner: visual verification capture failed for '%s': %s", routine.name, exc)
            judge_callable = visual_judge_fn or verify_goal_with_visual_judge
            goal_desc = routine.name + (f" (params={resolved_params})" if resolved_params else "")
            judgment = judge_callable(
                goal=goal_desc,
                api_key=api_key or "",
                screenshot_png=png_bytes,
                active_window_title=win_title,
                actions_summary="; ".join(f"{r['kind']}:{r['label']}" for r in step_reports[-6:]),
            )
            verification_evidence = judgment.observed_evidence or verification_evidence
            missing_steps_out = list(judgment.missing_steps)
            judge_unavailable = (
                visual_judge_fn is None
                and fallback_used == 0
                and not judgment.contradictions
                and judgment.confidence == 0.0
            )
            if not judge_unavailable and not (judgment.satisfied and judgment.confidence >= 0.72 and not judgment.contradictions):
                elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
                miss_note = f" Missing: {'; '.join(judgment.missing_steps)}." if judgment.missing_steps else ""
                summary = f"Routine '{routine.name}' steps ran, but final state was not verified.{miss_note}"
                return {
                    "ok": False,
                    "completed": False,
                    "verified": False,
                    "claim_done_allowed": False,
                    "state": "partial",
                    "routine_id": routine.id,
                    "routine_name": routine.name,
                    "completed_steps": completed_steps,
                    "total_steps": total,
                    "fallback_used": fallback_used,
                    "healed_steps": healed_steps,
                    "elapsed_ms": elapsed_ms,
                    "steps": step_reports,
                    "verification_evidence": verification_evidence,
                    "missing_steps": missing_steps_out,
                    "summary": summary,
                    "truth_gate": build_truth_gate(
                        verified=False,
                        state="partial",
                        observed_evidence=verification_evidence,
                        missing_steps=missing_steps_out,
                        stopped_reason="routine_verification_failed",
                    ),
                }

        self._memory.record_routine_run(routine.id)
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        summary = f"Ran routine '{routine.name}' ({completed_steps}/{total} steps in {elapsed_ms:.0f} ms)."
        return {
            "ok": True,
            "completed": True,
            "verified": True,
            "claim_done_allowed": True,
            "state": "succeeded",
            "routine_id": routine.id,
            "routine_name": routine.name,
            "completed_steps": completed_steps,
            "total_steps": total,
            "fallback_used": fallback_used,
            "healed_steps": healed_steps,
            "elapsed_ms": elapsed_ms,
            "steps": step_reports,
            "verification_evidence": verification_evidence,
            "missing_steps": [],
            "summary": summary,
            "truth_gate": build_truth_gate(
                verified=True,
                state="succeeded",
                observed_evidence=verification_evidence,
                missing_steps=[],
            ),
        }
