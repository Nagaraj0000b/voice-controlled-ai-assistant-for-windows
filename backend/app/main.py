"""FastAPI + WebSocket local Windows Control Bridge + static Pill UI host (v0.5.0).

Implements Astra Master Plan Phases 0-5:
- Phase 0: Truthful canonical `ToolExecutionResult` (`ok == completed == (state == "succeeded")`),
  zero raw exception leaks, and allowlisted `cu.jsonl` tracing.
- Phase 1: Single desktop mutation lease (`RunManager`), transactional SQLite `ActionLedger`,
  pre-execution backend `evaluate_policy`, per-launch 256-bit `BridgeAuthorizer`, Windows DPAPI
  `CredentialVault` (`/api/credentials`), scoped owner cancellation, and explicit emergency re-arm.
- Phase 2: Unified `providers/` adapter (`generate` control, `generate_ref`, `interactions` with
  explicit server-storage consent, `vision` fallback) with single retry owner.
- Phase 4: Control `v:2` sequenced events (`computer_use_accepted`, `computer_use_progress`,
  `run_heartbeat`, `computer_use_confirm`, `steer_computer_use`, `get_run` replay/snapshot),
  15-minute `TaskCheckpointStore`, and `agent_status`/`agent_stop`/`agent_steer` tools.
- Phase 5: Vector multi-stroke canvas drawing (`mouse_draw_strokes`) & managed browser driver hook.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import uuid

from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from .auth_service import mint_ephemeral_token, validate_key_and_list_voices
from .desktop_session import ensure_dpi_awareness
from .hotkeys import GlobalHotkeyManager

ensure_dpi_awareness()

from .ai_drawing_engine import (
    compile_plan_to_strokes,
    detect_paint_canvas_rect,
    generate_drawing_plan,
    render_plan_to_image,
)
from .app_inspector import AppIntrospector
from .bridge_auth import BridgeAuthorizer, CredentialVault, default_appdata_dir
from . import APP_NAME, APP_SLUG
from .browser_agent import AgentBrowserController
from .browser_worker import probe_playwright_available
from .router import select_execution_route
from .canvas import CanvasRegistration, score_drawn_ink
from .canvas_registry import CanvasRegistry
from .computer_use_agent import (
    COMPUTER_USE_MODEL_CASCADE,
    DEFAULT_COMPUTER_USE_MODEL,
    ComputerUseAgent,
)
from .demo_recorder import DemoRecorder
from .effect_broker import authorize_effect, reduce_direct_tool_result
from .events import RunEventHub
from .experience_learner import (
    SessionProcessRecorder,
    capture_user_correction,
    classify_tool_error_lesson,
    compile_browser_trajectory_to_playbook,
    compile_cu_outcome_to_playbook,
    compile_recorded_steps_to_routine_steps,
    compile_session_trace_to_playbook,
    distill_failure_reflection,
    extract_domain,
    extract_midrun_recovery_lessons,
    mine_recent_trace_errors,
    sanitize_args_for_memory,
)
from .app_catalog import (
    detect_ambiguous_candidates,
    discover_all_installed_apps,
    introspect_window_identity,
    resolve_lnk_metadata,
    search_installed_apps,
)
from .browser_ext_bridge import BrowserExtensionBridge
from .geometry import RectPx
from .goal_verifier import build_truth_gate
from .input_arbiter import InputArbiter, PreemptTrigger
from .memory_store import (
    AppBindingUpsertRequest,
    ErrorLessonUpsertRequest,
    MemoryResetScope,
    MemoryStore,
    MemoryUpsertRequest,
    PlaybookStep,
    PlaybookUpsertRequest,
    RoutineParameter,
    RoutineStep,
    RoutineUpsertRequest,
    UserPreferences,
)
from .voice_approval import (
    VoiceApprovalClassifyRequest,
    classify_voice_approval,
)
from .outcomes import extract_provider_diagnostic, scrub_sensitive_text
from .policy import evaluate_policy
from .privacy_shield import PrivacyShield, PrivacyShieldConfig
from .deep_thinker import run_deep_think
from .quick_reader import quick_read
from .rea_bridge import ReaBridge, probe_re_tools
from .routine_runner import RoutineRunner
from .run_manager import MUTATING_TOOLS, RunManager, compute_digest
from .surfaces import SurfaceRegistry
from .schemas import (
    AgentStatusArgs,
    AgentSteerArgs,
    AgentStopArgs,
    AppManageArgs,
    BrowserActArgs,
    BrowserReadPageArgs,
    BrowserTabsArgs,
    BrowserTaskArgs,
    CaptureScreenArgs,
    ClickUiElementArgs,
    ClipboardActionArgs,
    CloseWindowArgs,
    ComputerUseArgs,
    DrawInCanvasArgs,
    DrawOnScreenArgs,
    EphemeralTokenRequest,
    EphemeralTokenResponse,
    FileActionArgs,
    FocusWindowArgs,
    GetCursorInfoArgs,
    GetSystemInfoArgs,
    InspectAppCapabilitiesArgs,
    InspectUiArgs,
    KeyboardHotkeyArgs,
    KeyboardTypeArgs,
    CalculatorComputeArgs,
    LaunchAppArgs,
    ListWindowsArgs,
    ManageWindowArgs,
    MediaControlArgs,
    MemoryManageArgs,
    MouseClickArgs,
    MouseMoveDragArgs,
    MouseScrollArgs,
    OpenUrlArgs,
    OpenWindowsSettingArgs,
    OrganizeWindowsArgs,
    DeepThinkArgs,
    QuickReadScreenArgs,
    RecordCorrectionArgs,
    RoutineManageArgs,
    RunCommandArgs,
    ScreenStreamConfig,
    SetOverlayThemeArgs,
    StoreCredentialRequest,
    SystemPowerArgs,
    TeachTaskArgs,
    ToolExecutionRequest,
    ToolExecutionResult,
    UiaSetValueArgs,
    VoicesResponse,
    WebSearchArgs,
    is_destructive_tool,
)
from .schemas import is_safe_app_uri
from .screen_capture import ScreenCaptureService
from .screen_overlay import ScreenOverlayService
from .session_logger import (
    ClientDebugEventBatch,
    LiveReportQuery,
    MAX_CLIENT_BODY_BYTES,
    SessionDebugRecorder,
)
from .strokes import MouseDrawStrokesArgs, execute_stroke_batch
from .task_store import TaskCheckpointStore
from .win32_controller import Win32Controller, resolve_app_executable
from .workflows import CreateWorkflowRequest, WorkflowStore

BRIDGE_VERSION = "1.14.0"
FRONTEND_DIST_DIR = Path(__file__).resolve().parents[2] / "frontend" / "dist"


class BridgeRuntime:
    """Central v1.0.0 runtime owning controller, RunManager lease, MemoryStore, InputArbiter, and AppIntrospector."""

    def __init__(self) -> None:
        port_env = os.environ.get("PILL_BRIDGE_PORT")
        bound_port = int(port_env) if (port_env and port_env.isdigit()) else None
        self.authorizer = BridgeAuthorizer(bound_port=bound_port)
        self.vault = CredentialVault()
        self.memory = MemoryStore()
        self.rea_bridge = ReaBridge()
        self.privacy_shield = PrivacyShield()
        self.session_log = SessionDebugRecorder(
            blocked_url_checker=lambda url: self.privacy_shield.is_url_blocked(url)[0]
        )
        self.screen = ScreenCaptureService(privacy_shield=self.privacy_shield)
        self.browser_ext = BrowserExtensionBridge(privacy_shield=self.privacy_shield)
        self.overlay = ScreenOverlayService()
        self.run_manager = RunManager()
        self.arbiter = InputArbiter(
            on_preempt=self._handle_user_preempt,
            on_resume=self._handle_user_resume,
            on_double_esc=self._handle_double_esc,
            on_shortcut=self._handle_global_hotkey,
            mouse_cooldown_ms=750,
            auto_resume_keyboard=True,
        )
        self.controller = Win32Controller(
            screen_service=self.screen,
            overlay_service=self.overlay,
            input_guard=self.run_manager.input_guard,
            input_arbiter=self.arbiter,
            memory=self.memory,
        )
        self.privacy_shield.set_uia_engine(self.controller.uia)
        self.app_inspector = AppIntrospector(self.controller, self.memory, rea_bridge=self.rea_bridge)
        self.events = RunEventHub()
        self.tasks = TaskCheckpointStore()
        self.surfaces = SurfaceRegistry()
        self.canvases = CanvasRegistry()
        self.workflows = WorkflowStore()
        self.browser_agent = AgentBrowserController(url_blocked=lambda url: self.privacy_shield.is_url_blocked(url)[0])
        self.browser_agent.set_emitter(self._emit_async_event)
        self.computer_use = ComputerUseAgent(self.controller, ledger=self.run_manager.ledger)
        self.routine_runner = RoutineRunner(
            controller=self.controller,
            memory=self.memory,
            browser_ext=self.browser_ext,
            computer_use=self.computer_use,
            arbiter=self.arbiter,
        )
        self.clients: set[WebSocket] = set()
        self._ws_owners: dict[WebSocket, str] = {}
        self._ws_send_locks: dict[WebSocket, asyncio.Lock] = {}
        self._direct_cancel_lock = threading.Lock()
        self._direct_cancel_events: dict[tuple[str, str], threading.Event] = {}
        self.loop: asyncio.AbstractEventLoop | None = None
        self.hotkeys = GlobalHotkeyManager(on_hotkey=self._handle_global_hotkey)
        self.process_recorder = SessionProcessRecorder()
        self.demo_recorder = DemoRecorder(
            controller=self.controller,
            memory=self.memory,
            arbiter=self.arbiter,
            privacy_shield=self.privacy_shield,
            browser_ext=self.browser_ext,
            on_update=self._handle_demo_update,
        )
        self._last_log_analysis: dict[str, Any] | None = None
        self._steer_lock = threading.Lock()
        self._steer_queue: dict[str, list[str]] = {}
        self._steer_hints: dict[str, list[str]] = {}
        self._err_lock = threading.Lock()
        self._recent_errors: list[dict[str, Any]] = []
        self.apply_preferences(self.memory.get_preferences())

    def record_tool_error(self, tool_name: str, error: str, execution_ms: float = 0.0) -> None:
        """Record a sanitized tool failure in memory + local `tool_errors.jsonl` for instant debugging."""
        from datetime import datetime, timezone
        import json as _json
        from .bridge_auth import default_appdata_dir

        entry = {
            "ts_utc": datetime.now(timezone.utc).isoformat(),
            "tool": tool_name,
            "ms": round(execution_ms, 1),
            "error": scrub_sensitive_text(error, max_len=240),
        }
        with self._err_lock:
            self._recent_errors.append(entry)
            if len(self._recent_errors) > 25:
                self._recent_errors = self._recent_errors[-25:]
        try:
            err_file = default_appdata_dir() / "tool_errors.jsonl"
            with err_file.open("a", encoding="utf-8") as fh:
                fh.write(_json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass
        self.session_log.record(
            source="tool",
            level="error",
            event="tool_error",
            data={"tool": tool_name, "execution_ms": round(execution_ms, 1), "error": entry["error"]},
        )

    def build_debug_runtime_snapshot(self) -> dict[str, Any]:
        """Collect non-sensitive live runtime metadata for debug bundle headers.

        Returns
        -------
        dict[str, Any]
            Sanitized snapshot containing version, monitors, model/route defaults,
            Privacy Shield status, browser extension status, arbiter/emergency state,
            and recent error counts — never credentials or raw media.
        """
        prefs = self.memory.get_preferences()
        try:
            monitors = [m.model_dump() for m in self.screen.list_monitors()]
        except Exception:
            monitors = []
        try:
            browser_ok, browser_msg = probe_playwright_available()
        except Exception:
            browser_ok, browser_msg = False, "probe_error"
        return {
            "bridge_version": BRIDGE_VERSION,
            "protocol_version": 2,
            "monitors": monitors,
            "connected_ws_clients": len(self.clients),
            "emergency_stopped": self.run_manager.input_guard.is_emergency_stopped,
            "input_arbiter": {
                "hooks_installed": self.arbiter.get_state().hooks_installed,
                "preempted": self.arbiter.is_preempted,
            },
            "agent_browser_available": browser_ok,
            "agent_browser_note": browser_msg,
            "browser_ext": {
                "connected": bool(self.browser_ext.status().get("connected")),
                "browser": self.browser_ext.status().get("browser"),
                "tab_count": self.browser_ext.status().get("tab_count"),
                "ext_version": self.browser_ext.status().get("ext_version"),
            },
            "privacy_shield": self.privacy_shield.status(),
            "action_speed": prefs.action_speed,
            "keep_focus_mode": prefs.keep_focus_mode,
            "preferred_browser": prefs.preferred_browser,
            "memory_stats": self.memory.stats(),
            "session_debug": self.session_log.status(),
        }

    def apply_preferences(self, prefs: UserPreferences) -> None:
        """Apply persisted user preferences to the live controller and overlay services."""
        self.controller.set_action_speed(prefs.action_speed)
        self.controller.set_show_ghost_cursor(prefs.show_ghost_cursor)
        self.overlay.set_theme(
            bg_color=prefs.overlay_bg_color,
            text_color=prefs.overlay_text_color,
            accent_color=prefs.overlay_accent_color,
        )
        self.privacy_shield.update_config(
            PrivacyShieldConfig(
                enabled=prefs.privacy_shield_enabled,
                mask_password_fields=prefs.privacy_mask_passwords,
                mask_incognito_windows=prefs.privacy_mask_incognito,
                redaction_mode=prefs.privacy_redaction_mode,
                blocked_processes=list(prefs.privacy_blocked_processes),
                blocked_title_keywords=list(prefs.privacy_blocked_title_keywords),
                blocked_domains=list(prefs.privacy_blocked_domains),
            )
        )

    def _handle_user_preempt(self, trigger: PreemptTrigger) -> None:
        self.session_log.record(
            source="hotkey",
            level="info",
            event="user_preempted",
            data={
                "trigger": trigger,
                "requires_explicit_resume": self.arbiter.get_state().requires_explicit_resume,
            },
        )
        self._emit_async_event(
            {
                "v": 2,
                "type": "user_preempted",
                "trigger": trigger,
                "requires_explicit_resume": self.arbiter.get_state().requires_explicit_resume,
            }
        )

    def _handle_user_resume(self, reason: str) -> None:
        self.session_log.record(source="hotkey", level="info", event="user_resumed", data={"reason": reason})
        self._emit_async_event({"v": 2, "type": "user_resumed", "reason": reason})

    def _handle_double_esc(self) -> None:
        """Skydive Double-Esc soft stop: cancels the active task immediately without latching emergency stop."""
        act = self.run_manager.get_active()
        self.session_log.record(
            source="hotkey",
            level="warn",
            event="double_esc_stop",
            run_id=act.run_id if act else None,
        )
        if act and not act.finalized:
            self.run_manager.cancel_run(act.owner_id, run_id=act.run_id)
        if self.controller.input_guard is not None:
            self.controller.input_guard.release_all_owned()
        self.overlay.clear_agent_cursor()
        self._emit_async_event(
            {
                "v": 2,
                "type": "double_esc_stop",
                "run_id": act.run_id if act else None,
            }
        )

    def _handle_demo_update(self, payload: dict[str, Any]) -> None:
        self.session_log.record(
            source="teach",
            level="info",
            event="teach_status",
            data={
                "recording": bool(payload.get("recording")),
                "step_count": payload.get("step_count"),
                "task_name": payload.get("task_name"),
            },
        )
        self._emit_async_event({"v": 2, "type": "teach_status", **payload})

    def rescan_installed_apps(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """Discover installed Windows apps and synchronize them into the SQLite Installed Apps Map."""
        discovered = discover_all_installed_apps(force_refresh=force_refresh, limit=400)
        sync_stats = self.memory.sync_installed_apps(discovered, prune_missing=bool(discovered))
        return {
            "ok": True,
            **sync_stats,
            "stats": self.memory.stats(),
        }

    def analyze_error_logs(self) -> dict[str, Any]:
        """Mine recent RunTrace JSONL logs into reliability metrics and recurring error lessons."""
        report = mine_recent_trace_errors(self.memory)
        self._last_log_analysis = report
        return report

    def _execute_app_manage(self, parsed: AppManageArgs) -> dict[str, Any]:
        """Execute Teach-by-Demonstration app binding, installed-app search, listing, or deletion.

        Parameters
        ----------
        parsed:
            Validated ``AppManageArgs`` payload.

        Returns
        -------
        dict[str, Any]
            Structured result dictionary suitable for both WS tool responses and REST endpoints.
        """
        act = parsed.action
        if act == "rescan_installed":
            return self.rescan_installed_apps(force_refresh=True)

        if act == "list":
            items = self.memory.list_app_bindings(limit=50)
            return {"bindings": [b.model_dump() for b in items], "count": len(items), "stats": self.memory.stats()}

        if act == "delete":
            target_key = (
                parsed.id_or_alias
                or parsed.canonical_name
                or parsed.query
                or (parsed.aliases[0] if parsed.aliases else "")
            ).strip()
            if not target_key:
                raise ValueError("Provide 'id_or_alias' (or 'canonical_name') to delete an app binding.")
            removed = self.memory.delete_app_binding(target_key)
            return {"deleted": removed, "target": target_key, "stats": self.memory.stats()}

        if act == "search_installed":
            q = (parsed.query or parsed.canonical_name or parsed.title_or_process or "").strip()
            installed_hits = search_installed_apps(q, limit=10) if q else []
            open_wins = self.controller.list_windows(ListWindowsArgs(filter_query=q or None, max_results=15))
            existing_binding = self.memory.resolve_app_binding(q) if q else None
            return {
                "query": q,
                "learned_binding": existing_binding.model_dump() if existing_binding else None,
                "installed": [
                    {
                        "score": score,
                        "display_name": app.display_name,
                        "launch_kind": app.launch_kind,
                        "launch_target": app.launch_target,
                        "process_name": app.process_name,
                        "resolved_exe_path": app.resolved_exe_path,
                        "source": app.source,
                    }
                    for score, app in installed_hits
                ],
                "open_windows": [
                    {
                        "hwnd": w.hwnd,
                        "title": w.title,
                        "process_name": w.process_name,
                        "executable_path": w.executable_path,
                        "is_active": w.is_active,
                    }
                    for w in open_wins
                ],
                "count": len(installed_hits),
            }

        if act == "bind_window":
            all_wins = self.controller.list_windows(ListWindowsArgs(max_results=50))
            target_win = None
            if parsed.hwnd is not None:
                target_win = next((w for w in all_wins if w.hwnd == parsed.hwnd), None)
                if target_win is None:
                    raise ValueError(f"No visible window with hwnd={parsed.hwnd} found.")
            elif parsed.from_cursor:
                try:
                    cur = self.controller.get_cursor_info()
                    px, py = int(cur.get("pixel_x", 0)), int(cur.get("pixel_y", 0))
                    for w in all_wins:
                        if not w.is_minimized and w.left <= px < (w.left + w.width) and w.top <= py < (w.top + w.height):
                            if not Win32Controller._is_own_overlay_window(w.title):
                                target_win = w
                                break
                except Exception:
                    target_win = None
            elif parsed.title_or_process and parsed.title_or_process.strip():
                needle = parsed.title_or_process.strip().lower()
                target_win = next(
                    (
                        w
                        for w in all_wins
                        if needle == w.title.lower() or needle == w.process_name.lower()
                    ),
                    None,
                ) or next(
                    (
                        w
                        for w in all_wins
                        if needle in w.title.lower()
                        or needle in w.process_name.lower()
                        or needle in w.executable_path.lower()
                    ),
                    None,
                )
                if target_win is None:
                    raise ValueError(f"No visible window matching '{parsed.title_or_process}' found to bind.")

            if target_win is None:
                active_hwnd = self.controller._get_active_hwnd()
                target_win = next(
                    (w for w in all_wins if w.hwnd == active_hwnd and not Win32Controller._is_own_overlay_window(w.title)),
                    None,
                ) or next((w for w in all_wins if not Win32Controller._is_own_overlay_window(w.title)), None)
            if target_win is None:
                raise ValueError("No open target window found on the desktop to bind.")

            identity = introspect_window_identity(
                target_win.hwnd,
                pid=target_win.pid,
                title=target_win.title,
                process_name=target_win.process_name,
            )
            canonical_name = (
                (parsed.canonical_name or "").strip()
                or (parsed.aliases[0].strip() if parsed.aliases else "")
                or identity.matched_shortcut_name
                or identity.suggested_window_title_hint
                or identity.process_name
            )
            aliases = [a.strip() for a in parsed.aliases if a and a.strip()] or [canonical_name]
            launch_kind = parsed.launch_kind or identity.suggested_launch_kind
            launch_target = (parsed.launch_target or "").strip() or identity.suggested_launch_target
            title_hint = (
                parsed.window_title_hint.strip()
                if parsed.window_title_hint is not None
                else identity.suggested_window_title_hint
            )
            binding_req = AppBindingUpsertRequest(
                canonical_name=canonical_name[:120],
                aliases=aliases[:12],
                launch_kind=launch_kind,
                launch_target=launch_target,
                launch_args=identity.suggested_launch_args,
                process_name=identity.process_name,
                exe_path=identity.exe_path,
                aumid=identity.aumid,
                window_class=identity.window_class,
                window_title_hint=title_hint[:160],
                source="demonstration",
                replace_aliases=parsed.replace_aliases,
            )
            saved, err = self.memory.upsert_app_binding(binding_req)
            if err is not None or saved is None:
                raise ValueError(err or "App binding rejected.")
            return {
                "saved": True,
                "binding": saved.model_dump(),
                "captured_window": identity.model_dump(),
                "stats": self.memory.stats(),
            }

        # act == "bind_installed"
        if parsed.launch_target and parsed.launch_target.strip():
            raw_lt = parsed.launch_target.strip()
            inferred_kind = parsed.launch_kind
            if inferred_kind is None:
                if raw_lt.lower().endswith(".lnk"):
                    inferred_kind = "shortcut"
                elif is_safe_app_uri(raw_lt):
                    inferred_kind = "app_uri"
                elif "!" in raw_lt and not Path(raw_lt).exists():
                    inferred_kind = "aumid"
                else:
                    inferred_kind = "executable"

            exe_path = ""
            proc_name = ""
            launch_args: list[str] = []
            working_dir = ""
            aumid = ""
            final_target = raw_lt
            if inferred_kind == "shortcut":
                meta = resolve_lnk_metadata(raw_lt)
                exe_path = meta.target_path if meta.target_path.lower().endswith(".exe") else ""
                proc_name = Path(exe_path).name if exe_path else ""
                launch_args = list(meta.arguments)
                working_dir = meta.working_dir
            elif inferred_kind == "aumid":
                aumid = raw_lt
            elif inferred_kind == "executable":
                resolved_exe = resolve_app_executable(raw_lt)
                final_target = resolved_exe or raw_lt
                exe_path = final_target
                proc_name = Path(final_target).name

            canonical_name = (
                (parsed.canonical_name or "").strip()
                or (parsed.aliases[0].strip() if parsed.aliases else "")
                or Path(final_target).stem
            )
            aliases = [a.strip() for a in parsed.aliases if a and a.strip()] or [canonical_name]
            binding_req = AppBindingUpsertRequest(
                canonical_name=canonical_name[:120],
                aliases=aliases[:12],
                launch_kind=inferred_kind,
                launch_target=final_target,
                launch_args=launch_args,
                working_dir=working_dir,
                process_name=proc_name,
                exe_path=exe_path,
                aumid=aumid,
                window_title_hint=(parsed.window_title_hint or "").strip()[:160],
                source="manual",
                replace_aliases=parsed.replace_aliases,
            )
            saved, err = self.memory.upsert_app_binding(binding_req)
            if err is not None or saved is None:
                raise ValueError(err or "App binding rejected.")
            return {"saved": True, "binding": saved.model_dump(), "stats": self.memory.stats()}

        q = (parsed.query or parsed.canonical_name or (parsed.aliases[0] if parsed.aliases else "")).strip()
        if not q:
            raise ValueError("Provide 'query' or 'launch_target' for app_manage(action='bind_installed').")
        hits = search_installed_apps(q, limit=6)
        if not hits:
            raise ValueError(
                f"No installed app matching '{q}' was found. Ask the user to open it once and call app_manage(action='bind_window')."
            )
        if detect_ambiguous_candidates(hits):
            return {
                "saved": False,
                "ambiguous": True,
                "query": q,
                "candidates": [
                    {
                        "score": score,
                        "display_name": app.display_name,
                        "launch_kind": app.launch_kind,
                        "launch_target": app.launch_target,
                        "process_name": app.process_name,
                        "source": app.source,
                    }
                    for score, app in hits[:5]
                ],
                "hint": "Multiple installed apps match. Re-call app_manage(action='bind_installed') with an explicit launch_target, or use bind_window on the open app.",
            }

        best_app = hits[0][1]
        canonical_name = (parsed.canonical_name or best_app.display_name).strip()
        aliases = [a.strip() for a in parsed.aliases if a and a.strip()] or [canonical_name]
        binding_req = AppBindingUpsertRequest(
            canonical_name=canonical_name[:120],
            aliases=aliases[:12],
            launch_kind=best_app.launch_kind,
            launch_target=best_app.launch_target,
            launch_args=best_app.launch_args,
            working_dir=best_app.working_dir,
            process_name=best_app.process_name,
            exe_path=best_app.resolved_exe_path,
            aumid=best_app.aumid,
            window_title_hint=(parsed.window_title_hint or best_app.display_name).strip()[:160],
            source="discovered",
            replace_aliases=parsed.replace_aliases,
        )
        saved, err = self.memory.upsert_app_binding(binding_req)
        if err is not None or saved is None:
            raise ValueError(err or "App binding rejected.")
        return {"saved": True, "binding": saved.model_dump(), "stats": self.memory.stats()}

    def _bring_extension_browser_to_front(
        self,
        preferred_browser: str | None = None,
        *,
        url_hint: str | None = None,
        title_hint: str | None = None,
    ) -> str | None:
        """Un-minimize and foreground the browser window controlled by the MV3 extension via Win32.

        Why
        ---
        On Windows 11, Chrome's MV3 `chrome.windows.update(..., { focused: true })` is
        frequently blocked by Windows Foreground Lock when the browser is minimized,
        leaving the requested tab open inside a still-minimized taskbar window.
        Passing ``title_hint`` ensures multi-window browsers raise the exact window
        containing the switched tab rather than re-focusing an already-active sibling
        window that merely shares the same domain token (e.g. ``"youtube"``).

        Parameters
        ----------
        preferred_browser:
            Explicit browser name (e.g. ``chrome``, ``edge``, ``brave``) or ``default``.
        url_hint:
            Optional target URL used as a secondary ranking signal.
        title_hint:
            Optional tab title returned by the extension (highest ranking signal).

        Returns
        -------
        str | None
            Focused window title if a browser window was brought to the foreground, else ``None``.
        """
        try:
            ext_browser = str(self.browser_ext.status().get("browser") or "").strip().lower()
            target_browser = (
                preferred_browser
                if preferred_browser and preferred_browser != "default"
                else (ext_browser if ext_browser in ("chrome", "edge", "brave", "firefox") else "default")
            )
            kwargs: dict[str, Any] = {"url_hint": url_hint, "allow_any_fallback": True}
            if title_hint:
                kwargs["title_hint"] = title_hint
            win = self.controller._focus_open_browser(target_browser, **kwargs)
            return win.title if win is not None else None
        except Exception:
            return None

    def _visible_desktop_browser_window(self, preferred_browser: str | None = None) -> Any | None:
        """Return the top visible, uncloaked browser window on the active desktop, or ``None``."""
        try:
            ext_browser = str(self.browser_ext.status().get("browser") or "").strip().lower()
            target_browser = (
                preferred_browser
                if preferred_browser and preferred_browser != "default"
                else (ext_browser if ext_browser in ("chrome", "edge", "brave", "firefox") else "default")
            )
            return self.controller._find_open_browser_window(target_browser, allow_any_fallback=True)
        except Exception:
            return None

    def _has_visible_desktop_browser(self, preferred_browser: str | None = None) -> bool:
        """Return True when at least one visible, uncloaked browser window exists on the active desktop."""
        return self._visible_desktop_browser_window(preferred_browser) is not None

    @staticmethod
    def _normalize_tab_base_title(title: str) -> str:
        """Normalize a tab/window title by stripping leading notification counts like '(3) '."""
        return re.sub(r"^\(\d+\+?\)\s*", "", title.strip()).strip()

    def _window_matches_tab_hint(
        self,
        window_title: str,
        *,
        title_hint: str | None = None,
        url_hint: str | None = None,
    ) -> bool:
        """Return True when ``window_title`` strictly matches the target tab's title or URL."""
        title_clean = (window_title or "").strip()
        if not title_clean:
            return False
        raw_hint = (title_hint or "").strip()
        is_url_hint = bool(
            raw_hint
            and not any(ch.isspace() for ch in raw_hint)
            and re.match(r"^(?:https?://)?[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/|\?|#|$)", raw_hint, re.IGNORECASE)
        )
        has_title_hint = bool(raw_hint) and not is_url_hint and not self.controller._is_placeholder_browser_title(raw_hint)
        url_tokens = self.controller._extract_url_hint_tokens(url_hint)
        if self.controller._is_placeholder_browser_title(title_clean) and (has_title_hint or url_tokens):
            return False
        if not has_title_hint and not url_tokens:
            return True
        if has_title_hint:
            norm_win = self._normalize_tab_base_title(self.controller._strip_browser_title_suffix(title_clean))
            norm_hint = self._normalize_tab_base_title(self.controller._strip_browser_title_suffix(raw_hint))
            if norm_win == norm_hint:
                return True
            # Chrome truncates long Win32 window titles with an ellipsis ('…' or '...').
            is_truncated_win = norm_win.endswith(("…", "..."))
            win_prefix = norm_win.rstrip("….").strip() if is_truncated_win else norm_win
            if is_truncated_win and len(win_prefix) >= 20 and norm_hint.startswith(win_prefix):
                return True
            # Prevent single-word brand titles like 'YouTube' from matching distinct sibling apps
            # like 'YouTube Music' (or 'Google' matching 'Google Docs') in either direction.
            hint_words = re.findall(r"[a-z0-9]{2,}", norm_hint)
            win_words = re.findall(r"[a-z0-9]{2,}", win_prefix)
            if len(hint_words) <= 1 or len(win_words) <= 1:
                return bool(hint_words and win_words and hint_words == win_words)
            if norm_hint in norm_win or norm_win in norm_hint:
                return True
            stop = {"the", "and", "for", "with", "tab", "page", "google", "chrome", "microsoft", "edge", "brave", "firefox"}
            h_toks = [t for t in hint_words if t not in stop]
            w_toks = [t for t in win_words if t not in stop]
            w_set = set(win_words)
            if h_toks and all(t in w_set for t in h_toks):
                return True
            if is_truncated_win and len(w_toks) >= 2 and all(t in set(hint_words) for t in w_toks[:-1]):
                return True
            return False
        if url_tokens:
            low = title_clean.lower()
            # For product subdomains (e.g. music.youtube.com, docs.google.com), require the
            # subdomain token so the parent brand window ('YouTube') does not falsely match.
            if len(url_tokens) >= 2 and len(url_tokens[0]) >= 3:
                return url_tokens[0] in low
            if any(tok in low for tok in url_tokens):
                return True
        return False

    def _extension_focus_status(
        self,
        preferred_browser: str | None = None,
        *,
        url_hint: str | None = None,
        title_hint: str | None = None,
        verify_tab_match: bool = False,
    ) -> dict[str, Any]:
        """Bring the extension-controlled browser window to front and report truthful visibility metadata.

        Strategy
        --------
        - When Win32 confirms foreground focus, verify that the focused window actually matches
          the switched/acted tab when ``verify_tab_match=True`` so focusing an unrelated
          ``New Tab - Google Chrome`` window never masks a tab trapped in a hidden window.
        - When focus fails, inspect whether a visible/minimized window exists (Foreground Lock)
          versus only DWM-cloaked windows (another Windows 11 Virtual Desktop) versus none at all,
          so ``reduce_direct_tool_result`` and ``truth_gate`` never falsely claim success.
        """
        focused_title = self._bring_extension_browser_to_front(
            preferred_browser,
            url_hint=url_hint,
            title_hint=title_hint,
        )
        if not focused_title:
            # Chrome/Edge restoring from minimized via chrome.windows.update can take ~150ms
            # before DWM marks the window uncloaked; retry once before reporting focus loss.
            time.sleep(0.18)
            focused_title = self._bring_extension_browser_to_front(
                preferred_browser,
                url_hint=url_hint,
                title_hint=title_hint,
            )
        if focused_title:
            if verify_tab_match and not self._window_matches_tab_hint(
                focused_title, title_hint=title_hint, url_hint=url_hint
            ):
                return {
                    "window_ready": False,
                    "focus_acquired": False,
                    "tab_window_mismatch": True,
                    "focused_window": focused_title,
                    "focus_warning": (
                        f"Target tab is in a hidden or off-desktop browser window; "
                        f"the visible window '{focused_title}' does not match this tab."
                    ),
                }
            return {
                "window_ready": True,
                "focus_acquired": True,
                "focused_window": focused_title,
            }

        ext_browser = str(self.browser_ext.status().get("browser") or "").strip().lower()
        target_browser = (
            preferred_browser
            if preferred_browser and preferred_browser != "default"
            else (ext_browser if ext_browser in ("chrome", "edge", "brave", "firefox") else "default")
        )
        existing = None
        try:
            find_kwargs: dict[str, Any] = {"url_hint": url_hint, "allow_any_fallback": True}
            if title_hint:
                find_kwargs["title_hint"] = title_hint
            existing = self.controller._find_open_browser_window(target_browser, **find_kwargs)
        except Exception:
            existing = None

        if existing is not None:
            if verify_tab_match and not self._window_matches_tab_hint(
                existing.title, title_hint=title_hint, url_hint=url_hint
            ):
                return {
                    "window_ready": False,
                    "focus_acquired": False,
                    "tab_window_mismatch": True,
                    "focused_window": existing.title,
                    "focus_warning": (
                        f"Target tab is in a hidden or off-desktop browser window; "
                        f"the visible window '{existing.title}' does not match this tab."
                    ),
                }
            return {
                "window_ready": True,
                "focus_acquired": False,
                "focused_window": existing.title,
                "focus_warning": "Browser window is open, but Windows Foreground Lock kept it behind.",
            }

        cloaked: list[Any] = []
        try:
            cloaked = self.controller.list_cloaked_browser_windows(target_browser)
        except Exception:
            cloaked = []
        if cloaked:
            return {
                "window_ready": False,
                "focus_acquired": False,
                "cloaked_window_count": len(cloaked),
                "focus_warning": (
                    f"Browser tab is open, but {len(cloaked)} {target_browser} window(s) appear on another "
                    "Windows Virtual Desktop or are shell-cloaked. Press Win+Tab to switch desktops."
                ),
            }

        return {
            "window_ready": False,
            "focus_acquired": False,
            "focus_warning": "Browser extension reported success, but no visible browser window was found on the current desktop.",
        }

    def _ensure_extension_tab_visible(
        self,
        preferred_browser: str | None = None,
        *,
        tab_id: int | None = None,
        url_hint: str | None = None,
        title_hint: str | None = None,
        verify_tab_match: bool = False,
        allow_adopt: bool = True,
        settle_retries: int = 2,
    ) -> dict[str, Any]:
        """Focus the target extension tab's window, adopting into a new window only if truly hidden."""
        focus_meta = self._extension_focus_status(
            preferred_browser,
            url_hint=url_hint,
            title_hint=title_hint,
            verify_tab_match=verify_tab_match,
        )
        # Chrome's Win32 window state/title lags briefly behind tabs.create/tabs.update/tabs.switch
        # (especially while DWM is un-minimizing an existing Chrome window).
        # Poll briefly whenever the window isn't ready OR has a title mismatch before concluding
        # the tab is trapped in a hidden/off-desktop window and adopting it into a new window.
        for _ in range(max(0, settle_retries)):
            if focus_meta.get("window_ready") and not focus_meta.get("tab_window_mismatch"):
                return focus_meta
            time.sleep(0.15)
            focus_meta = self._extension_focus_status(
                preferred_browser,
                url_hint=url_hint,
                title_hint=title_hint,
                verify_tab_match=verify_tab_match,
            )
        if focus_meta.get("window_ready") and not focus_meta.get("tab_window_mismatch"):
            return focus_meta
        if not allow_adopt or not isinstance(tab_id, int) or tab_id <= 0:
            return focus_meta
        try:
            rescue = self.browser_ext.switch_tab_sync(tab_id=tab_id, adopt_new_window=True)
        except Exception:
            return focus_meta
        if not isinstance(rescue, dict) or not rescue.get("ok") or rescue.get("adopted_window") is not True:
            return focus_meta
        time.sleep(0.15)
        rescued_meta = self._extension_focus_status(
            preferred_browser,
            url_hint=url_hint,
            title_hint=str(rescue.get("title") or title_hint or "") or None,
            verify_tab_match=verify_tab_match,
        )
        if rescued_meta.get("window_ready"):
            rescued_meta["adopted_window"] = True
            if rescue.get("window_id") is not None:
                rescued_meta["window_id"] = rescue.get("window_id")
        return rescued_meta

    def _get_active_process_name(self) -> str:
        """Return the foreground process basename (e.g. `code.exe`) or empty string."""
        try:
            hwnd = self.controller._get_active_hwnd()
            if not hwnd:
                return ""
            import ctypes

            pid_v = ctypes.c_ulong(0)
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_v))
            return self.controller._get_process_name(int(pid_v.value))
        except Exception:
            return ""

    def _emit_async_event(self, payload: dict[str, Any]) -> None:
        if self.loop and not self.loop.is_closed():
            asyncio.run_coroutine_threadsafe(self.broadcast(payload), self.loop)

    def _handle_global_hotkey(self, action: str) -> None:
        self.session_log.record(
            source="hotkey",
            level="warn" if action == "emergency_stop" else "debug",
            event="global_hotkey",
            data={"action": action},
        )
        if action == "emergency_stop":
            self.cancel_direct_requests()
            self.run_manager.emergency_stop_global()
            self.controller.emergency_stop()
        if self.loop and not self.loop.is_closed():
            asyncio.run_coroutine_threadsafe(
                self.broadcast({"v": 2, "type": "hotkey", "action": action}),
                self.loop,
            )

    def register_direct_cancel_event(self, owner_id: str, request_id: str) -> threading.Event:
        """Create and store a per-request cancellation event for a direct confirmation wait.

        Parameters
        ----------
        owner_id:
            WebSocket session owner identifier.
        request_id:
            Unique identifier of the tool execution request awaiting confirmation.

        Returns
        -------
        threading.Event
            Event that will be set if the request, owner session, or emergency stop cancels it.
        """
        ev = threading.Event()
        with self._direct_cancel_lock:
            self._direct_cancel_events[(owner_id, request_id)] = ev
        return ev

    def clear_direct_cancel_event(self, owner_id: str, request_id: str) -> None:
        """Remove a direct request cancellation event once confirmation wait finishes."""
        with self._direct_cancel_lock:
            self._direct_cancel_events.pop((owner_id, request_id), None)

    def cancel_direct_requests(self, owner_id: str | None = None, request_id: str | None = None) -> int:
        """Signal cancellation for matching direct-tool confirmation waits.

        Parameters
        ----------
        owner_id:
            When provided, limits cancellation to this owner; when ``None``, cancels all
            in-flight direct confirmations (e.g. global emergency stop).
        request_id:
            Optional specific request ID to cancel when ``owner_id`` is also provided.

        Returns
        -------
        int
            Number of pending direct confirmation events signalled.
        """
        count = 0
        with self._direct_cancel_lock:
            for (o_id, r_id), ev in list(self._direct_cancel_events.items()):
                if owner_id is not None and o_id != owner_id:
                    continue
                if request_id is not None and r_id != request_id:
                    continue
                if not ev.is_set():
                    ev.set()
                    count += 1
        return count

    def build_active_ws_confirm_callback(
        self, request_id: str
    ) -> Callable[[str, str, dict[str, Any]], bool] | None:
        """Build a voice-confirmation callback bound to an active connected Pill WebSocket.

        Used by REST-triggered routine/playbook executions so confirmation-gated steps
        prompt the user hands-free through the Pill instead of silently auto-denying.
        Fails closed (returns ``None``) if no Pill WebSocket client is currently attached.

        Parameters
        ----------
        request_id:
            Correlation ID emitted on ``computer_use_confirm`` and ``computer_use_confirm_done``.

        Returns
        -------
        Callable[[str, str, dict[str, Any]], bool] | None
            Synchronous confirmation callback or ``None`` when no UI channel is available.
        """
        if not self.loop or self.loop.is_closed():
            return None
        ws: WebSocket | None = None
        owner_id: str | None = None
        for candidate in list(self.clients):
            cand_owner = self._ws_owners.get(candidate)
            if cand_owner:
                ws = candidate
                owner_id = cand_owner
                break
        if ws is None or owner_id is None:
            return None

        target_ws = ws
        target_owner = owner_id

        def _ws_on_confirm(explanation: str, action: str, args: dict[str, Any]) -> bool:
            if not self.loop or self.loop.is_closed() or target_ws not in self.clients:
                return False
            act_digest = compute_digest({"action": action, "args": args})
            conf = self.run_manager.create_confirmation(
                owner_id=target_owner,
                run_id=request_id,
                revision=1,
                action_digest=act_digest,
                ttl_seconds=45.0,
            )
            cancel_ev = self.register_direct_cancel_event(target_owner, request_id)
            try:
                asyncio.run_coroutine_threadsafe(
                    target_ws.send_json(
                        {
                            "v": 2,
                            "type": "computer_use_confirm",
                            "request_id": request_id,
                            "run_id": request_id,
                            "revision": 1,
                            "confirm_id": conf.confirm_id,
                            "action_id": act_digest[:12],
                            "action": action,
                            "target": action[:100],
                            "effect_preview": explanation,
                            "explanation": explanation,
                            "expires_in_ms": 45000,
                            "args": args,
                        }
                    ),
                    self.loop,
                )
                approved, _ = self.run_manager.wait_for_confirmation(conf, cancel_ev)
                if target_ws in self.clients and not self.loop.is_closed():
                    asyncio.run_coroutine_threadsafe(
                        target_ws.send_json(
                            {
                                "v": 2,
                                "type": "computer_use_confirm_done",
                                "request_id": request_id,
                                "confirm_id": conf.confirm_id,
                                "approved": approved,
                            }
                        ),
                        self.loop,
                    )
                return approved
            finally:
                self.clear_direct_cancel_event(target_owner, request_id)

        return _ws_on_confirm

    async def send_ws_json(self, ws: WebSocket, payload: dict[str, Any]) -> bool:
        """Serialize JSON frames per WebSocket connection so concurrent producers never race."""
        lock = self._ws_send_locks.get(ws)
        if lock is None:
            lock = asyncio.Lock()
            self._ws_send_locks[ws] = lock
        async with lock:
            try:
                await ws.send_json(payload)
                return True
            except Exception:
                return False

    async def broadcast(self, payload: dict[str, Any]) -> None:
        stale: list[WebSocket] = []
        for ws in list(self.clients):
            ok = await self.send_ws_json(ws, payload)
            if not ok:
                stale.append(ws)
        for ws in stale:
            self.clients.discard(ws)
            self._ws_owners.pop(ws, None)
            self._ws_send_locks.pop(ws, None)

    def push_steer(self, run_id: str, instruction: str) -> None:
        with self._steer_lock:
            self._steer_queue.setdefault(run_id, []).append(instruction)
            self._steer_hints.setdefault(run_id, []).append(scrub_sensitive_text(instruction, max_len=200))
        self.session_log.record(
            source="cu",
            level="info",
            event="steer_queued",
            run_id=run_id,
            data={"instruction_len": len(instruction)},
        )

    def pop_steer(self, run_id: str) -> str | None:
        with self._steer_lock:
            q = self._steer_queue.get(run_id)
            return q.pop(0) if q else None

    def pop_steer_hints(self, run_id: str) -> list[str]:
        with self._steer_lock:
            return self._steer_hints.pop(run_id, [])

    def _resolve_api_key(self, req: ToolExecutionRequest) -> str | None:
        if req.credential_id:
            found = self.vault.resolve(req.credential_id)
            if found:
                return found
        return req.api_key

    def execute_computer_use_sync(
        self,
        req: ToolExecutionRequest,
        *,
        owner_id: str = "local",
        websocket: WebSocket | None = None,
    ) -> ToolExecutionResult:
        """Run Computer Use under the single desktop mutation lease with v2 sequenced events."""
        started = time.perf_counter()

        try:
            parsed = ComputerUseArgs.model_validate(req.args)
        except ValidationError as exc:
            first_err = exc.errors()[0] if exc.errors() else {}
            loc = ".".join(str(p) for p in first_err.get("loc", ()))
            safe_msg = f"Invalid tool arguments{f' at {loc}' if loc else ''}: {first_err.get('msg', 'validation failed')}"
            return ToolExecutionResult(
                request_id=req.request_id,
                tool_name="computer_use",
                ok=False,
                execution_ms=round((time.perf_counter() - started) * 1000.0, 2),
                data={"state": "failed", "ok": False, "completed": False, "stopped_reason": "invalid_arguments", "summary": safe_msg},
                error=safe_msg,
            )

        api_key = self._resolve_api_key(req)
        if not api_key:
            safe_msg = "No API key credential available in backend memory for Computer Use."
            return ToolExecutionResult(
                request_id=req.request_id,
                tool_name="computer_use",
                ok=False,
                execution_ms=round((time.perf_counter() - started) * 1000.0, 2),
                data={"state": "failed", "ok": False, "completed": False, "stopped_reason": "missing_credential", "summary": safe_msg},
                error=safe_msg,
            )

        # If the same owner's prior run is already cancelling, wait briefly (<750ms) for its cleanup
        self.run_manager.wait_for_cancelling_release(owner_id, timeout_s=0.75)

        # Phase 1: Synchronous single-owner desktop mutation lease reservation BEFORE starting work!
        lease, lease_err, prior = self.run_manager.reserve_mutation(
            owner_id=owner_id,
            request_id=req.request_id,
            tool_name="computer_use",
            args_payload=parsed.model_dump(),
            deadline_seconds=150.0,
        )
        if lease is None:
            msg_map = {
                "busy": "Desktop mutation lease is busy with another active run.",
                "emergency_stopped": "Emergency stop is latched. Explicitly re-arm before running actions.",
                "request_id_conflict": "Request ID reused with different payload.",
                "duplicate_request": "Duplicate request already recorded.",
            }
            msg = msg_map.get(lease_err or "busy", "Could not acquire desktop lease.")
            return ToolExecutionResult(
                request_id=req.request_id,
                tool_name="computer_use",
                ok=False,
                execution_ms=round((time.perf_counter() - started) * 1000.0, 2),
                data={"state": "failed", "ok": False, "completed": False, "stopped_reason": lease_err, "summary": msg, "prior": prior},
                error=msg,
            )

        # Phase 4: Task checkpoint binding (supports follow-up continuity!)
        checkpoint = None
        if parsed.task_id:
            checkpoint = self.tasks.get(owner_id, parsed.task_id)
        if checkpoint is None and parsed.resume:
            compat = self.tasks.resolve_compatible(owner_id, active_hwnd=self.controller._get_active_hwnd())
            if len(compat) == 1:
                checkpoint = compat[0]
        if checkpoint is None:
            checkpoint = self.tasks.create(
                owner_id=owner_id,
                goal=parsed.goal,
                target_binding={"hwnd": self.controller._get_active_hwnd()},
            )

        self.events.open_run(owner_id=owner_id, request_id=req.request_id, run_id=lease.run_id, task_id=checkpoint.task_id)

        def _send_ws(payload: dict[str, Any]) -> None:
            if not websocket or not self.loop or self.loop.is_closed():
                return
            asyncio.run_coroutine_threadsafe(self.send_ws_json(websocket, payload), self.loop)

        accepted_ev = self.events.append(
            lease.run_id,
            {
                "type": "computer_use_accepted",
                "request_id": req.request_id,
                "task_id": checkpoint.task_id,
                "deadline_ms": 150000,
            },
            state="accepted",
        )
        self.session_log.record(
            source="cu",
            level="info",
            event="cu_accepted",
            run_id=lease.run_id,
            request_id=req.request_id,
            data={
                "task_id": checkpoint.task_id,
                "goal": scrub_sensitive_text(parsed.goal, max_len=160),
                "model": parsed.model or DEFAULT_COMPUTER_USE_MODEL,
                "provider": parsed.provider,
                "speed_mode": parsed.speed_mode,
                "safety_mode": req.safety_mode,
                "max_steps": parsed.max_steps,
            },
        )
        _send_ws(accepted_ev)

        # Heartbeat daemon emitting every 3s while run is active
        hb_stop = threading.Event()

        def _heartbeat_worker() -> None:
            while not hb_stop.wait(timeout=3.0):
                if lease.finalized:
                    break
                hb_ev = self.events.append(
                    lease.run_id,
                    {"type": "run_heartbeat", "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 1)},
                )
                _send_ws(hb_ev)

        hb_thread = threading.Thread(target=_heartbeat_worker, name=f"hb-{lease.run_id[:6]}", daemon=True)
        hb_thread.start()

        def _on_step(info: dict[str, Any]) -> None:
            if info.get("phase") == "telemetry":
                _send_ws(
                    {
                        "v": 2,
                        "type": "telemetry_update",
                        "run_id": lease.run_id,
                        "turn": int(info.get("turn", 1)),
                        "source": "computer_use",
                        "model": info.get("model"),
                        "mode": info.get("mode"),
                        "thinking_level": info.get("thinking_level"),
                        "input_tokens": info.get("input_tokens"),
                        "cached_tokens": info.get("cached_tokens"),
                        "output_tokens": info.get("output_tokens"),
                        "thinking_tokens": info.get("thinking_tokens"),
                        "inference_ms": info.get("inference_ms"),
                        "capture_ms": info.get("capture_ms"),
                        "inject_ms": info.get("inject_ms"),
                    }
                )
                return
            stamped = self.events.append(
                lease.run_id,
                {
                    "type": "computer_use_progress",
                    "request_id": req.request_id,
                    "phase": str(info.get("phase", "thinking")),
                    "turn": int(info.get("turn", 1)),
                    "action_index": int(info.get("step", 0)),
                    "max_steps": int(info.get("max_steps", parsed.max_steps)),
                    "action": info.get("action"),
                    "effect": str(info.get("effect", "none")),
                    "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 1),
                    "detail": str(info.get("intent", "")),
                    # Backward-compatible fields for v1 listeners
                    "step": int(info.get("step", 1)),
                    "intent": str(info.get("intent", "")),
                    "model": info.get("model"),
                    "mode": info.get("mode"),
                },
                state=str(info.get("phase", "observing")),
            )
            _send_ws(stamped)
            self.session_log.record(
                source="cu",
                level="debug",
                event="cu_step",
                run_id=lease.run_id,
                request_id=req.request_id,
                data={
                    "phase": str(info.get("phase", "thinking")),
                    "turn": int(info.get("turn", 1)),
                    "step": int(info.get("step", 0)),
                    "action": info.get("action"),
                    "effect": str(info.get("effect", "none")),
                    "intent": scrub_sensitive_text(str(info.get("intent", "")), max_len=120),
                },
            )

        def _on_confirm(explanation: str, action: str, args: dict[str, Any]) -> bool:
            if not websocket or not self.loop or self.loop.is_closed():
                return False
            act_digest = compute_digest({"action": action, "args": {k: v for k, v in args.items() if k != "safety_decision"}})
            conf = self.run_manager.create_confirmation(
                owner_id=owner_id,
                run_id=lease.run_id,
                revision=lease.revision,
                action_digest=act_digest,
                ttl_seconds=45.0,
            )
            ev_payload = {
                "type": "computer_use_confirm",
                "request_id": req.request_id,
                "confirm_id": conf.confirm_id,
                "action_id": act_digest[:12],
                "action": action,
                "target": str(args.get("intent") or action)[:100],
                "effect_preview": explanation,
                "explanation": explanation,
                "expires_in_ms": 45000,
                "args": {k: v for k, v in args.items() if k != "safety_decision"},
            }
            stamped = self.events.append(lease.run_id, ev_payload, state="awaiting_approval", pending_approval=ev_payload)
            _send_ws(stamped)
            self.session_log.record(
                source="cu",
                level="info",
                event="cu_confirm_requested",
                run_id=lease.run_id,
                request_id=req.request_id,
                data={"action": action, "confirm_id": conf.confirm_id},
            )
            approved, _reason = self.run_manager.wait_for_confirmation(conf, lease.cancel_event)
            self.session_log.record(
                source="cu",
                level="info" if approved else "warn",
                event="cu_confirm_resolved",
                run_id=lease.run_id,
                request_id=req.request_id,
                data={"action": action, "confirm_id": conf.confirm_id, "approved": approved},
            )
            done_ev = self.events.append(lease.run_id, {"type": "computer_use_confirm_done", "request_id": req.request_id, "confirm_id": conf.confirm_id, "approved": approved}, clear_approval=True)
            _send_ws(done_ev)
            return approved

        try:
            self.controller.set_active_generation(lease.generation)
            active_proc = self._get_active_process_name()
            prefs = self.memory.get_preferences()
            memory_ctx = self.memory.build_execution_brief(parsed.goal, app_process=active_proc or None)
            route_decision = select_execution_route(parsed.goal, has_managed_browser=probe_playwright_available()[0], allow_host_assisted=False)
            if route_decision.route == "surface_unavailable" and route_decision.surface_kind == "browser":
                data = {"state": "needs_user", "ok": False, "completed": False, "run_id": lease.run_id,
                        "task_id": checkpoint.task_id, "summary": "Independent browser unavailable. Install its runtime or request the visible browser."}
                result = ToolExecutionResult(request_id=req.request_id, tool_name="computer_use", ok=False,
                                             execution_ms=round((time.perf_counter() - started) * 1000.0, 2), data=data, error=data["summary"])
                self.events.append(lease.run_id, result.model_dump(), state="needs_user", clear_approval=True, terminal_result=result.model_dump())
                self.run_manager.finalize_lease(lease.run_id, status="needs_user", terminal_result=result.model_dump())
                return result
            if route_decision.route == "agent_browser" and "canvas" not in route_decision.reason.lower() and not parsed.resume and not parsed.task_id:
                _on_step({"phase": "thinking", "intent": "Starting the independent Agent Browser", "step": 1})
                b_mem_ctx = self.memory.build_execution_brief(parsed.goal, app_process="browser")
                browser_data = self.browser_agent.run_task_sync(
                    goal=parsed.goal, owner_id=owner_id, run_id=lease.run_id, api_key=api_key,
                    max_turns=min(15, parsed.max_steps), cancel_event=lease.cancel_event,
                    safety_mode=req.safety_mode, memory_context=b_mem_ctx, on_confirm=_on_confirm,
                )
                b_dom = extract_domain(str(browser_data.get("url") or ""))
                if str(browser_data.get("state")) == "succeeded" and browser_data.get("verified_steps"):
                    pb_b = compile_browser_trajectory_to_playbook(
                        parsed.goal, b_dom, list(browser_data.get("verified_steps") or []), str(browser_data.get("summary") or "")
                    )
                    if pb_b is not None:
                        self.memory.upsert_playbook(pb_b)
                for fstep in (browser_data.get("failed_steps") or [])[:3]:
                    if isinstance(fstep, dict):
                        self.memory.record_error_lesson(
                            ErrorLessonUpsertRequest(
                                app_process="browser",
                                domain=b_dom,
                                tool_name=f"browser_{fstep.get('op', 'act')}",
                                error_pattern=str(fstep.get("detail") or "DOM action rejected")[:240],
                                avoid_rule=f"Avoid browser {fstep.get('op', 'act')} on '{fstep.get('target_name') or 'element'}' when rejected.",
                            )
                        )
                browser_data.update({"run_id": lease.run_id, "task_id": checkpoint.task_id, "mode": "agent_browser"})
                state = str(browser_data.get("state", "failed"))
                result = ToolExecutionResult(request_id=req.request_id, tool_name="computer_use", ok=state == "succeeded",
                                             execution_ms=round((time.perf_counter() - started) * 1000.0, 2), data=browser_data,
                                             error=None if state == "succeeded" else str(browser_data.get("summary", "Browser task incomplete")))
                self.events.append(lease.run_id, result.model_dump(), state=state, clear_approval=True, terminal_result=result.model_dump())
                self.run_manager.finalize_lease(lease.run_id, status=state, terminal_result=result.model_dump())
                return result

            # v1.13.0 Saved Routine Replay: run exact/trigger-matched non-parameterized saved routines locally
            if not parsed.resume and not parsed.task_id:
                goal_low = (parsed.goal or "").strip().lower()
                matched_routine = None
                if goal_low:
                    for cand in self.memory.list_routines(limit=50):
                        if cand.parameters:
                            continue
                        if goal_low == cand.name.lower() or any(
                            t.strip() and (goal_low == t.strip().lower() or t.strip().lower() in goal_low)
                            for t in cand.trigger_phrases
                        ):
                            matched_routine = cand
                            break
                if matched_routine is not None and matched_routine.steps:
                    _on_step({"phase": "acting", "intent": f"Running saved routine: {matched_routine.name}", "step": 1})
                    rt_res = self.routine_runner.run(
                        matched_routine,
                        api_key=api_key,
                        safety_mode=req.safety_mode,
                        cancel_event=lease.cancel_event,
                        on_step=_on_step,
                        on_confirm=_on_confirm,
                    )
                    if rt_res.get("ok"):
                        self.memory.record_routine_run(matched_routine.id)
                        elapsed = round((time.perf_counter() - started) * 1000.0, 2)
                        out_rt = {
                            "run_id": lease.run_id,
                            "task_id": checkpoint.task_id,
                            "state": "succeeded",
                            "ok": True,
                            "completed": True,
                            "mode": "routine_replay",
                            "routine_id": matched_routine.id,
                            "summary": rt_res.get("summary") or f"Completed saved routine '{matched_routine.name}'.",
                            "verified_actions": int(rt_res.get("completed_steps", 0)),
                            "steps_taken": int(rt_res.get("completed_steps", 0)),
                        }
                        result = ToolExecutionResult(
                            request_id=req.request_id,
                            tool_name="computer_use",
                            ok=True,
                            execution_ms=elapsed,
                            data=out_rt,
                        )
                        self.events.append(lease.run_id, result.model_dump(), state="succeeded", clear_approval=True, terminal_result=result.model_dump())
                        self.run_manager.finalize_lease(lease.run_id, status="succeeded", terminal_result=result.model_dump())
                        return result

            # v1.3.0 Graduated Playbook Replay: run verified deterministic playbooks locally in <1s
            if not parsed.resume and not parsed.task_id:
                replay_pb = self.memory.find_replayable_playbook(parsed.goal, app_process=active_proc)
                if replay_pb is not None:
                    det_steps = [s.deterministic_step for s in replay_pb.steps if s.deterministic_step is not None]
                    if det_steps:
                        from .memory_store import Routine as _Routine
                        temp_routine = _Routine(
                            id=replay_pb.id,
                            name=replay_pb.name,
                            trigger_phrases=replay_pb.trigger_phrases,
                            steps=det_steps[:20],
                            icon="zap",
                            run_count=replay_pb.success_count,
                            last_run_utc=replay_pb.last_run_utc,
                            created_utc=replay_pb.created_utc,
                            updated_utc=replay_pb.updated_utc,
                        )
                        _on_step({"phase": "acting", "intent": f"Replaying verified playbook: {replay_pb.name}", "step": 1})
                        rp_res = self.routine_runner.run(
                            temp_routine,
                            api_key=api_key,
                            safety_mode=req.safety_mode,
                            cancel_event=lease.cancel_event,
                            on_step=_on_step,
                            on_confirm=_on_confirm,
                        )
                        if rp_res.get("ok"):
                            self.memory.record_playbook_outcome(replay_pb.id, succeeded=True)
                            elapsed = round((time.perf_counter() - started) * 1000.0, 2)
                            out_rp = {
                                "run_id": lease.run_id,
                                "task_id": checkpoint.task_id,
                                "state": "succeeded",
                                "ok": True,
                                "completed": True,
                                "mode": "playbook_replay",
                                "playbook_id": replay_pb.id,
                                "summary": rp_res.get("summary") or f"Replayed verified playbook '{replay_pb.name}'.",
                                "verified_actions": int(rp_res.get("completed_steps", 0)),
                                "steps_taken": int(rp_res.get("completed_steps", 0)),
                            }
                            result = ToolExecutionResult(
                                request_id=req.request_id,
                                tool_name="computer_use",
                                ok=True,
                                execution_ms=elapsed,
                                data=out_rp,
                            )
                            self.events.append(lease.run_id, result.model_dump(), state="succeeded", clear_approval=True, terminal_result=result.model_dump())
                            self.run_manager.finalize_lease(lease.run_id, status="succeeded", terminal_result=result.model_dump())
                            return result
                        else:
                            updated_pb = self.memory.record_playbook_outcome(replay_pb.id, succeeded=False)
                            if updated_pb is not None and updated_pb.consecutive_failures >= 2:
                                self.memory.record_error_lesson(
                                    ErrorLessonUpsertRequest(
                                        signature=f"playbook_drift:{replay_pb.id}",
                                        app_process=active_proc,
                                        tool_name="playbook_replay",
                                        error_pattern=str(rp_res.get("summary") or "Playbook replay failed twice")[:240],
                                        avoid_rule=f"Playbook '{replay_pb.name}' drifted and was auto-demoted; use visual CU instead.",
                                    )
                                )
                            # Fall through cleanly to full Computer Use!

            cu_res = self.computer_use.run(
                goal=parsed.goal,
                api_key=api_key,
                preferred_model=parsed.model or DEFAULT_COMPUTER_USE_MODEL,
                provider_route=parsed.provider,
                allow_server_storage=parsed.allow_server_storage,
                safety_mode=req.safety_mode,
                speed_mode=parsed.speed_mode,
                action_speed=parsed.action_speed or prefs.action_speed,
                capture_scope=parsed.capture_scope,
                memory_context=memory_ctx,
                arbiter=self.arbiter,
                monitor_index=parsed.monitor_index,
                max_steps=parsed.max_steps,
                run_id=lease.run_id,
                owner_id=owner_id,
                request_id=req.request_id,
                revision=lease.revision,
                deadline_seconds=150.0,
                checkpoint=checkpoint,
                cancel_event=lease.cancel_event,
                on_step=_on_step,
                on_confirm=_on_confirm,
                get_steer_instruction=lambda: self.pop_steer(lease.run_id),
            )
            if cu_res.last_verified:
                self.tasks.update(owner_id, checkpoint.task_id, verified_fact=cu_res.last_verified)

            # v1.3.0 Verified-only procedural playbook distillation & error lesson recording
            steer_hints = self.pop_steer_hints(lease.run_id)
            if cu_res.state == "succeeded" and cu_res.verified_actions >= 1:
                steps_ok = [
                    f"{a.action}({a.intent[:48]})" for a in cu_res.actions if a.status == "verified"
                ]
                self.memory.record_verified_procedure(
                    goal=parsed.goal,
                    app_process=active_proc,
                    verified_steps=steps_ok,
                    outcome_summary=cu_res.summary,
                )
                pb_req = compile_cu_outcome_to_playbook(parsed.goal, active_proc, cu_res)
                if pb_req is not None:
                    self.memory.upsert_playbook(pb_req)
                    for ps in pb_req.steps:
                        self.process_recorder.record(
                            tool_name=ps.tool_or_action,
                            args=ps.args,
                            label=ps.label,
                            target_name=ps.target_name,
                            evidence=ps.expected_evidence,
                            fallback_goal=ps.fallback_goal,
                        )
                for rec_lesson in extract_midrun_recovery_lessons(parsed.goal, active_proc, cu_res.actions):
                    self.memory.record_error_lesson(rec_lesson)
                self.memory.resolve_error_lesson(
                    "",
                    app_process=active_proc,
                    resolution=f"Resolved via verified steps: {' -> '.join(steps_ok[:4])}"[:360],
                )
                self.memory.record_error_lesson_prevented(app_process=active_proc, tool_name="computer_use")
                for sh in steer_hints[:2]:
                    self.memory.record_error_lesson(
                        ErrorLessonUpsertRequest(
                            signature=f"user_steer:{active_proc or 'global'}:{sh[:40].lower()}",
                            app_process=active_proc,
                            tool_name="computer_use",
                            error_pattern=f"User corrected approach for: {parsed.goal[:90]}",
                            avoid_rule=f"Follow user correction on similar tasks in {active_proc or 'active app'}.",
                            resolution=sh,
                            source="user_correction",
                        )
                    )
            elif cu_res.stopped_reason in ("stuck", "max_steps_reached", "goal_verification_failed") or cu_res.state in ("failed", "partial"):
                if cu_res.stopped_reason == "stuck":
                    self.memory.record_failure_note(
                        goal=parsed.goal,
                        app_process=active_proc,
                        reason=cu_res.summary,
                        failed_action=cu_res.actions[-1].action if cu_res.actions else None,
                    )
                err_code = cu_res.stopped_reason or cu_res.state
                reflected = distill_failure_reflection(
                    goal=parsed.goal,
                    stopped_reason=err_code,
                    summary=cu_res.summary,
                    app_process=active_proc,
                    tool_name=cu_res.actions[-1].action if cu_res.actions else "computer_use",
                    missing_steps=cu_res.missing_steps,
                    verification_evidence=cu_res.verification_evidence or "",
                )
                if reflected is not None:
                    self.memory.record_error_lesson(reflected)

            elapsed = round((time.perf_counter() - started) * 1000.0, 2)
            out_dict = cu_res.to_dict()
            out_dict["task_id"] = checkpoint.task_id
            result = ToolExecutionResult(
                request_id=req.request_id,
                tool_name="computer_use",
                ok=cu_res.ok,
                execution_ms=elapsed,
                data=out_dict,
                error=cu_res.safe_error,
                image_base64=None,
            )
            self.events.append(lease.run_id, result.model_dump(), state=cu_res.state, clear_approval=True, terminal_result=result.model_dump())
            self.run_manager.finalize_lease(lease.run_id, status=cu_res.state, terminal_result=result.model_dump())
            self.session_log.record(
                source="cu",
                level="info" if cu_res.ok else ("warn" if cu_res.state in ("needs_user", "cancelled", "partial") else "error"),
                event="cu_terminal",
                run_id=lease.run_id,
                request_id=req.request_id,
                data={
                    "state": cu_res.state,
                    "ok": cu_res.ok,
                    "stopped_reason": None if cu_res.ok else cu_res.stopped_reason,
                    "model": cu_res.model,
                    "mode": cu_res.mode,
                    "turns": cu_res.turns,
                    "issued_mutations": cu_res.issued_mutations,
                    "verified_actions": cu_res.verified_actions,
                    "execution_ms": elapsed,
                    "summary": scrub_sensitive_text(cu_res.summary, max_len=200),
                },
            )
            if not cu_res.ok:
                self.session_log.record_failed_run_detail(
                    {
                        "run_id": lease.run_id,
                        "request_id": req.request_id,
                        "tool": "computer_use",
                        "state": cu_res.state,
                        "stopped_reason": cu_res.stopped_reason,
                        "summary": cu_res.summary,
                        "execution_ms": elapsed,
                        "diagnostic": out_dict.get("diagnostic"),
                        "phase_timings_ms": out_dict.get("phase_timings_ms"),
                        "truth_gate": out_dict.get("truth_gate"),
                        "actions": out_dict.get("actions"),
                    }
                )
            return result
        except Exception as exc:
            elapsed = round((time.perf_counter() - started) * 1000.0, 2)
            diag = extract_provider_diagnostic(exc, stage="execute", extra_secrets=(api_key,))
            data_err = {
                "run_id": lease.run_id,
                "task_id": checkpoint.task_id,
                "state": "failed",
                "ok": False,
                "completed": False,
                "stopped_reason": diag.error_code,
                "summary": diag.safe_message,
                "diagnostic": diag.to_dict(),
            }
            result = ToolExecutionResult(
                request_id=req.request_id,
                tool_name="computer_use",
                ok=False,
                execution_ms=elapsed,
                data=data_err,
                error=diag.safe_message,
            )
            self.events.append(lease.run_id, result.model_dump(), state="failed", clear_approval=True, terminal_result=result.model_dump())
            self.run_manager.finalize_lease(lease.run_id, status="failed", terminal_result=result.model_dump())
            self.session_log.record(
                source="cu",
                level="error",
                event="cu_exception",
                run_id=lease.run_id,
                request_id=req.request_id,
                data={"error_code": diag.error_code, "message": diag.safe_message, "execution_ms": elapsed},
            )
            self.session_log.record_failed_run_detail(
                {
                    "run_id": lease.run_id,
                    "request_id": req.request_id,
                    "tool": "computer_use",
                    "state": "failed",
                    "stopped_reason": diag.error_code,
                    "summary": diag.safe_message,
                    "execution_ms": elapsed,
                    "diagnostic": diag.to_dict(),
                }
            )
            return result
        finally:
            self.controller.set_active_generation(None)
            hb_stop.set()
            with self._steer_lock:
                self._steer_queue.pop(lease.run_id, None)
                self._steer_hints.pop(lease.run_id, None)

    def _open_rendered_paint_document(self, plan: Any, parsed_draw: DrawInCanvasArgs, telemetry: dict[str, Any]) -> dict[str, Any]:
        """Open persistent rendered artwork as a real new Paint document."""
        directory = default_appdata_dir() / "drawings"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"gemini-art-{uuid.uuid4().hex[:12]}.png"
        image = render_plan_to_image(plan, width_px=parsed_draw.width_px, height_px=parsed_draw.height_px)
        image.save(path, format="PNG")
        launched = self.controller.launch_app(LaunchAppArgs(target="paint", args=[str(path)], wait_for_window=True))
        ready = launched.get("window_ready") is True
        return {"status": "verified" if ready else "unverified", "mode": "render_document", "subject": plan.subject,
                "shape_count": len(plan.shapes), "artwork_path": str(path), "window": launched.get("window"), "telemetry": telemetry,
                **({} if ready else {"error": "Artwork was saved, but its Paint window could not be verified."})}

    def _draw_plan_in_existing_canvas(self, plan: Any, parsed_draw: DrawInCanvasArgs, plan_tele: dict[str, Any],
                                      owner_id: str, active_hwnd: int, lease: Any) -> dict[str, Any]:
        paint_hwnd = active_hwnd
        mon = self.screen.get_monitor(parsed_draw.monitor_index)
        if parsed_draw.target == "paint":
            paint_wins = self.controller.list_windows(ListWindowsArgs(filter_query="paint", max_results=5))
            mspaint_wins = [w for w in paint_wins if "mspaint" in w.process_name.lower() or "paint" in w.title.lower()]
            if not mspaint_wins:
                launched = self.controller.launch_app(LaunchAppArgs(target="paint", wait_for_window=True))
                win_obj = launched.get("window") or {}
                if not launched.get("window_ready") or not win_obj.get("hwnd"):
                    return {"status": "unverified", "error": "Paint was not ready. No canvas input was sent."}
                paint_hwnd = int(win_obj["hwnd"])
            else:
                paint_hwnd = mspaint_wins[0].hwnd
                if not self.controller.focus_window(FocusWindowArgs(hwnd=paint_hwnd)).get("focused"):
                    return {"status": "unverified", "error": "Could not focus Paint. No canvas input was sent."}
            # Only maximize Paint if its window is cramped (< 700x480)
            try:
                cur_p = [w for w in self.controller.list_windows(ListWindowsArgs(max_results=30)) if w.hwnd == paint_hwnd]
                if cur_p and (cur_p[0].width < 700 or cur_p[0].height < 480):
                    self.controller.manage_window(ManageWindowArgs(action="maximize", hwnd=paint_hwnd))
                    time.sleep(0.18)
            except Exception:
                pass
        # Detect real Paint canvas rectangle from live screenshot
        before_png, before_rgb, _iw, _ih, _cap_ms = self.screen.capture_png_bytes(
            monitor_index=mon.index, max_width=mon.width, compress_level=1
        )
        win_rect = RectPx(mon.left, mon.top, mon.width, mon.height)
        if paint_hwnd:
            p_wins = [w for w in self.controller.list_windows(ListWindowsArgs(max_results=30)) if w.hwnd == paint_hwnd]
            if p_wins:
                pw = p_wins[0]
                win_rect = RectPx(pw.left, pw.top, max(100, pw.width), max(100, pw.height))
        safe_rect = detect_paint_canvas_rect(win_rect, before_rgb, mon.left, mon.top)
        reg = self.canvases.register(
            owner_id=owner_id,
            hwnd=paint_hwnd,
            safe_rect=safe_rect,
            pre_ink_bytes=before_png[:4096],
        )
        chosen_mode = parsed_draw.mode
        if chosen_mode == "auto":
            has_fills = any(s.fill_color is not None for s in plan.shapes)
            chosen_mode = "render_paste" if (has_fills and len(plan.shapes) >= 6) else "strokes"

        if parsed_draw.dry_run:
            batch = compile_plan_to_strokes(plan, canvas_id=reg.canvas_id, frame_id=reg.frame_id, speed_px_s=parsed_draw.speed_px_s, dry_run=True)
            data = {
                "status": "preview",
                "mode": chosen_mode,
                "subject": plan.subject,
                "shape_count": len(plan.shapes),
                "stroke_count": len(batch.strokes),
                "safe_rect": [safe_rect.left, safe_rect.top, safe_rect.width, safe_rect.height],
                "telemetry": plan_tele,
            }
        elif chosen_mode == "render_paste":
            art_w = max(256, min(parsed_draw.width_px, safe_rect.width - 16))
            art_h = max(256, min(parsed_draw.height_px, safe_rect.height - 16))
            art_img = render_plan_to_image(plan, width_px=art_w, height_px=art_h)
            prev_clip: str | None = None
            try:
                prev_clip = str(self.controller.clipboard_action(ClipboardActionArgs(action="read")).get("text", ""))
            except Exception:
                pass
            self.controller.set_clipboard_dib(art_img)
            cx_norm = max(0, min(1000, int(round(((safe_rect.left + safe_rect.width // 2 - mon.left) / max(1, mon.width - 1)) * 1000))))
            cy_norm = max(0, min(1000, int(round(((safe_rect.top + safe_rect.height // 2 - mon.top) / max(1, mon.height - 1)) * 1000))))
            self.controller.mouse_click(MouseClickArgs(x=cx_norm, y=cy_norm, monitor_index=mon.index), show_ripple=False)
            time.sleep(0.06)
            self.controller.keyboard_hotkey(KeyboardHotkeyArgs(keys=["ctrl", "v"]))
            time.sleep(0.22)
            # Escape cancels pending paste selections in some Windows editors.
            # Give the app time to consume the bitmap, then commit with Enter.
            self.controller.keyboard_hotkey(KeyboardHotkeyArgs(keys=["enter"]))
            time.sleep(0.20)
            if prev_clip is not None:
                try:
                    self.controller.clipboard_action(ClipboardActionArgs(action="write", text=prev_clip))
                except Exception:
                    pass
            _apng, after_rgb, _aw, _ah, _ac = self.screen.capture_png_bytes(
                monitor_index=mon.index, max_width=mon.width, compress_level=1
            )
            from PIL import ImageChops

            crop_box = (
                max(0, safe_rect.left - mon.left),
                max(0, safe_rect.top - mon.top),
                min(before_rgb.width, safe_rect.right - mon.left),
                min(before_rgb.height, safe_rect.bottom - mon.top),
            )
            diff_l = ImageChops.difference(before_rgb.crop(crop_box), after_rgb.crop(crop_box)).convert("L")
            hist = diff_l.histogram()
            changed = sum(hist[20:])
            total_px = max(1, sum(hist))
            changed_ratio = changed / float(total_px)
            data = {
                "status": "verified" if changed_ratio >= 0.01 else "unverified",
                "mode": "render_paste",
                "subject": plan.subject,
                "shape_count": len(plan.shapes),
                "canvas_id": reg.canvas_id,
                "changed_ratio": round(changed_ratio, 4),
                "telemetry": plan_tele,
            }
        else:
            batch = compile_plan_to_strokes(
                plan,
                canvas_id=reg.canvas_id,
                frame_id=reg.frame_id,
                speed_px_s=parsed_draw.speed_px_s,
                dry_run=False,
            )
            from .strokes import compile_stroke_batch

            compiled_strokes, _pts_count, _est_s = compile_stroke_batch(batch, reg)
            all_polys = [cs.points_px for cs in compiled_strokes]

            def _verify_ink(st: Any) -> bool:
                _a_png, a_rgb, _aw, _ah, _ac = self.screen.capture_png_bytes(
                    monitor_index=mon.index, max_width=mon.width, compress_level=1
                )
                ref_pts = getattr(st, "points_px", None) or (all_polys[0] if all_polys else [])
                score = score_drawn_ink(
                    before_rgb,
                    a_rgb,
                    [ref_pts],
                    safe_rect=reg.safe_rect,
                    origin_offset=(mon.left, mon.top),
                    min_coverage=0.15,
                    max_stray_ratio=0.98,
                )
                return bool(score.new_ink_pixels > 20)

            res_batch = execute_stroke_batch(
                batch,
                reg,
                move_fn=lambda px, py: self.controller._move_cursor_exact(px, py),
                down_fn=lambda px, py: self.controller.mouse_button_hold(
                    int(round(((px - mon.left) / max(1, mon.width - 1)) * 1000)),
                    int(round(((py - mon.top) / max(1, mon.height - 1)) * 1000)),
                    button="left",
                    down=True,
                    monitor_index=mon.index,
                ),
                up_fn=lambda px, py: self.controller.mouse_button_hold(
                    int(round(((px - mon.left) / max(1, mon.width - 1)) * 1000)),
                    int(round(((py - mon.top) / max(1, mon.height - 1)) * 1000)),
                    button="left",
                    down=False,
                    monitor_index=mon.index,
                ),
                verify_stroke_fn=_verify_ink,
                cancel_event=lease.cancel_event if lease else None,
            )
            data = {**res_batch, "mode": "strokes", "subject": plan.subject, "shape_count": len(plan.shapes), "telemetry": plan_tele}
        return data

    def execute_tool_sync(
        self,
        req: ToolExecutionRequest,
        *,
        owner_id: str = "local",
        websocket: WebSocket | None = None,
    ) -> ToolExecutionResult:
        """Validate, enforce pre-execution policy, reserve lease if mutating, and execute tool."""
        if req.tool_name == "computer_use":
            return self.execute_computer_use_sync(req, owner_id=owner_id, websocket=websocket)

        started = time.perf_counter()
        name = req.tool_name
        raw_args = req.args
        image_b64: str | None = None
        self.session_log.record(
            source="tool",
            level="debug",
            event="tool_start",
            request_id=req.request_id,
            data={"tool": name, "args": sanitize_args_for_memory(raw_args)},
        )

        # Pre-execution Phase 1 unified EffectBroker check (block > confirm > allow, fail-closed)!
        active_hwnd = self.controller._get_active_hwnd()
        active_proc = ""
        if active_hwnd and name in ("keyboard_type", "keyboard_hotkey"):
            import ctypes
            pid_v = ctypes.c_ulong(0)
            ctypes.windll.user32.GetWindowThreadProcessId(active_hwnd, ctypes.byref(pid_v))
            active_proc = self.controller._get_process_name(int(pid_v.value))

        def _direct_on_confirm(explanation: str, action: str, args: dict[str, Any]) -> bool:
            if not websocket or not self.loop or self.loop.is_closed():
                return False
            run_ref = req.request_id
            rev_ref = 1
            act_digest = compute_digest({"action": action, "args": args})
            conf = self.run_manager.create_confirmation(
                owner_id=owner_id,
                run_id=run_ref,
                revision=rev_ref,
                action_digest=act_digest,
                ttl_seconds=45.0,
            )
            cancel_ev = self.register_direct_cancel_event(owner_id, req.request_id)
            try:
                asyncio.run_coroutine_threadsafe(
                    websocket.send_json(
                        {
                            "v": 2,
                            "type": "computer_use_confirm",
                            "request_id": req.request_id,
                            "run_id": run_ref,
                            "revision": rev_ref,
                            "confirm_id": conf.confirm_id,
                            "action_id": act_digest[:12],
                            "action": action,
                            "target": action[:100],
                            "effect_preview": explanation,
                            "explanation": explanation,
                            "expires_in_ms": 45000,
                            "args": args,
                        }
                    ),
                    self.loop,
                )
                approved, _ = self.run_manager.wait_for_confirmation(conf, cancel_ev)
                asyncio.run_coroutine_threadsafe(
                    websocket.send_json(
                        {
                            "v": 2,
                            "type": "computer_use_confirm_done",
                            "request_id": req.request_id,
                            "confirm_id": conf.confirm_id,
                            "approved": approved,
                        }
                    ),
                    self.loop,
                )
                return approved
            finally:
                self.clear_direct_cancel_event(owner_id, req.request_id)

        policy_args = raw_args
        if name == "launch_app" and isinstance(raw_args.get("target"), str):
            resolved_binding = self.memory.resolve_app_binding(raw_args["target"])
            if resolved_binding is not None:
                merged_args = [*resolved_binding.launch_args, *(raw_args.get("args") or [])]
                policy_args = {
                    **raw_args,
                    "target": resolved_binding.launch_target,
                    **({"args": merged_args} if merged_args else {}),
                }

        decision = authorize_effect(
            tool_name=name,
            args=policy_args,
            safety_mode=req.safety_mode,
            active_process=active_proc,
            on_confirm=_direct_on_confirm if websocket else None,
        )
        if not decision.allowed:
            self.session_log.record(
                source="tool",
                level="warn",
                event="tool_policy_blocked",
                request_id=req.request_id,
                data={
                    "tool": name,
                    "status": decision.status,
                    "reason_code": decision.reason_code,
                },
            )
            return ToolExecutionResult(
                request_id=req.request_id,
                tool_name=name,
                ok=False,
                execution_ms=round((time.perf_counter() - started) * 1000.0, 2),
                data={
                    "blocked": decision.status in ("blocked", "surface_violation"),
                    "denied": decision.status == "denied",
                    "status": decision.status,
                    "reason_code": decision.reason_code,
                },
                error=decision.explanation,
            )

        # Acquire exclusive desktop mutation lease for mutating direct tools
        lease = None
        if name in MUTATING_TOOLS:
            self.run_manager.wait_for_cancelling_release(owner_id, timeout_s=0.75)
            lease_deadline = 150.0 if name in ("browser_task", "draw_in_canvas") else 30.0
            lease, lease_err, _ = self.run_manager.reserve_mutation(
                owner_id=owner_id,
                request_id=req.request_id,
                tool_name=name,
                args_payload=raw_args,
                deadline_seconds=lease_deadline,
            )
            if lease is None:
                err_msg = f"Desktop lease rejected ({lease_err})."
                self.record_tool_error(name, err_msg, (time.perf_counter() - started) * 1000.0)
                return ToolExecutionResult(
                    request_id=req.request_id,
                    tool_name=name,
                    ok=False,
                    execution_ms=round((time.perf_counter() - started) * 1000.0, 2),
                    data={"stopped_reason": lease_err},
                    error=err_msg,
                )

        try:
            if lease:
                self.controller.set_active_generation(lease.generation)
            if name == "agent_status":
                AgentStatusArgs.model_validate(raw_args)
                act = self.run_manager.get_active()
                data: dict[str, Any] = {
                    "active": act is not None and not act.finalized,
                    "run_id": act.run_id if act else None,
                    "tool_name": act.tool_name if act else None,
                    "state": act.state if act else "idle",
                    "revision": act.revision if act else 0,
                    "emergency_stopped": self.run_manager.input_guard.is_emergency_stopped,
                }
            elif name == "agent_stop":
                AgentStopArgs.model_validate(raw_args)
                ok_c, reason_c = self.run_manager.cancel_run(owner_id)
                data = {"stopped": ok_c, "reason": reason_c}
            elif name == "agent_steer":
                parsed_st = AgentSteerArgs.model_validate(raw_args)
                act = self.run_manager.get_active()
                if not act or act.owner_id != owner_id or act.finalized:
                    raise ValueError("No active run owned by this session to steer.")
                new_rev, err_rev = self.run_manager.bump_revision(owner_id, act.run_id)
                if new_rev is None:
                    raise ValueError(f"Could not steer active run ({err_rev}).")
                self.push_steer(act.run_id, parsed_st.instruction)
                data = {"steered": True, "run_id": act.run_id, "revision": new_rev}
            elif name == "draw_in_canvas":
                parsed_draw = DrawInCanvasArgs.model_validate(raw_args)
                draw_api_key = self._resolve_api_key(req)
                plan, plan_tele = generate_drawing_plan(parsed_draw.subject, api_key=draw_api_key)
                self._emit_async_event(
                    {
                        "v": 2,
                        "type": "telemetry_update",
                        "source": "draw_in_canvas",
                        **plan_tele,
                    }
                )
                # Paint can open a fully rendered PNG directly. This avoids temporary
                # clipboard selections that Paint may discard when Escape is pressed.
                if parsed_draw.target == "paint" and parsed_draw.mode in ("auto", "render_paste") and not parsed_draw.dry_run:
                    data = self._open_rendered_paint_document(plan, parsed_draw, plan_tele)
                else:
                    data = self._draw_plan_in_existing_canvas(plan, parsed_draw, plan_tele, owner_id, active_hwnd, lease)
            elif name == "browser_task":
                parsed_bt = BrowserTaskArgs.model_validate(raw_args)
                if parsed_bt.use_visible_browser or parsed_bt.same_tab or parsed_bt.browser != "default":
                    prefs = self.memory.get_preferences()
                    chosen_browser = parsed_bt.browser
                    if chosen_browser == "default":
                        chosen_browser = prefs.preferred_browser if prefs.preferred_browser != "default" else "default"
                    detected = self.controller.detect_default_browser() if chosen_browser == "default" else chosen_browser

                    goal_low = parsed_bt.goal.strip().lower()
                    followup_verbs = (
                        "search", "find", "click", "play", "type", "fill", "send", "login", "sign",
                        "select", "scroll", "download", "subscribe", "like", "comment", "buy", "book",
                        "filter", "sort", "compare", " and ", " then ",
                    )
                    has_followup = (parsed_bt.url is None) or any(v in goal_low for v in followup_verbs)

                    if parsed_bt.url:
                        data = self.controller.open_url(
                            OpenUrlArgs(url=parsed_bt.url, browser=chosen_browser, same_tab=parsed_bt.same_tab)
                        )
                        data["route"] = "visible_browser"
                        data["resolved_browser"] = detected
                        data["note"] = f"Opened {parsed_bt.url} in visible {detected}."
                    else:
                        # No URL passed -> stay on the user's CURRENTLY OPEN visible browser tab (never open a new tab!)
                        win = self.controller._focus_open_browser(chosen_browser)
                        data = {
                            "opened": win is not None,
                            "route": "visible_browser_current_tab",
                            "resolved_browser": detected,
                            "same_tab": True,
                            "focused_window": win.title if win else None,
                        }

                    if data.get("window_ready") is False or not data.get("opened"):
                        raise RuntimeError("The requested browser window is not ready; no follow-up input was sent.")

                    bt_key = self._resolve_api_key(req)
                    if has_followup and bt_key:
                        if parsed_bt.url:
                            time.sleep(0.75)
                        active_proc = self._get_active_process_name()
                        b_dom = extract_domain(parsed_bt.url)
                        mem_ctx = self.memory.build_execution_brief(parsed_bt.goal, app_process=active_proc or None, domain=b_dom or None)

                        def _bt_send_ws(payload: dict[str, Any]) -> None:
                            if websocket and self.loop and not self.loop.is_closed():
                                asyncio.run_coroutine_threadsafe(websocket.send_json(payload), self.loop)

                        def _bt_on_step(info: dict[str, Any]) -> None:
                            if info.get("phase") == "telemetry":
                                _bt_send_ws({"v": 2, "type": "telemetry_update", "source": "browser_task", **info})
                                return
                            _bt_send_ws(
                                {
                                    "v": 2,
                                    "type": "computer_use_progress",
                                    "request_id": req.request_id,
                                    "run_id": lease.run_id if lease else req.request_id,
                                    "step": int(info.get("step", 1)),
                                    "max_steps": int(info.get("max_steps", parsed_bt.max_turns + 2)),
                                    "phase": str(info.get("phase", "thinking")),
                                    "action": info.get("action"),
                                    "intent": str(info.get("intent", "")),
                                }
                            )

                        def _bt_on_confirm(explanation: str, action: str, args: dict[str, Any]) -> bool:
                            if not websocket or not self.loop or self.loop.is_closed() or lease is None:
                                return False
                            act_digest = compute_digest({"action": action, "args": {k: v for k, v in args.items() if k != "safety_decision"}})
                            conf = self.run_manager.create_confirmation(
                                owner_id=owner_id,
                                run_id=lease.run_id,
                                revision=lease.revision,
                                action_digest=act_digest,
                                ttl_seconds=45.0,
                            )
                            _bt_send_ws(
                                {
                                    "v": 2,
                                    "type": "computer_use_confirm",
                                    "request_id": req.request_id,
                                    "run_id": lease.run_id,
                                    "revision": lease.revision,
                                    "confirm_id": conf.confirm_id,
                                    "action": action,
                                    "explanation": explanation,
                                    "args": {k: v for k, v in args.items() if k != "safety_decision"},
                                }
                            )
                            approved, _ = self.run_manager.wait_for_confirmation(conf, lease.cancel_event)
                            _bt_send_ws({"v": 2, "type": "computer_use_confirm_done", "request_id": req.request_id, "confirm_id": conf.confirm_id, "approved": approved})
                            return approved

                        cu_res = self.computer_use.run(
                            goal=parsed_bt.goal,
                            api_key=bt_key,
                            safety_mode=req.safety_mode,
                            speed_mode="turbo",
                            action_speed=prefs.action_speed,
                            memory_context=mem_ctx,
                            arbiter=self.arbiter,
                            max_steps=min(12, parsed_bt.max_turns + 2),
                            deadline_seconds=120.0,
                            run_id=lease.run_id if lease else req.request_id,
                            owner_id=owner_id,
                            request_id=req.request_id,
                            cancel_event=lease.cancel_event if lease else None,
                            on_step=_bt_on_step if websocket else None,
                            on_confirm=_bt_on_confirm if websocket else None,
                        )
                        data = {**data, **cu_res.to_dict(), "route": "visible_browser_cu", "resolved_browser": detected}
                    elif has_followup and not bt_key:
                        data.update({"ok": False, "completed": False, "state": "needs_user",
                                     "summary": "The browser window is open. A configured Gemini connection is needed for the remaining task."})
                else:
                    bt_key = self._resolve_api_key(req)
                    if not bt_key:
                        raise ValueError("API key credential is required in memory for Agent Browser planning.")
                    ok_pw, _pw_msg = probe_playwright_available()
                    if not ok_pw:
                        data = {
                            "state": "needs_user",
                            "ok": False,
                            "completed": False,
                            "stopped_reason": "playwright_unavailable",
                            "summary": "Independent Agent Browser runtime is not installed. Retry with use_visible_browser=true.",
                        }
                    else:
                        def _managed_confirm(explanation: str, action: str, args: dict[str, Any]) -> bool:
                            if not websocket or not self.loop or self.loop.is_closed() or lease is None:
                                return False
                            conf = self.run_manager.create_confirmation(
                                owner_id=owner_id, run_id=lease.run_id, revision=lease.revision,
                                action_digest=compute_digest({"action": action, "args": args}), ttl_seconds=45.0,
                            )
                            asyncio.run_coroutine_threadsafe(websocket.send_json({
                                "v": 2, "type": "computer_use_confirm", "request_id": req.request_id,
                                "run_id": lease.run_id, "revision": lease.revision, "confirm_id": conf.confirm_id,
                                "action": action, "explanation": explanation, "args": args,
                            }), self.loop)
                            approved, _ = self.run_manager.wait_for_confirmation(conf, lease.cancel_event)
                            asyncio.run_coroutine_threadsafe(websocket.send_json({
                                "v": 2, "type": "computer_use_confirm_done", "request_id": req.request_id, "confirm_id": conf.confirm_id, "approved": approved,
                            }), self.loop)
                            return approved

                        b_dom = extract_domain(parsed_bt.url)
                        b_mem_ctx = self.memory.build_execution_brief(parsed_bt.goal, app_process="browser", domain=b_dom or None)
                        data = self.browser_agent.run_task_sync(
                            goal=parsed_bt.goal,
                            owner_id=owner_id,
                            run_id=lease.run_id if lease else req.request_id,
                            api_key=bt_key,
                            url=parsed_bt.url,
                            max_turns=parsed_bt.max_turns,
                            cancel_event=lease.cancel_event if lease else None,
                            safety_mode=req.safety_mode,
                            memory_context=b_mem_ctx,
                            on_confirm=_managed_confirm,
                        )
                        final_dom = extract_domain(str(data.get("url") or parsed_bt.url or ""))
                        if str(data.get("state")) == "succeeded" and data.get("verified_steps"):
                            pb_b = compile_browser_trajectory_to_playbook(
                                parsed_bt.goal, final_dom, list(data.get("verified_steps") or []), str(data.get("summary") or "")
                            )
                            if pb_b is not None:
                                self.memory.upsert_playbook(pb_b)
                        for fstep in (data.get("failed_steps") or [])[:3]:
                            if isinstance(fstep, dict):
                                self.memory.record_error_lesson(
                                    ErrorLessonUpsertRequest(
                                        app_process="browser",
                                        domain=final_dom,
                                        tool_name=f"browser_{fstep.get('op', 'act')}",
                                        error_pattern=str(fstep.get("detail") or "DOM action rejected")[:240],
                                        avoid_rule=f"Avoid browser {fstep.get('op', 'act')} on '{fstep.get('target_name') or 'element'}' when rejected.",
                                    )
                                )
            elif name == "routine_manage":
                parsed_rm = RoutineManageArgs.model_validate(raw_args)
                if parsed_rm.action == "list":
                    items = self.memory.list_routines(limit=50)
                    data = {"routines": [r.model_dump() for r in items], "count": len(items)}
                elif parsed_rm.action == "save":
                    if not parsed_rm.name or not parsed_rm.steps:
                        raise ValueError("Both 'name' and at least one step in 'steps' are required for routine_manage(action='save') (or use action='save_last_process' to save recent verified steps).")
                    validated_steps = [RoutineStep.model_validate(s) for s in parsed_rm.steps]
                    validated_params = [RoutineParameter.model_validate(p) for p in parsed_rm.parameters]
                    saved_r, err_r = self.memory.upsert_routine(
                        RoutineUpsertRequest(
                            id=parsed_rm.id,
                            name=parsed_rm.name,
                            trigger_phrases=parsed_rm.trigger_phrases,
                            steps=validated_steps,
                            parameters=validated_params,
                            icon=parsed_rm.icon,
                        )
                    )
                    if err_r or saved_r is None:
                        raise ValueError(err_r or "Routine save rejected.")
                    data = {"saved": True, "routine": saved_r.model_dump()}
                elif parsed_rm.action == "delete":
                    target_r = parsed_rm.id or parsed_rm.name or ""
                    if not target_r.strip():
                        raise ValueError("Provide 'id' or 'name' to delete a routine.")
                    data = {"deleted": self.memory.delete_routine(target_r), "target": target_r}
                elif parsed_rm.action == "start_recording":
                    target_name = (parsed_rm.name or "").strip()
                    if not target_name:
                        raise ValueError("Provide 'name' to start recording a routine.")
                    data = self.process_recorder.start_recording(
                        target_name,
                        trigger_phrases=parsed_rm.trigger_phrases or None,
                        icon=parsed_rm.icon,
                    )
                elif parsed_rm.action == "recording_status":
                    data = self.process_recorder.recording_status()
                elif parsed_rm.action == "cancel_recording":
                    data = self.process_recorder.cancel_recording()
                elif parsed_rm.action == "stop_recording":
                    rec_name, rec_triggers, rec_icon, rec_steps = self.process_recorder.stop_recording(
                        name=parsed_rm.name,
                        trigger_phrases=parsed_rm.trigger_phrases or None,
                        icon=parsed_rm.icon if "icon" in raw_args else None,
                    )
                    compiled_steps = compile_recorded_steps_to_routine_steps(rec_steps)
                    if not compiled_steps:
                        raise ValueError(
                            f"No replayable steps were recorded for '{rec_name}'. Execute the actual desktop/browser actions while recording is active before calling stop_recording."
                        )
                    saved_r, err_r = self.memory.upsert_routine(
                        RoutineUpsertRequest(
                            id=parsed_rm.id,
                            name=rec_name[:80],
                            trigger_phrases=rec_triggers,
                            steps=compiled_steps,
                            source="agent",
                            icon=rec_icon,  # type: ignore[arg-type]
                        )
                    )
                    if err_r or saved_r is None:
                        raise ValueError(err_r or "Recorded routine save rejected.")
                    data = {
                        "saved": True,
                        "recording": False,
                        "routine": saved_r.model_dump(),
                        "step_count": len(saved_r.steps),
                        "steps_summary": [f"{idx}. {s.label or s.kind}" for idx, s in enumerate(saved_r.steps, start=1)],
                    }
                elif parsed_rm.action == "save_last_process":
                    target_name = (parsed_rm.name or "").strip()
                    if not target_name:
                        raise ValueError("Provide 'name' to save the last verified process.")
                    recorded_steps = self.process_recorder.snapshot()
                    if not recorded_steps:
                        raise ValueError("No verified recent process steps found to save yet.")
                    pb_req = compile_session_trace_to_playbook(
                        target_name,
                        recorded_steps,
                        trigger_phrases=parsed_rm.trigger_phrases or [target_name],
                    )
                    if pb_req is None:
                        raise ValueError("Could not compile recorded process steps.")
                    saved_pb, err_pb = self.memory.upsert_playbook(pb_req)
                    if err_pb or saved_pb is None:
                        raise ValueError(err_pb or "Playbook save rejected.")
                    saved_r, err_pr = self.memory.promote_playbook_to_routine(
                        saved_pb.id,
                        name=target_name,
                        trigger_phrases=parsed_rm.trigger_phrases or [target_name],
                    )
                    data = {
                        "saved": True,
                        "playbook": saved_pb.model_dump(),
                        "routine": saved_r.model_dump() if saved_r else None,
                        "step_count": len(saved_pb.steps),
                        **({"routine_error": err_pr} if err_pr else {}),
                    }
                else:  # run
                    target_q = parsed_rm.id or parsed_rm.name or ""
                    found_r = self.memory.find_routine_by_trigger(target_q)
                    if found_r is None:
                        raise ValueError(f"No routine matching '{target_q}' found.")
                    rt_key = self._resolve_api_key(req)

                    def _rt_on_confirm(explanation: str, action: str, args: dict[str, Any]) -> bool:
                        if not websocket or not self.loop or self.loop.is_closed():
                            return False
                        run_ref = lease.run_id if lease else req.request_id
                        rev_ref = lease.revision if lease else 1
                        act_digest = compute_digest({"action": action, "args": args})
                        conf = self.run_manager.create_confirmation(
                            owner_id=owner_id,
                            run_id=run_ref,
                            revision=rev_ref,
                            action_digest=act_digest,
                            ttl_seconds=45.0,
                        )
                        asyncio.run_coroutine_threadsafe(
                            websocket.send_json(
                                {
                                    "v": 2,
                                    "type": "computer_use_confirm",
                                    "request_id": req.request_id,
                                    "run_id": run_ref,
                                    "revision": rev_ref,
                                    "confirm_id": conf.confirm_id,
                                    "action_id": act_digest[:12],
                                    "action": action,
                                    "target": action[:100],
                                    "effect_preview": explanation,
                                    "explanation": explanation,
                                    "expires_in_ms": 45000,
                                    "args": args,
                                }
                            ),
                            self.loop,
                        )
                        approved, _ = self.run_manager.wait_for_confirmation(
                            conf, lease.cancel_event if lease else None
                        )
                        asyncio.run_coroutine_threadsafe(
                            websocket.send_json(
                                {
                                    "v": 2,
                                    "type": "computer_use_confirm_done",
                                    "request_id": req.request_id,
                                    "confirm_id": conf.confirm_id,
                                    "approved": approved,
                                }
                            ),
                            self.loop,
                        )
                        return approved

                    data = self.routine_runner.run(
                        found_r,
                        params=parsed_rm.params or None,
                        api_key=rt_key,
                        safety_mode=req.safety_mode,
                        cancel_event=lease.cancel_event if lease else None,
                        on_confirm=_rt_on_confirm if websocket else None,
                    )
                    if data.get("ok"):
                        self.memory.record_error_lesson_prevented(tool_name="routine_manage")
                    elif data.get("state") in ("partial", "failed"):
                        ref = distill_failure_reflection(
                            goal=found_r.name,
                            stopped_reason=str(data.get("truth_gate", {}).get("stopped_reason") or data.get("state") or "routine_failed"),
                            summary=str(data.get("summary") or ""),
                            tool_name="routine_manage",
                            missing_steps=list(data.get("missing_steps") or []),
                            verification_evidence=str(data.get("verification_evidence") or ""),
                        )
                        if ref is not None:
                            self.memory.record_error_lesson(ref)
            elif name == "teach_task":
                parsed_tt = TeachTaskArgs.model_validate(raw_args)
                if parsed_tt.action == "start":
                    self.process_recorder.clear()
                    data = self.demo_recorder.start(
                        parsed_tt.task_name or "Taught Task",
                        narration=parsed_tt.narration or "",
                        trigger_phrases=parsed_tt.trigger_phrases,
                    )
                elif parsed_tt.action == "narrate":
                    data = self.demo_recorder.add_narration(parsed_tt.narration or "")
                elif parsed_tt.action == "status":
                    data = {"ok": True, **self.demo_recorder.status()}
                elif parsed_tt.action == "cancel":
                    data = self.demo_recorder.cancel()
                else:  # stop
                    tt_key = self._resolve_api_key(req)
                    data = self.demo_recorder.stop(
                        api_key=tt_key,
                        task_name=parsed_tt.task_name,
                        narration=parsed_tt.narration or "",
                        auto_parameterize=parsed_tt.auto_parameterize,
                    )
            elif name == "record_correction":
                parsed_rc = RecordCorrectionArgs.model_validate(raw_args)
                data = capture_user_correction(
                    self.memory,
                    mistake=parsed_rc.mistake,
                    correct_behavior=parsed_rc.correct_behavior,
                    app_process=parsed_rc.app_process or self._get_active_process_name(),
                    domain=parsed_rc.domain or "",
                    preferred_browser=parsed_rc.preferred_browser,
                    save_as_preference=parsed_rc.save_as_preference,
                )
                if data.get("preferred_browser"):
                    self.apply_preferences(self.memory.get_preferences())
            elif name == "app_manage":
                parsed_am = AppManageArgs.model_validate(raw_args)
                data = self._execute_app_manage(parsed_am)
            elif name == "memory_manage":
                parsed_mm = MemoryManageArgs.model_validate(raw_args)
                if parsed_mm.action == "save":
                    if not parsed_mm.title or not parsed_mm.content:
                        raise ValueError("Both 'title' and 'content' are required for memory_manage(action='save').")
                    saved_item, sec_err = self.memory.upsert(
                        MemoryUpsertRequest(
                            category=parsed_mm.category,
                            canonical_key=parsed_mm.key,
                            app_process=parsed_mm.app_process or "",
                            title=parsed_mm.title,
                            content=parsed_mm.content,
                        )
                    )
                    if sec_err is not None or saved_item is None:
                        raise ValueError(sec_err or "Memory write rejected.")
                    data = {"saved": True, "item": saved_item.model_dump(), "stats": self.memory.stats()}
                elif parsed_mm.action == "search":
                    hits = self.memory.search(
                        parsed_mm.query or parsed_mm.title or "",
                        category=parsed_mm.category if "category" in raw_args else None,
                        app_process=parsed_mm.app_process,
                        limit=8,
                    )
                    data = {"items": [h.model_dump() for h in hits], "count": len(hits)}
                elif parsed_mm.action == "list":
                    items = self.memory.list_items(
                        category=parsed_mm.category if "category" in raw_args else None,
                        app_process=parsed_mm.app_process,
                        limit=25,
                    )
                    data = {"items": [i.model_dump() for i in items], "count": len(items), "stats": self.memory.stats()}
                else:  # forget
                    target_k = parsed_mm.key or parsed_mm.title or parsed_mm.query or ""
                    if not target_k.strip():
                        raise ValueError("Provide 'key' (item id or canonical key) to forget a memory entry.")
                    removed = self.memory.forget(target_k)
                    data = {"forgotten": removed, "key": target_k, "stats": self.memory.stats()}
            elif name == "inspect_app_capabilities":
                parsed_ia = InspectAppCapabilitiesArgs.model_validate(raw_args)
                report = self.app_inspector.inspect_app(
                    title_or_process=parsed_ia.title_or_process,
                    deep=parsed_ia.deep,
                    save_to_memory=parsed_ia.save_to_memory,
                )
                data = report.model_dump()
            elif name == "uia_set_value":
                data = self.controller.uia_set_value(UiaSetValueArgs.model_validate(raw_args))
            elif name == "set_overlay_theme":
                parsed_th = SetOverlayThemeArgs.model_validate(raw_args)
                applied = self.overlay.set_theme(
                    bg_color=parsed_th.bg_color,
                    text_color=parsed_th.text_color,
                    accent_color=parsed_th.accent_color,
                )
                if parsed_th.persist:
                    self.memory.update_preferences(
                        {
                            "overlay_bg_color": applied["bg_color"],
                            "overlay_text_color": applied["text_color"],
                            "overlay_accent_color": applied["accent_color"],
                        }
                    )
                data = {"applied": True, "persisted": parsed_th.persist, **applied}
            elif name == "open_windows_setting":
                data = self.controller.open_windows_setting(OpenWindowsSettingArgs.model_validate(raw_args))
            elif name == "organize_windows":
                data = self.controller.organize_windows(OrganizeWindowsArgs.model_validate(raw_args))
            elif name == "quick_read_screen":
                parsed_qr = QuickReadScreenArgs.model_validate(raw_args)
                qr_key = self._resolve_api_key(req)
                data = quick_read(
                    source=parsed_qr.source,
                    question=parsed_qr.question,
                    path=parsed_qr.path,
                    monitor_index=parsed_qr.monitor_index,
                    api_key=qr_key,
                    controller=self.controller,
                    screen_service=self.screen,
                )
                if isinstance(data.get("telemetry"), dict):
                    self._emit_async_event(
                        {
                            "v": 2,
                            "type": "telemetry_update",
                            "source": "quick_read_screen",
                            **data["telemetry"],
                        }
                    )
            elif name == "deep_think":
                parsed_dt = DeepThinkArgs.model_validate(raw_args)
                dt_key = self._resolve_api_key(req)
                mem_brief = self.memory.build_execution_brief(
                    parsed_dt.prompt,
                    app_process=active_proc or None,
                    max_chars=1600,
                )
                data = run_deep_think(
                    prompt=parsed_dt.prompt,
                    context=parsed_dt.context,
                    include_screen=parsed_dt.include_screen,
                    include_clipboard=parsed_dt.include_clipboard,
                    paste_into_active_app=parsed_dt.paste_into_active_app,
                    press_enter=parsed_dt.press_enter,
                    monitor_index=parsed_dt.monitor_index,
                    api_key=dt_key,
                    controller=self.controller,
                    screen_service=self.screen,
                    memory_brief=mem_brief,
                )
                if isinstance(data.get("telemetry"), dict):
                    self._emit_async_event(
                        {
                            "v": 2,
                            "type": "telemetry_update",
                            "source": "deep_think",
                            **data["telemetry"],
                        }
                    )
            elif name == "mouse_draw_strokes":
                parsed_dr = MouseDrawStrokesArgs.model_validate(raw_args)
                mon = self.screen.get_monitor(1)
                if active_hwnd:
                    try:
                        awins = [w for w in self.controller.list_windows(ListWindowsArgs(max_results=20)) if w.hwnd == active_hwnd]
                        if awins:
                            mon = self.controller._monitor_for_point(
                                awins[0].left + max(1, awins[0].width // 2),
                                awins[0].top + max(1, awins[0].height // 2),
                            )
                    except Exception:
                        pass
                reg = CanvasRegistration(
                    canvas_id=parsed_dr.canvas_id,
                    frame_id=parsed_dr.frame_id,
                    hwnd=active_hwnd,
                    safe_rect=RectPx(mon.left + 80, mon.top + 140, max(200, mon.width - 160), max(200, mon.height - 220)),
                )
                data = execute_stroke_batch(
                    parsed_dr,
                    reg,
                    move_fn=lambda px, py: self.controller._move_cursor_exact(px, py),
                    down_fn=lambda px, py: self.controller.mouse_button_hold(
                        int(round(((px - mon.left) / max(1, mon.width - 1)) * 1000)),
                        int(round(((py - mon.top) / max(1, mon.height - 1)) * 1000)),
                        button="left",
                        down=True,
                        monitor_index=mon.index,
                    ),
                    up_fn=lambda px, py: self.controller.mouse_button_hold(
                        int(round(((px - mon.left) / max(1, mon.width - 1)) * 1000)),
                        int(round(((py - mon.top) / max(1, mon.height - 1)) * 1000)),
                        button="left",
                        down=False,
                        monitor_index=mon.index,
                    ),
                    cancel_event=lease.cancel_event if lease else None,
                )
            elif name == "list_windows":
                parsed = ListWindowsArgs.model_validate(raw_args)
                windows = [w.model_dump() for w in self.controller.list_windows(parsed)]
                vol, muted = self.controller._get_audio_state()
                data = {"windows": windows, "count": len(windows), "volume_percent": vol, "is_muted": muted}
                # Surface a clear hint when the MV3 extension sees live tabs in a browser whose
                # top-level window is hidden on another Virtual Desktop or DWM-cloaked.
                ext_status = self.browser_ext.status()
                ext_browser = str(ext_status.get("browser") or "").strip().lower()
                ext_tabs = int(ext_status.get("tab_count") or 0)
                fq_low = (parsed.filter_query or "").strip().lower()
                if (
                    bool(ext_status.get("connected"))
                    and ext_tabs > 0
                    and ext_browser in ("chrome", "edge", "brave", "firefox")
                    and (not fq_low or ext_browser in fq_low or "browser" in fq_low)
                ):
                    proc_map = {"chrome": "chrome.exe", "edge": "msedge.exe", "brave": "brave.exe", "firefox": "firefox.exe"}
                    target_proc = proc_map[ext_browser]
                    visible_match = any(str(w.get("process_name") or "").lower() == target_proc for w in windows)
                    if not visible_match:
                        cloaked_wins = self.controller.list_cloaked_browser_windows(ext_browser)
                        data["browser_ext_connected"] = True
                        data["browser_ext_browser"] = ext_browser
                        data["browser_ext_tab_count"] = ext_tabs
                        data["cloaked_browser_windows"] = len(cloaked_wins)
                        data["browser_ext_note"] = (
                            f"{ext_browser} IS running with {ext_tabs} open tab(s) via the Browser Companion Extension, "
                            f"but no uncloaked window is visible on the current desktop"
                            + (
                                f" ({len(cloaked_wins)} window(s) detected on another Virtual Desktop or shell-cloaked; use browser_tabs or tell the user to check Win+Tab)."
                                if cloaked_wins
                                else " (use browser_tabs to inspect/switch tabs before launching another browser window)."
                            )
                        )
            elif name == "focus_window":
                data = self.controller.focus_window(FocusWindowArgs.model_validate(raw_args))
            elif name == "manage_window":
                data = self.controller.manage_window(ManageWindowArgs.model_validate(raw_args))
            elif name == "close_window":
                data = self.controller.close_window(CloseWindowArgs.model_validate(raw_args))
            elif name == "open_url":
                parsed_url = OpenUrlArgs.model_validate(raw_args)
                if (
                    self.browser_ext.is_connected
                    and parsed_url.url.lower().startswith(("http://", "https://"))
                    and not parsed_url.incognito and not parsed_url.new_window
                    and parsed_url.browser in ("default", self.browser_ext.status().get("browser"))
                ):
                    try:
                        nav_kwargs: dict[str, Any] = {"same_tab": parsed_url.same_tab}
                        visible_win = self._visible_desktop_browser_window(parsed_url.browser)
                        if visible_win is None:
                            nav_kwargs["force_new_window"] = True
                        elif visible_win.title:
                            nav_kwargs["preferred_window_title"] = visible_win.title
                        ext_nav = self.browser_ext.navigate_tab_sync(parsed_url.url, **nav_kwargs)
                        if ext_nav.get("ok"):
                            nav_tab_id = ext_nav.get("tab_id")
                            reused_visible_window = bool(
                                visible_win is not None
                                and ext_nav.get("matched_visible_window") is True
                            )
                            focus_meta = self._ensure_extension_tab_visible(
                                parsed_url.browser,
                                tab_id=nav_tab_id if isinstance(nav_tab_id, int) else None,
                                url_hint=parsed_url.url,
                                title_hint=str(ext_nav.get("title") or "") or None,
                                verify_tab_match=True,
                                allow_adopt=not reused_visible_window,
                            )
                            if reused_visible_window and focus_meta.get("tab_window_mismatch"):
                                # The tab was created directly inside the visible desktop window;
                                # Chrome is still loading/redirecting/updating its title bar.
                                focus_meta = {
                                    "window_ready": True,
                                    "focus_acquired": True,
                                    "focused_window": focus_meta.get("focused_window") or visible_win.title,
                                    "navigation_state": str(ext_nav.get("load_status") or "loading"),
                                }
                            if (
                                not reused_visible_window
                                and not focus_meta.get("window_ready")
                                and not focus_meta.get("cloaked_window_count")
                                and not parsed_url.same_tab
                                and isinstance(nav_tab_id, int)
                                and nav_tab_id > 0
                            ):
                                try:
                                    self.browser_ext.close_tab_sync(tab_id=nav_tab_id)
                                    focus_meta["orphan_tab_cleaned"] = True
                                except Exception:
                                    pass
                            data = {
                                "opened": True,
                                "url": parsed_url.url,
                                "same_tab": parsed_url.same_tab,
                                "tab_id": nav_tab_id,
                                "window_id": focus_meta.get("window_id", ext_nav.get("window_id")),
                                "via": "extension",
                                **focus_meta,
                            }
                        else:
                            data = self.controller.open_url(parsed_url)
                    except ValueError:
                        raise
                    except Exception:
                        data = self.controller.open_url(parsed_url)
                else:
                    data = self.controller.open_url(parsed_url)
            elif name == "web_search":
                parsed_ws = WebSearchArgs.model_validate(raw_args)
                ext_browser = str(self.browser_ext.status().get("browser") or "").strip().lower()
                if self.browser_ext.is_connected and parsed_ws.browser in ("default", ext_browser):
                    from urllib.parse import quote_plus
                    q_enc = quote_plus(parsed_ws.query)
                    search_urls = {
                        "google": f"https://www.google.com/search?q={q_enc}",
                        "youtube": f"https://www.youtube.com/results?search_query={q_enc}",
                        "maps": f"https://www.google.com/maps/search/{q_enc}",
                        "perplexity": f"https://www.perplexity.ai/search?q={q_enc}",
                        "bing": f"https://www.bing.com/search?q={q_enc}",
                        "duckduckgo": f"https://duckduckgo.com/?q={q_enc}",
                        "github": f"https://github.com/search?q={q_enc}",
                    }
                    target_url = search_urls.get(parsed_ws.engine, search_urls["google"])
                    try:
                        ws_nav_kwargs: dict[str, Any] = {"same_tab": parsed_ws.same_tab}
                        visible_win = self._visible_desktop_browser_window(parsed_ws.browser)
                        if visible_win is None:
                            ws_nav_kwargs["force_new_window"] = True
                        elif visible_win.title:
                            ws_nav_kwargs["preferred_window_title"] = visible_win.title
                        ext_nav = self.browser_ext.navigate_tab_sync(target_url, **ws_nav_kwargs)
                        if ext_nav.get("ok"):
                            nav_tab_id = ext_nav.get("tab_id")
                            reused_visible_window = bool(
                                visible_win is not None
                                and ext_nav.get("matched_visible_window") is True
                            )
                            focus_meta = self._ensure_extension_tab_visible(
                                parsed_ws.browser,
                                tab_id=nav_tab_id if isinstance(nav_tab_id, int) else None,
                                url_hint=target_url,
                                title_hint=str(ext_nav.get("title") or "") or None,
                                verify_tab_match=True,
                                allow_adopt=not reused_visible_window,
                            )
                            if reused_visible_window and focus_meta.get("tab_window_mismatch"):
                                focus_meta = {
                                    "window_ready": True,
                                    "focus_acquired": True,
                                    "focused_window": focus_meta.get("focused_window") or visible_win.title,
                                    "navigation_state": str(ext_nav.get("load_status") or "loading"),
                                }
                            if (
                                not reused_visible_window
                                and not focus_meta.get("window_ready")
                                and not focus_meta.get("cloaked_window_count")
                                and not parsed_ws.same_tab
                                and isinstance(nav_tab_id, int)
                                and nav_tab_id > 0
                            ):
                                try:
                                    self.browser_ext.close_tab_sync(tab_id=nav_tab_id)
                                    focus_meta["orphan_tab_cleaned"] = True
                                except Exception:
                                    pass
                            data = {
                                "opened": True,
                                "engine": parsed_ws.engine,
                                "query": parsed_ws.query,
                                "url": target_url,
                                "same_tab": parsed_ws.same_tab,
                                "tab_id": nav_tab_id,
                                "window_id": focus_meta.get("window_id", ext_nav.get("window_id")),
                                "via": "extension",
                                **focus_meta,
                            }
                        else:
                            data = self.controller.web_search(parsed_ws)
                    except ValueError:
                        raise
                    except Exception:
                        data = self.controller.web_search(parsed_ws)
                else:
                    data = self.controller.web_search(parsed_ws)
            elif name == "browser_tabs":
                parsed_btabs = BrowserTabsArgs.model_validate(raw_args)
                if parsed_btabs.action == "list":
                    data = self.browser_ext.list_tabs_sync()
                    if isinstance(data, dict) and data.get("ok"):
                        has_visible_win = self._has_visible_desktop_browser()
                        data = {**data, "visible_desktop_window": has_visible_win}
                        if not has_visible_win and data.get("tabs"):
                            data["visibility_note"] = (
                                "No visible desktop browser window is currently open on this desktop. "
                                "These tabs belong to a hidden, background, or other-Virtual-Desktop window; "
                                "switching to one or opening a URL will adopt or create a visible window."
                            )
                elif parsed_btabs.action == "switch":
                    data = self.browser_ext.switch_tab_sync(tab_id=parsed_btabs.tab_id, query=parsed_btabs.query)
                    if data.get("ok"):
                        sw_tab_id = data.get("tab_id") if isinstance(data.get("tab_id"), int) else parsed_btabs.tab_id
                        focus_meta = self._ensure_extension_tab_visible(
                            tab_id=sw_tab_id if isinstance(sw_tab_id, int) else None,
                            url_hint=str(data.get("url") or parsed_btabs.query or ""),
                            title_hint=str(data.get("title") or "") or None,
                            verify_tab_match=True,
                        )
                        data = {**data, **focus_meta}
                else:
                    data = self.browser_ext.close_tab_sync(tab_id=parsed_btabs.tab_id, query=parsed_btabs.query)
            elif name == "browser_read_page":
                parsed_brp = BrowserReadPageArgs.model_validate(raw_args)
                data = self.browser_ext.read_dom_sync(
                    tab_id=parsed_brp.tab_id, max_elements=parsed_brp.max_elements
                )
                if data.get("ok"):
                    brp_tab_id = data.get("tab_id") if isinstance(data.get("tab_id"), int) else parsed_brp.tab_id
                    focus_meta = self._ensure_extension_tab_visible(
                        tab_id=brp_tab_id if isinstance(brp_tab_id, int) else None,
                        url_hint=str(data.get("url") or ""),
                        title_hint=str(data.get("title") or "") or None,
                        verify_tab_match=True,
                        allow_adopt=False,
                    )
                    if focus_meta.get("window_ready"):
                        if focus_meta.get("focused_window"):
                            data = {**data, "focused_window": focus_meta["focused_window"]}
                        if focus_meta.get("adopted_window"):
                            data = {**data, "adopted_window": True}
                    else:
                        data = {**data, **focus_meta}
            elif name == "browser_act":
                parsed_ba = BrowserActArgs.model_validate(raw_args)
                if parsed_ba.action == "click":
                    data = self.browser_ext.dom_act_sync(
                        "dom_click",
                        tab_id=parsed_ba.tab_id,
                        ref=parsed_ba.ref,
                        target=parsed_ba.target,
                        selector=parsed_ba.selector,
                    )
                elif parsed_ba.action == "search":
                    data = self.browser_ext.dom_act_sync(
                        "dom_type",
                        tab_id=parsed_ba.tab_id,
                        ref=parsed_ba.ref,
                        target=parsed_ba.target or "search",
                        selector=parsed_ba.selector,
                        text=parsed_ba.text or "",
                        press_enter=True,
                        clear_first=True,
                    )
                else:
                    data = self.browser_ext.dom_act_sync(
                        "dom_type",
                        tab_id=parsed_ba.tab_id,
                        ref=parsed_ba.ref,
                        target=parsed_ba.target,
                        selector=parsed_ba.selector,
                        text=parsed_ba.text or "",
                        press_enter=parsed_ba.press_enter,
                        clear_first=parsed_ba.clear_first,
                    )
                if data.get("ok"):
                    ba_tab_id = data.get("tab_id") if isinstance(data.get("tab_id"), int) else parsed_ba.tab_id
                    focus_meta = self._ensure_extension_tab_visible(
                        tab_id=ba_tab_id if isinstance(ba_tab_id, int) else None,
                        url_hint=str(data.get("url") or ""),
                        title_hint=str(data.get("title") or "") or None,
                        verify_tab_match=True,
                        allow_adopt=False,
                    )
                    if focus_meta.get("window_ready"):
                        if focus_meta.get("focused_window"):
                            data = {**data, "focused_window": focus_meta["focused_window"]}
                        if focus_meta.get("adopted_window"):
                            data = {**data, "adopted_window": True}
                    else:
                        data = {**data, **focus_meta}
            elif name == "launch_app":
                data = self.controller.launch_app(LaunchAppArgs.model_validate(raw_args))
            elif name == "inspect_ui":
                data = self.controller.inspect_ui(InspectUiArgs.model_validate(raw_args))
            elif name == "click_ui_element":
                data = self.controller.click_ui_element(ClickUiElementArgs.model_validate(raw_args))
            elif name == "get_cursor_info":
                GetCursorInfoArgs.model_validate(raw_args)
                data = self.controller.get_cursor_info()
            elif name == "draw_on_screen":
                data = self.controller.draw_on_screen(DrawOnScreenArgs.model_validate(raw_args))
            elif name == "capture_screen":
                parsed_cap = CaptureScreenArgs.model_validate(raw_args)
                frame = self.screen.capture_jpeg(
                    monitor_index=parsed_cap.monitor_index,
                    max_width=parsed_cap.max_width,
                    jpeg_quality=68,
                    high_quality_resize=True,
                    skip_if_unchanged=False,
                )
                active_title = self.controller._get_window_title(self.controller._get_active_hwnd())
                cursor = self.controller.get_cursor_info()
                image_b64 = frame.base64_jpeg
                data = {
                    "captured": True,
                    "monitor_index": frame.monitor_index,
                    "image_width": frame.width,
                    "image_height": frame.height,
                    "capture_ms": frame.capture_ms,
                    "redacted_regions": frame.redacted_regions,
                    "active_window": active_title or None,
                    "cursor": cursor,
                }
            elif name == "mouse_click":
                data = self.controller.mouse_click(MouseClickArgs.model_validate(raw_args))
            elif name == "mouse_move_drag":
                data = self.controller.mouse_move_drag(MouseMoveDragArgs.model_validate(raw_args))
            elif name == "mouse_scroll":
                data = self.controller.mouse_scroll(MouseScrollArgs.model_validate(raw_args))
            elif name == "keyboard_type":
                data = self.controller.keyboard_type(KeyboardTypeArgs.model_validate(raw_args))
            elif name == "calculator_compute":
                data = self.controller.calculator_compute(CalculatorComputeArgs.model_validate(raw_args).expression)
            elif name == "keyboard_hotkey":
                data = self.controller.keyboard_hotkey(KeyboardHotkeyArgs.model_validate(raw_args))
            elif name == "media_control":
                data = self.controller.media_control(MediaControlArgs.model_validate(raw_args))
            elif name == "clipboard_action":
                data = self.controller.clipboard_action(ClipboardActionArgs.model_validate(raw_args))
            elif name == "file_action":
                data = self.controller.file_action(FileActionArgs.model_validate(raw_args))
            elif name == "get_system_info":
                GetSystemInfoArgs.model_validate(raw_args)
                data = self.controller.get_system_info()
            elif name == "run_command":
                data = self.controller.run_command(
                    RunCommandArgs.model_validate(raw_args),
                    cancel_event=lease.cancel_event if lease else None,
                )
            elif name == "system_power":
                data = self.controller.system_power(SystemPowerArgs.model_validate(raw_args))
            else:
                raise ValueError(f"Unknown tool '{name}'.")

            elapsed = round((time.perf_counter() - started) * 1000.0, 2)
            ok_tool, err_tool = reduce_direct_tool_result(name, data)
            if ok_tool:
                if name in MUTATING_TOOLS and name != "computer_use":
                    self.process_recorder.record(
                        tool_name=name,
                        args=raw_args,
                        label=f"{name.replace('_', ' ')}",
                        evidence="ok",
                        result_data=data if isinstance(data, dict) else None,
                    )
            elif err_tool:
                self.record_tool_error(name, err_tool, elapsed)
                les_req = classify_tool_error_lesson(name, raw_args, err_tool, app_process=active_proc or self._get_active_process_name())
                if les_req is not None:
                    saved_les, _ = self.memory.record_error_lesson(les_req)
                    if saved_les is not None and saved_les.resolution and isinstance(data, dict):
                        data["learned_hint"] = saved_les.resolution
            if isinstance(data, dict) and "truth_gate" not in data:
                data["truth_gate"] = build_truth_gate(
                    verified=ok_tool,
                    state="succeeded" if ok_tool else str(data.get("state") or "failed"),
                    observed_evidence=str(data.get("summary") or data.get("hint") or err_tool or f"{name} completed."),
                    missing_steps=list(data.get("missing_steps") or []),
                    stopped_reason=None if ok_tool else str(data.get("status") or "tool_failed"),
                )
            if ok_tool:
                self.memory.record_error_lesson_prevented(
                    app_process=active_proc or self._get_active_process_name(),
                    tool_name=name,
                )
            res = ToolExecutionResult(
                request_id=req.request_id,
                tool_name=name,
                ok=ok_tool,
                execution_ms=elapsed,
                data=data,
                error=err_tool,
                image_base64=image_b64,
            )
            if lease:
                self.overlay.clear_agent_cursor()
                self.run_manager.finalize_lease(
                    lease.run_id,
                    status="succeeded" if ok_tool else "failed",
                    terminal_result={"ok": ok_tool, "error": err_tool},
                )
            diag_fields: dict[str, Any] = {}
            if isinstance(data, dict):
                for key in ("via", "tab_id", "window_id", "focus_acquired", "window_ready", "cloaked_window_count", "count"):
                    if key in data and data[key] is not None:
                        diag_fields[key] = data[key]
                if data.get("focused_window"):
                    diag_fields["focused_window"] = scrub_sensitive_text(str(data["focused_window"]), max_len=120)
                if data.get("focus_warning"):
                    diag_fields["focus_warning"] = scrub_sensitive_text(str(data["focus_warning"]), max_len=180)
                if data.get("browser_ext_note"):
                    diag_fields["browser_ext_note"] = scrub_sensitive_text(str(data["browser_ext_note"]), max_len=180)
            self.session_log.record(
                source="tool",
                level="info" if ok_tool else "error",
                event="tool_result",
                run_id=lease.run_id if lease else None,
                request_id=req.request_id,
                data={
                    "tool": name,
                    "ok": ok_tool,
                    "execution_ms": elapsed,
                    **diag_fields,
                    **({"error": scrub_sensitive_text(err_tool, max_len=200)} if err_tool else {}),
                    **({"learned_hint": scrub_sensitive_text(str(data.get("learned_hint")), max_len=140)} if isinstance(data, dict) and data.get("learned_hint") else {}),
                },
            )
            return res
        except ValidationError as exc:
            elapsed = round((time.perf_counter() - started) * 1000.0, 2)
            first_err = exc.errors()[0] if exc.errors() else {}
            loc = ".".join(str(p) for p in first_err.get("loc", ()))
            safe_msg = f"Invalid tool arguments{f' at {loc}' if loc else ''}: {first_err.get('msg', 'validation failed')}"
            self.record_tool_error(name, safe_msg, elapsed)
            if lease:
                self.overlay.clear_agent_cursor()
                self.run_manager.finalize_lease(lease.run_id, status="failed", terminal_result={"ok": False, "error": safe_msg})
            return ToolExecutionResult(request_id=req.request_id, tool_name=name, ok=False, execution_ms=elapsed, error=safe_msg)
        except Exception as exc:
            elapsed = round((time.perf_counter() - started) * 1000.0, 2)
            safe_msg = scrub_sensitive_text(str(exc), max_len=280)
            self.record_tool_error(name, safe_msg, elapsed)
            if lease:
                self.overlay.clear_agent_cursor()
                self.run_manager.finalize_lease(lease.run_id, status="failed", terminal_result={"ok": False, "error": safe_msg})
            return ToolExecutionResult(request_id=req.request_id, tool_name=name, ok=False, execution_ms=elapsed, error=safe_msg)
        finally:
            if lease:
                self.controller.set_active_generation(None)


runtime = BridgeRuntime()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    runtime.loop = asyncio.get_running_loop()
    runtime.hotkeys.start()
    runtime.arbiter.start()
    runtime.session_log.record(
        source="backend",
        level="info",
        event="bridge_started",
        data={
            "version": BRIDGE_VERSION,
            "desktop_mode": bool(os.environ.get("PILL_DESKTOP_MODE")),
        },
    )
    startup_sync_stop = threading.Event()
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        def _startup_brain_sync() -> None:
            # Delay background discovery/log mining so cold startup stays snappy.
            if startup_sync_stop.wait(20.0):
                return
            try:
                has_cached_apps = runtime.memory.stats().get("installed_app", 0) > 0
                if not has_cached_apps:
                    runtime.rescan_installed_apps(force_refresh=False)
            except Exception:
                pass
            if startup_sync_stop.is_set():
                return
            try:
                runtime.analyze_error_logs()
            except Exception:
                pass

        threading.Thread(target=_startup_brain_sync, name="brain-startup-sync", daemon=True).start()
    try:
        yield
    finally:
        startup_sync_stop.set()
        runtime.session_log.record(source="backend", level="info", event="bridge_stopping")
        if runtime.demo_recorder.is_recording:
            runtime.demo_recorder.cancel()
        runtime.run_manager.emergency_stop_global()
        runtime.arbiter.stop()
        runtime.browser_agent.close()
        runtime.hotkeys.stop()
        runtime.overlay.stop()


app = FastAPI(title=f"{APP_NAME} — Bridge", version=BRIDGE_VERSION, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^http://(127\.0\.0\.1|localhost)(:\d+)?$",
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-Gemini-Api-Key", "X-Credential-Id", "X-Pill-Capability"],
)


def _require_http_auth(request: Request) -> None:
    if not runtime.authorizer.check_host(request.headers.get("host")):
        raise HTTPException(status_code=403, detail="Disallowed Host header.")
    if not runtime.authorizer.check_capability(request.headers.get("x-pill-capability")):
        raise HTTPException(status_code=401, detail="Missing or invalid bridge capability.")


@app.get("/api/health")
async def health(request: Request) -> dict[str, Any]:
    if not runtime.authorizer.check_host(request.headers.get("host")):
        raise HTTPException(status_code=403, detail="Disallowed Host header.")
    base_payload: dict[str, Any] = {
        "status": "ok",
        "service": f"{APP_SLUG}-bridge",
        "version": BRIDGE_VERSION,
        "protocol_version": 2,
    }
    # Unauthenticated callers receive minimal liveness metadata only.
    if not runtime.authorizer.check_capability(request.headers.get("x-pill-capability")):
        return base_payload
    monitors = await asyncio.to_thread(runtime.screen.list_monitors)
    vol, muted = await asyncio.to_thread(runtime.controller._get_audio_state)
    return {
        **base_payload,
        "monitors": [m.model_dump() for m in monitors],
        "volume_percent": vol,
        "is_muted": muted,
        "hotkeys": runtime.hotkeys.registered_hotkeys,
        "computer_use_models": list(COMPUTER_USE_MODEL_CASCADE),
        "default_computer_use_model": DEFAULT_COMPUTER_USE_MODEL,
        "agent_browser_available": probe_playwright_available()[0],
        "emergency_stopped": runtime.run_manager.input_guard.is_emergency_stopped,
        "credential": runtime.vault.status(),
        "preferences": runtime.memory.get_preferences().model_dump(),
        "memory_stats": runtime.memory.stats(),
        "input_arbiter": {
            "hooks_installed": runtime.arbiter.get_state().hooks_installed,
            "preempted": runtime.arbiter.is_preempted,
        },
        "privacy_shield": runtime.privacy_shield.status(),
        "browser_ext": runtime.browser_ext.status(),
        "rea_tools": probe_re_tools().model_dump(),
        "session_debug": runtime.session_log.status(),
    }


@app.post("/api/debug/events")
async def ingest_debug_events(request: Request) -> dict[str, Any]:
    """Ingest a bounded, Zero-Trust validated batch of frontend/Live/Electron debug events."""
    _require_http_auth(request)
    raw_body = await request.body()
    if len(raw_body) > MAX_CLIENT_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Debug event batch exceeds 64 KiB limit.")
    try:
        batch = ClientDebugEventBatch.model_validate_json(raw_body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=scrub_sensitive_text(str(exc), max_len=240)) from exc
    return runtime.session_log.ingest_client_events(batch)


@app.get("/api/debug/status")
async def get_debug_status(request: Request) -> dict[str, Any]:
    """Return compact counters for the active session debug flight recorder."""
    _require_http_auth(request)
    return runtime.session_log.status()


@app.post("/api/debug/live-report")
async def get_live_report(request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    raw = await request.body()
    if len(raw) > 256 * 1024:
        raise HTTPException(status_code=413, detail="Live report query too large")
    try:
        query = LiveReportQuery.model_validate_json(raw)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="Invalid Live report query") from exc
    if query.started_at.tzinfo is None or query.cutoff.tzinfo is None or query.cutoff < query.started_at:
        raise HTTPException(status_code=422, detail="Invalid Live report time range")
    if any(not item or len(item) > 80 for item in query.request_ids):
        raise HTTPException(status_code=422, detail="Invalid request identifier")
    return await asyncio.to_thread(runtime.session_log.read_live_report, query)


@app.get("/api/debug/session-log")
async def get_session_debug_log(
    request: Request,
    format: str = "markdown",
    include_transcripts: bool = True,
    include_backend_log: bool = True,
    max_events: int = 300,
    session_only: bool = True,
) -> dict[str, Any]:
    """Build and return a sanitized, paste-ready session debug bundle for AI debugging agents."""
    _require_http_auth(request)
    bundle_format = "json" if format.strip().lower() == "json" else "markdown"
    snapshot = await asyncio.to_thread(runtime.build_debug_runtime_snapshot)
    return await asyncio.to_thread(
        runtime.session_log.build_bundle,
        format=bundle_format,
        include_transcripts=include_transcripts,
        include_backend_log=include_backend_log,
        max_events=max_events,
        session_only=session_only,
        runtime_snapshot=snapshot,
    )


@app.post("/api/debug/session-log/new")
async def start_new_debug_session(request: Request) -> dict[str, Any]:
    """Rotate the in-memory session flight recorder to a fresh logical ``session_id``."""
    _require_http_auth(request)
    reason = "manual"
    try:
        body = await request.json()
        if isinstance(body, dict) and isinstance(body.get("reason"), str):
            reason = scrub_sensitive_text(body["reason"], max_len=64) or "manual"
    except Exception:
        pass
    return runtime.session_log.start_new_session(reason=reason)


@app.post("/api/debug/session-log/clear")
async def clear_debug_session(request: Request) -> dict[str, Any]:
    """Clear the in-memory session debug buffer without deleting rotating JSONL files."""
    _require_http_auth(request)
    return runtime.session_log.clear()


@app.get("/api/preferences")
async def get_preferences(request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    return {"preferences": runtime.memory.get_preferences().model_dump()}


@app.post("/api/preferences")
async def update_preferences(request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("Preferences payload must be a JSON object.")
        updated = runtime.memory.update_preferences(body)
        runtime.apply_preferences(updated)
        await runtime.broadcast({"v": 2, "type": "preferences_updated", "preferences": updated.model_dump()})
        return {"preferences": updated.model_dump()}
    except (ValidationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=scrub_sensitive_text(str(exc), max_len=240)) from exc


@app.get("/api/memory")
async def list_memory(
    request: Request,
    category: str | None = None,
    q: str | None = None,
    app_process: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    _require_http_auth(request)
    if q and q.strip():
        items = runtime.memory.search(q, category=category, app_process=app_process, limit=limit, touch_hits=False)  # type: ignore[arg-type]
    else:
        items = runtime.memory.list_items(category=category, app_process=app_process, limit=limit)  # type: ignore[arg-type]
    return {"items": [i.model_dump() for i in items], "stats": runtime.memory.stats()}


@app.post("/api/memory")
async def create_memory_item(payload: MemoryUpsertRequest, request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    item, err = runtime.memory.upsert(payload)
    if err is not None or item is None:
        raise HTTPException(status_code=400, detail=err or "Rejected memory item.")
    return {"item": item.model_dump(), "stats": runtime.memory.stats()}


@app.delete("/api/memory/{item_id}")
async def delete_memory_item(item_id: str, request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    deleted = runtime.memory.forget(item_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Memory item not found.")
    return {"deleted": True, "id": item_id, "stats": runtime.memory.stats()}


@app.post("/api/memory/reset")
async def reset_memory(request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    scope: MemoryResetScope = "all"
    try:
        body = await request.json()
        if isinstance(body, dict) and body.get("scope") in ("all", "procedures", "app_cards", "facts"):
            scope = body["scope"]
    except Exception:
        pass
    deleted = runtime.memory.reset(scope)
    return {"reset": True, "scope": scope, "deleted_count": deleted, "stats": runtime.memory.stats()}


@app.post("/api/voice-approval/classify")
async def classify_voice_approval_api(
    payload: VoiceApprovalClassifyRequest,
    request: Request,
    x_gemini_api_key: str | None = Header(default=None, alias="X-Gemini-Api-Key"),
    x_credential_id: str | None = Header(default=None, alias="X-Credential-Id"),
) -> dict[str, Any]:
    """Classify a spoken confirmation utterance using `gemini-3.5-flash-lite` + fail-closed guard."""
    _require_http_auth(request)
    resolved_key = (
        (runtime.vault.resolve(x_credential_id) if x_credential_id else None)
        or x_gemini_api_key
        or (runtime.vault.resolve(runtime.vault._default_id) if runtime.vault._default_id else None)
    )
    if not resolved_key or len(resolved_key.strip()) < 8:
        raise HTTPException(status_code=400, detail="Valid Gemini API key or credential handle is required for voice approval.")
    try:
        verdict = await asyncio.to_thread(classify_voice_approval, payload, api_key=resolved_key)
        return verdict.model_dump()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=scrub_sensitive_text(str(exc), max_len=200)) from exc
    except Exception as exc:
        diag = extract_provider_diagnostic(exc, stage="predict", extra_secrets=(resolved_key,))
        runtime.record_tool_error("voice_approval", diag.safe_message)
        raise HTTPException(status_code=502, detail=diag.safe_message) from exc


@app.get("/api/memory/brief")
async def get_memory_brief_api(
    request: Request,
    q: str = "",
    app_process: str | None = None,
    domain: str | None = None,
    max_chars: int = 1600,
) -> dict[str, Any]:
    """Return a bounded, prioritized brief of Learned App Aliases, Error Lessons, Playbooks, and App Cards."""
    _require_http_auth(request)
    brief = runtime.memory.build_execution_brief(
        q,
        app_process=app_process,
        domain=domain,
        max_chars=max(200, min(2200, int(max_chars))),
    )
    return {"brief": brief, "stats": runtime.memory.stats()}


@app.get("/api/app-bindings")
async def list_app_bindings_api(request: Request, limit: int = 50) -> dict[str, Any]:
    """List all persisted user-learned App Bindings."""
    _require_http_auth(request)
    items = runtime.memory.list_app_bindings(limit=limit)
    return {"bindings": [b.model_dump() for b in items], "count": len(items), "stats": runtime.memory.stats()}


@app.post("/api/app-bindings")
async def create_app_binding_api(payload: AppManageArgs, request: Request) -> dict[str, Any]:
    """Bind an active/named window or installed app to spoken aliases."""
    _require_http_auth(request)
    try:
        return await asyncio.to_thread(runtime._execute_app_manage, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=scrub_sensitive_text(str(exc), max_len=240)) from exc


@app.delete("/api/app-bindings/{binding_id}")
async def delete_app_binding_api(binding_id: str, request: Request) -> dict[str, Any]:
    """Delete a persisted App Binding by ID, canonical name, or alias."""
    _require_http_auth(request)
    deleted = runtime.memory.delete_app_binding(binding_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="App binding not found.")
    return {"deleted": True, "id": binding_id, "stats": runtime.memory.stats()}


@app.get("/api/apps/search")
async def search_apps_api(request: Request, q: str = "") -> dict[str, Any]:
    """Search installed Windows apps, open windows, and learned bindings."""
    _require_http_auth(request)
    return await asyncio.to_thread(runtime._execute_app_manage, AppManageArgs(action="search_installed", query=q))


@app.get("/api/apps/catalog")
async def list_installed_apps_catalog_api(request: Request, q: str = "", limit: int = 200) -> dict[str, Any]:
    """List or search the persisted SQLite Installed Apps Map."""
    _require_http_auth(request)
    items = runtime.memory.list_installed_apps(query=q, limit=limit)
    return {"apps": [a.model_dump() for a in items], "count": len(items), "stats": runtime.memory.stats()}


@app.post("/api/apps/rescan")
async def rescan_installed_apps_api(request: Request) -> dict[str, Any]:
    """Force-rescan Windows Start Menu, Taskbar, Desktop, AppsFolder, and Registry into SQLite."""
    _require_http_auth(request)
    return await asyncio.to_thread(runtime.rescan_installed_apps, force_refresh=True)


@app.post("/api/apps/catalog/{app_id}/pin")
async def pin_installed_app_api(app_id: str, request: Request) -> dict[str, Any]:
    """Toggle pinned priority for an entry in the Installed Apps Map."""
    _require_http_auth(request)
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    pinned = bool(body.get("pinned", True))
    updated = runtime.memory.set_installed_app_pinned(app_id, pinned)
    if updated is None:
        raise HTTPException(status_code=404, detail="Installed app entry not found.")
    return {"app": updated.model_dump()}


@app.get("/api/teach/status")
async def teach_status_api(request: Request) -> dict[str, Any]:
    """Return current Teach-by-Demonstration recording status and captured step count."""
    _require_http_auth(request)
    return {"ok": True, **runtime.demo_recorder.status()}


@app.post("/api/teach/start")
async def teach_start_api(request: Request) -> dict[str, Any]:
    """Start Teach Mode recording to learn a task from a single user demonstration."""
    _require_http_auth(request)
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    parsed = TeachTaskArgs.model_validate({"action": "start", **body})
    return runtime.demo_recorder.start(
        parsed.task_name or "Taught Task",
        narration=parsed.narration or "",
        trigger_phrases=parsed.trigger_phrases,
    )


@app.post("/api/teach/stop")
async def teach_stop_api(request: Request) -> dict[str, Any]:
    """Stop Teach Mode recording, compile into a parameterized Routine, and persist it."""
    _require_http_auth(request)
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    parsed = TeachTaskArgs.model_validate({"action": "stop", **body})
    api_key = request.headers.get("x-gemini-api-key")
    cred_id = request.headers.get("x-credential-id")
    resolved_key = runtime.vault.resolve(cred_id) if cred_id else (api_key or (runtime.vault.resolve(runtime.vault._default_id) if runtime.vault._default_id else None))
    return await asyncio.to_thread(
        runtime.demo_recorder.stop,
        api_key=resolved_key,
        task_name=parsed.task_name,
        narration=parsed.narration or "",
        auto_parameterize=parsed.auto_parameterize,
    )


@app.post("/api/teach/cancel")
async def teach_cancel_api(request: Request) -> dict[str, Any]:
    """Cancel an active Teach Mode recording without saving."""
    _require_http_auth(request)
    return runtime.demo_recorder.cancel()


@app.post("/api/lessons/analyze")
async def analyze_lessons_api(request: Request) -> dict[str, Any]:
    """Mine recent RunTrace JSONL logs into reliability stats and recurring error lessons."""
    _require_http_auth(request)
    report = await asyncio.to_thread(runtime.analyze_error_logs)
    items = runtime.memory.list_error_lessons(limit=50)
    return {"analysis": report, "lessons": [l.model_dump() for l in items], "count": len(items)}


@app.patch("/api/lessons/{lesson_id}")
async def update_lesson_api(lesson_id: str, request: Request) -> dict[str, Any]:
    """Pin, resolve/reactivate, or edit an existing Error Lesson from the Dashboard."""
    _require_http_auth(request)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON object body.")
    updated = runtime.memory.update_error_lesson(
        lesson_id,
        pinned=body.get("pinned") if "pinned" in body else None,
        status=body.get("status") if body.get("status") in ("active", "resolved") else None,
        avoid_rule=str(body["avoid_rule"]) if "avoid_rule" in body and body["avoid_rule"] is not None else None,
        resolution=str(body["resolution"]) if "resolution" in body and body["resolution"] is not None else None,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Error lesson not found.")
    return {"lesson": updated.model_dump()}


@app.post("/api/corrections")
async def record_correction_api(payload: RecordCorrectionArgs, request: Request) -> dict[str, Any]:
    """Record an explicit user correction as a pinned Error Lesson + standing preference."""
    _require_http_auth(request)
    res = capture_user_correction(
        runtime.memory,
        mistake=payload.mistake,
        correct_behavior=payload.correct_behavior,
        app_process=payload.app_process or "",
        domain=payload.domain or "",
        preferred_browser=payload.preferred_browser,
        save_as_preference=payload.save_as_preference,
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=str(res.get("error") or "Correction rejected."))
    if res.get("preferred_browser"):
        runtime.apply_preferences(runtime.memory.get_preferences())
    return res


@app.get("/api/lessons")
async def list_lessons_api(
    request: Request,
    app_process: str | None = None,
    domain: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    _require_http_auth(request)
    items = runtime.memory.list_error_lessons(app_process=app_process, domain=domain, limit=limit)
    return {
        "lessons": [l.model_dump() for l in items],
        "count": len(items),
        "analysis": runtime._last_log_analysis,
    }


@app.delete("/api/lessons/{lesson_id}")
async def delete_lesson_api(lesson_id: str, request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    deleted = runtime.memory.delete_error_lesson(lesson_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Error lesson not found.")
    return {"deleted": True, "id": lesson_id}


@app.get("/api/playbooks")
async def list_playbooks_api(
    request: Request,
    app_process: str | None = None,
    domain: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    _require_http_auth(request)
    items = runtime.memory.list_playbooks(app_process=app_process, domain=domain, limit=limit)
    return {"playbooks": [p.model_dump() for p in items], "count": len(items)}


@app.post("/api/playbooks/{playbook_id}/run")
async def run_playbook_api(playbook_id: str, request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    pb = runtime.memory.get_playbook(playbook_id)
    if pb is None:
        raise HTTPException(status_code=404, detail="Playbook not found.")
    steps = [
        s.deterministic_step
        if s.deterministic_step is not None
        else RoutineStep(kind="computer_use_step", args={"goal": s.fallback_goal or s.label, "max_steps": 6}, label=s.label)
        for s in pb.steps
    ]
    if not steps:
        raise HTTPException(status_code=400, detail="Playbook has no runnable steps.")
    from .memory_store import Routine as _Routine
    temp_r = _Routine(
        id=pb.id,
        name=pb.name,
        trigger_phrases=pb.trigger_phrases,
        steps=steps[:20],
        icon="zap",
        run_count=pb.success_count,
        last_run_utc=pb.last_run_utc,
        created_utc=pb.created_utc,
        updated_utc=pb.updated_utc,
    )
    api_key = request.headers.get("x-gemini-api-key")
    cred_id = request.headers.get("x-credential-id")
    resolved_key = runtime.vault.resolve(cred_id) if cred_id else (api_key or (runtime.vault.resolve(runtime.vault._default_id) if runtime.vault._default_id else None))
    pb_confirm = runtime.build_active_ws_confirm_callback(f"playbook_{pb.id}_{uuid.uuid4().hex[:8]}")
    raw_pb_mode = (request.headers.get("x-safety-mode") or "auto").strip().lower()
    pb_safety_mode = raw_pb_mode if raw_pb_mode in ("tiered", "auto", "confirm_all") else "auto"
    result = await asyncio.to_thread(
        runtime.routine_runner.run,
        temp_r,
        api_key=resolved_key,
        safety_mode=pb_safety_mode,
        on_confirm=pb_confirm,
    )
    runtime.memory.record_playbook_outcome(pb.id, succeeded=bool(result.get("ok")))
    return result


@app.post("/api/playbooks/{playbook_id}/promote")
async def promote_playbook_api(playbook_id: str, request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    saved, err = runtime.memory.promote_playbook_to_routine(playbook_id)
    if err or saved is None:
        raise HTTPException(status_code=400, detail=err or "Could not promote playbook.")
    return {"routine": saved.model_dump()}


@app.delete("/api/playbooks/{playbook_id}")
async def delete_playbook_api(playbook_id: str, request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    deleted = runtime.memory.delete_playbook(playbook_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Playbook not found.")
    return {"deleted": True, "id": playbook_id}


@app.get("/api/routines")
async def list_routines_api(request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    items = runtime.memory.list_routines(limit=50)
    return {"routines": [r.model_dump() for r in items], "count": len(items)}


@app.post("/api/routines")
async def upsert_routine_api(payload: RoutineUpsertRequest, request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    saved, err = runtime.memory.upsert_routine(payload)
    if err or saved is None:
        raise HTTPException(status_code=400, detail=err or "Routine rejected.")
    return {"routine": saved.model_dump()}


@app.delete("/api/routines/{routine_id}")
async def delete_routine_api(routine_id: str, request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    deleted = runtime.memory.delete_routine(routine_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Routine not found.")
    return {"deleted": True, "id": routine_id}


@app.post("/api/routines/{routine_id}/run")
async def run_routine_api(routine_id: str, request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    found = runtime.memory.find_routine_by_trigger(routine_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Routine not found.")
    run_params: dict[str, str] | None = None
    try:
        body = await request.json()
        if isinstance(body, dict) and isinstance(body.get("params"), dict):
            run_params = {str(k): str(v) for k, v in body["params"].items()}
    except Exception:
        run_params = None
    api_key = request.headers.get("x-gemini-api-key")
    cred_id = request.headers.get("x-credential-id")
    resolved_key = runtime.vault.resolve(cred_id) if cred_id else (api_key or (runtime.vault.resolve(runtime.vault._default_id) if runtime.vault._default_id else None))
    rt_confirm = runtime.build_active_ws_confirm_callback(f"routine_{found.id}_{uuid.uuid4().hex[:8]}")
    raw_rt_mode = (request.headers.get("x-safety-mode") or "auto").strip().lower()
    rt_safety_mode = raw_rt_mode if raw_rt_mode in ("tiered", "auto", "confirm_all") else "auto"
    result = await asyncio.to_thread(
        runtime.routine_runner.run,
        found,
        params=run_params,
        api_key=resolved_key,
        safety_mode=rt_safety_mode,
        on_confirm=rt_confirm,
    )
    return result


@app.get("/api/privacy")
async def get_privacy_shield(request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    return {
        "config": runtime.privacy_shield.get_config().model_dump(),
        "status": runtime.privacy_shield.status(),
    }


@app.post("/api/privacy")
async def update_privacy_shield(payload: PrivacyShieldConfig, request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    updated_cfg = runtime.privacy_shield.update_config(payload)
    runtime.memory.update_preferences(
        {
            "privacy_shield_enabled": updated_cfg.enabled,
            "privacy_mask_passwords": updated_cfg.mask_password_fields,
            "privacy_mask_incognito": updated_cfg.mask_incognito_windows,
            "privacy_redaction_mode": updated_cfg.redaction_mode,
            "privacy_blocked_processes": list(updated_cfg.blocked_processes),
            "privacy_blocked_title_keywords": list(updated_cfg.blocked_title_keywords),
            "privacy_blocked_domains": list(updated_cfg.blocked_domains),
        }
    )
    return {"config": updated_cfg.model_dump(), "status": runtime.privacy_shield.status()}


@app.get("/api/browser-ext/status")
async def browser_ext_status(request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    return runtime.browser_ext.status(include_token=True)


@app.post("/api/browser-ext/rotate-token")
async def browser_ext_rotate_token(request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    new_tok = runtime.browser_ext.rotate_token()
    return {**runtime.browser_ext.status(include_token=False), "pairing_token": new_tok}


@app.websocket("/ws/browser-ext")
async def ws_browser_ext(websocket: WebSocket) -> None:
    """Authenticated loopback WebSocket for the MV3 Browser Companion Extension."""
    if not runtime.authorizer.check_host(websocket.headers.get("host")):
        await websocket.close(code=4403)
        return
    await websocket.accept()
    authed = False
    try:
        raw_hello = await asyncio.wait_for(websocket.receive_json(), timeout=5.0)
        if not isinstance(raw_hello, dict) or raw_hello.get("type") != "hello":
            await websocket.send_json({"type": "hello_ack", "ok": False, "error": "Expected hello."})
            await websocket.close(code=4401)
            return
        if not runtime.browser_ext.verify_token(str(raw_hello.get("token") or "")):
            runtime.session_log.record(source="browser_ext", level="warn", event="ext_auth_rejected")
            await websocket.send_json({"type": "hello_ack", "ok": False, "error": "Invalid pairing token."})
            await websocket.close(code=4401)
            return
        authed = True
        ext_browser = str(raw_hello.get("browser") or "chromium")[:32]
        ext_tabs = max(0, int(raw_hello.get("tab_count") or 0))
        ext_version = str(raw_hello.get("ext_version") or "").strip()[:24]
        runtime.browser_ext.attach(
            websocket,
            asyncio.get_running_loop(),
            browser=ext_browser,
            tab_count=ext_tabs,
            ext_version=ext_version,
        )
        runtime.session_log.record(
            source="browser_ext",
            level="info",
            event="ext_connected",
            data={
                "browser": ext_browser,
                "tab_count": ext_tabs,
                "ext_version": ext_version or "unknown",
            },
        )
        # Replay bounded sanitized extension ring-buffer logs sent on connect so copied
        # session debug reports include offline retry/error history from Chrome.
        recent_logs = raw_hello.get("recent_logs")
        if isinstance(recent_logs, list):
            for entry in recent_logs[-20:]:
                if not isinstance(entry, dict):
                    continue
                lvl = str(entry.get("level") or "debug").lower()
                if lvl not in ("debug", "info", "warn", "error"):
                    lvl = "debug"
                ev_name = str(entry.get("event") or "log")[:40]
                ev_data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
                runtime.session_log.record(
                    source="browser_ext",
                    level=lvl,
                    event=f"ext_{ev_name}",
                    data=ev_data,
                )
        await websocket.send_json({"type": "hello_ack", "ok": True, "version": BRIDGE_VERSION})
        await runtime.broadcast({"v": 2, "type": "browser_ext_status", **runtime.browser_ext.status()})
        while True:
            msg = await websocket.receive_json()
            if not isinstance(msg, dict):
                continue
            mtype = msg.get("type")
            if mtype == "ping":
                await websocket.send_json({"type": "pong", "ts": msg.get("ts")})
            elif mtype == "rpc_result":
                runtime.browser_ext.resolve_rpc(msg)
            elif mtype == "ext_log":
                lvl = str(msg.get("level") or "debug").lower()
                if lvl not in ("debug", "info", "warn", "error"):
                    lvl = "debug"
                ev_name = str(msg.get("event") or "log")[:40]
                ev_data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
                runtime.session_log.record(
                    source="browser_ext",
                    level=lvl,
                    event=f"ext_{ev_name}",
                    data=ev_data,
                )
    except (WebSocketDisconnect, asyncio.TimeoutError, Exception):
        pass
    finally:
        if authed:
            runtime.browser_ext.detach(websocket)
            runtime.session_log.record(source="browser_ext", level="info", event="ext_disconnected")
            await runtime.broadcast({"v": 2, "type": "browser_ext_status", **runtime.browser_ext.status()})


@app.get("/api/app-cards")
async def list_app_cards(request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    cards = runtime.memory.list_items(category="app_card", limit=50)
    return {"app_cards": [c.model_dump() for c in cards], "count": len(cards)}


@app.post("/api/app-cards/inspect")
async def inspect_app_card_route(payload: InspectAppCapabilitiesArgs, request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    report = await asyncio.to_thread(
        runtime.app_inspector.inspect_app,
        title_or_process=payload.title_or_process,
        deep=payload.deep,
        save_to_memory=payload.save_to_memory,
    )
    return {"report": report.model_dump(), "stats": runtime.memory.stats()}


@app.get("/api/diagnostics/rea")
async def rea_diagnostics(request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    with runtime._err_lock:
        recent = list(runtime._recent_errors)
    return {
        "tools": probe_re_tools().model_dump(),
        "default_browser": runtime.controller.detect_default_browser(),
        "input_arbiter": {
            "hooks_installed": runtime.arbiter.get_state().hooks_installed,
            "preempted": runtime.arbiter.is_preempted,
        },
        "overlay_capture_excluded": runtime.overlay.capture_exclusion_status(),
        "memory_stats": runtime.memory.stats(),
        "recent_errors": recent,
    }


@app.get("/api/workflows")
async def list_workflows(request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    return {"workflows": [w.model_dump() for w in runtime.workflows.list_all()]}


@app.post("/api/workflows")
async def create_workflow(payload: CreateWorkflowRequest, request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    try:
        created = runtime.workflows.create(payload)
        return {"workflow": created.model_dump()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/workflows/{workflow_id}")
async def delete_workflow(workflow_id: str, request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    try:
        deleted = runtime.workflows.delete(workflow_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Workflow not found.")
        return {"deleted": True, "id": workflow_id}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/credentials")
async def store_credential(payload: StoreCredentialRequest, request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    try:
        return await asyncio.to_thread(runtime.vault.store, payload.api_key, remember=payload.remember)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=scrub_sensitive_text(str(exc), max_len=200)) from exc


@app.get("/api/credentials/status")
async def credential_status(request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    return runtime.vault.status()


@app.delete("/api/credentials")
async def forget_credential(request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    return await asyncio.to_thread(runtime.vault.forget)


@app.post("/api/emergency-stop")
async def http_emergency_stop(request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    runtime.cancel_direct_requests()
    fence = runtime.run_manager.emergency_stop_global()
    status = await asyncio.to_thread(runtime.controller.emergency_stop)
    await runtime.broadcast({"v": 2, "type": "hotkey", "action": "emergency_stop"})
    return {**status, "fence": fence}


@app.post("/api/emergency-stop/rearm")
async def http_rearm_emergency_stop(request: Request) -> dict[str, Any]:
    _require_http_auth(request)
    runtime.controller.clear_emergency_stop()
    return runtime.run_manager.rearm_emergency_stop()


@app.post("/api/auth/ephemeral-token", response_model=EphemeralTokenResponse)
async def create_ephemeral_token(
    payload: EphemeralTokenRequest,
    request: Request,
    x_gemini_api_key: str | None = Header(default=None, alias="X-Gemini-Api-Key"),
    x_credential_id: str | None = Header(default=None, alias="X-Credential-Id"),
) -> EphemeralTokenResponse:
    _require_http_auth(request)
    resolved_key = runtime.vault.resolve(x_credential_id) or x_gemini_api_key
    if not resolved_key or len(resolved_key.strip()) < 8:
        raise HTTPException(status_code=400, detail="Valid API key or credential handle is required.")
    try:
        return await asyncio.to_thread(
            mint_ephemeral_token,
            resolved_key,
            payload.model,
            payload.expire_minutes,
            payload.new_session_expire_seconds,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=scrub_sensitive_text(str(exc))) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=scrub_sensitive_text(str(exc))) from exc


@app.post("/api/voices", response_model=VoicesResponse)
async def list_voices(
    request: Request,
    x_gemini_api_key: str | None = Header(default=None, alias="X-Gemini-Api-Key"),
    x_credential_id: str | None = Header(default=None, alias="X-Credential-Id"),
) -> VoicesResponse:
    _require_http_auth(request)
    resolved_key = runtime.vault.resolve(x_credential_id) or x_gemini_api_key
    if not resolved_key or len(resolved_key.strip()) < 8:
        raise HTTPException(status_code=400, detail="Valid API key or credential handle is required.")
    return await asyncio.to_thread(validate_key_and_list_voices, resolved_key)


@app.websocket("/ws/control")
async def control_websocket(websocket: WebSocket) -> None:
    ok_auth, auth_reason = runtime.authorizer.authorize_ws(
        host=websocket.headers.get("host"),
        origin=websocket.headers.get("origin"),
        capability=websocket.headers.get("x-pill-capability"),
        query_params=dict(websocket.query_params),
    )
    if not ok_auth:
        await websocket.close(code=1008, reason=auth_reason)
        return

    await websocket.accept()
    owner_id = f"ws_{uuid.uuid4().hex[:12]}"
    runtime.clients.add(websocket)
    runtime._ws_owners[websocket] = owner_id
    runtime.session_log.record(source="ws", level="info", event="ws_connected", data={"owner_id": owner_id, "clients": len(runtime.clients)})
    stream_task: asyncio.Task[None] | None = None
    tool_tasks: set[asyncio.Task[None]] = set()
    # Serialize mutating direct tools per WS owner so multi-tool Gemini turns execute cleanly
    # in arrival order without colliding on RunManager's single desktop lease, while keeping
    # cancel_computer_use, resume_preempt, emergency_stop, and read-only tools 100% non-blocking!
    direct_mut_lock = asyncio.Lock()

    async def _stop_stream() -> None:
        nonlocal stream_task
        if stream_task and not stream_task.done():
            stream_task.cancel()
            try:
                await stream_task
            except asyncio.CancelledError:
                pass
        stream_task = None

    async def _stream_frames(cfg: ScreenStreamConfig) -> None:
        interval = 1.0 / cfg.fps
        first_frame = True
        while True:
            started = time.perf_counter()
            try:
                frame = await asyncio.to_thread(
                    runtime.screen.capture_jpeg,
                    cfg.monitor_index,
                    cfg.max_width,
                    cfg.jpeg_quality,
                    False,
                    False if first_frame else cfg.skip_if_unchanged,
                )
                first_frame = False
                if not frame.unchanged:
                    sent = await runtime.send_ws_json(
                        websocket,
                        {
                            "v": 2,
                            "type": "screen_frame",
                            "data": frame.base64_jpeg,
                            "width": frame.width,
                            "height": frame.height,
                            "monitor_index": frame.monitor_index,
                            "capture_ms": frame.capture_ms,
                        },
                    )
                    if not sent:
                        return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await runtime.send_ws_json(websocket, {"v": 2, "type": "error", "message": f"Screen capture error: {scrub_sensitive_text(str(exc))}"})
                return
            elapsed = time.perf_counter() - started
            if cfg.adaptive_fps and frame.unchanged:
                await asyncio.sleep(max(interval, 1.0))
            else:
                await asyncio.sleep(max(0.05, interval - elapsed))

    async def _run_tool_task(req: ToolExecutionRequest) -> None:
        try:
            if req.tool_name == "computer_use":
                result = await asyncio.to_thread(
                    runtime.execute_computer_use_sync, req, owner_id=owner_id, websocket=websocket
                )
            elif req.tool_name in MUTATING_TOOLS:
                async with direct_mut_lock:
                    result = await asyncio.to_thread(
                        runtime.execute_tool_sync, req, owner_id=owner_id, websocket=websocket
                    )
            else:
                result = await asyncio.to_thread(
                    runtime.execute_tool_sync, req, owner_id=owner_id, websocket=websocket
                )
            payload = result.model_dump()
            payload["v"] = 2
            payload["type"] = "tool_result"
            payload["destructive"] = is_destructive_tool(req.tool_name, req.args)
            await runtime.send_ws_json(websocket, payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            safe_err = scrub_sensitive_text(str(exc), max_len=240)
            runtime.record_tool_error(req.tool_name, f"ws_dispatch: {safe_err}")
            await runtime.send_ws_json(
                websocket,
                {
                    "v": 2,
                    "type": "tool_result",
                    "request_id": req.request_id,
                    "tool_name": req.tool_name,
                    "ok": False,
                    "execution_ms": 0.0,
                    "data": {"state": "failed", "ok": False, "completed": False},
                    "error": safe_err or "Tool execution failed.",
                },
            )

    try:
        monitors = await asyncio.to_thread(runtime.screen.list_monitors)
        vol, muted = await asyncio.to_thread(runtime.controller._get_audio_state)
        await websocket.send_json(
            {
                "v": 2,
                "type": "bridge_ready",
                "version": BRIDGE_VERSION,
                "protocol_version": 2,
                "owner_id": owner_id,
                "monitors": [m.model_dump() for m in monitors],
                "volume_percent": vol,
                "is_muted": muted,
                "hotkeys": runtime.hotkeys.registered_hotkeys,
                "computer_use_models": list(COMPUTER_USE_MODEL_CASCADE),
                "default_computer_use_model": DEFAULT_COMPUTER_USE_MODEL,
                "agent_browser_available": probe_playwright_available()[0],
                "emergency_stopped": runtime.run_manager.input_guard.is_emergency_stopped,
                "credential": runtime.vault.status(),
                "preferences": runtime.memory.get_preferences().model_dump(),
                "memory_stats": runtime.memory.stats(),
                "input_arbiter": {
                    "hooks_installed": runtime.arbiter.get_state().hooks_installed,
                    "preempted": runtime.arbiter.is_preempted,
                },
                "overlay_capture_excluded": runtime.overlay.capture_exclusion_status(),
                "rea_tools": probe_re_tools().model_dump(),
                "session_debug": runtime.session_log.status(),
            }
        )

        while True:
            message = await websocket.receive_json()
            msg_type = message.get("type")

            if msg_type == "execute_tool":
                try:
                    req = ToolExecutionRequest.model_validate(
                        {
                            "request_id": message.get("request_id", ""),
                            "tool_name": message.get("tool_name", ""),
                            "args": message.get("args", {}),
                            "live_call_id": message.get("live_call_id"),
                            "credential_id": message.get("credential_id"),
                            "api_key": message.get("api_key"),
                            "safety_mode": message.get("safety_mode", "auto"),
                        }
                    )
                except ValidationError as exc:
                    first = exc.errors()[0] if exc.errors() else {}
                    await websocket.send_json(
                        {
                            "v": 2,
                            "type": "tool_result",
                            "request_id": str(message.get("request_id", "")),
                            "tool_name": str(message.get("tool_name", "")),
                            "ok": False,
                            "execution_ms": 0.0,
                            "data": {"state": "failed", "ok": False, "completed": False, "stopped_reason": "malformed_request"},
                            "error": f"Malformed tool request: {first.get('msg', 'invalid payload')}",
                        }
                    )
                    continue

                # v1.0.0 Non-blocking WS dispatch: spawn ALL tool calls as background tasks so
                # cancel_computer_use, resume_preempt, and emergency_stop are NEVER starved!
                task = asyncio.create_task(_run_tool_task(req))
                tool_tasks.add(task)
                task.add_done_callback(tool_tasks.discard)

            elif msg_type == "resume_preempt":
                resumed = runtime.arbiter.resume(reason="user_clicked_resume")
                await websocket.send_json({"v": 2, "type": "resume_preempt_ack", "resumed": resumed})

            elif msg_type == "set_pill_text_focused":
                runtime.arbiter.set_pill_text_focused(bool(message.get("focused", False)))

            elif msg_type == "pause_run":
                res_p = await asyncio.to_thread(runtime.browser_agent.pause)
                await websocket.send_json({"v": 2, "type": "surface_control_ack", "action": "pause", **res_p})

            elif msg_type == "resume_run":
                res_r = await asyncio.to_thread(runtime.browser_agent.resume)
                await websocket.send_json({"v": 2, "type": "surface_control_ack", "action": "resume", **res_r})

            elif msg_type == "take_over":
                res_t = await asyncio.to_thread(runtime.browser_agent.take_over)
                await websocket.send_json({"v": 2, "type": "surface_control_ack", "action": "take_over", **res_t})

            elif msg_type == "return_control":
                res_rc = await asyncio.to_thread(runtime.browser_agent.return_control)
                await websocket.send_json({"v": 2, "type": "surface_control_ack", "action": "return_control", **res_rc})

            elif msg_type == "cancel_computer_use":
                runtime.cancel_direct_requests(owner_id=owner_id, request_id=message.get("request_id"))
                ok_c, reason_c = runtime.run_manager.cancel_run(
                    owner_id,
                    run_id=message.get("run_id"),
                    request_id=message.get("request_id"),
                    revision=message.get("revision"),
                )
                await websocket.send_json(
                    {
                        "v": 2,
                        "type": "computer_use_cancel_ack",
                        "run_id": message.get("run_id"),
                        "accepted": ok_c,
                        "reason": reason_c,
                    }
                )

            elif msg_type == "computer_use_confirm_reply":
                ok_r, reason_r = runtime.run_manager.resolve_confirmation(
                    owner_id=owner_id,
                    confirm_id=str(message.get("confirm_id", "")),
                    approved=message.get("approved"),  # Strict boolean check enforced inside RunManager!
                    run_id=message.get("run_id"),
                    revision=message.get("revision"),
                )
                await websocket.send_json(
                    {
                        "v": 2,
                        "type": "computer_use_confirm_ack",
                        "confirm_id": str(message.get("confirm_id", "")),
                        "resolved": ok_r,
                        "reason": reason_r,
                    }
                )

            elif msg_type == "steer_computer_use":
                run_id_st = str(message.get("run_id", ""))
                inst = str(message.get("instruction", "")).strip()
                if not run_id_st or not inst or len(inst) > 1200:
                    await websocket.send_json({"v": 2, "type": "error", "message": "Invalid steer_computer_use payload."})
                    continue
                new_rev, err_st = runtime.run_manager.bump_revision(
                    owner_id, run_id_st, expected_revision=message.get("revision")
                )
                if new_rev is None:
                    await websocket.send_json({"v": 2, "type": "error", "message": f"Steer rejected: {err_st}"})
                    continue
                runtime.push_steer(run_id_st, inst)
                ev_st = runtime.events.append(
                    run_id_st, {"type": "computer_use_steered", "state": "observing"}, revision=new_rev, clear_approval=True
                )
                await websocket.send_json(ev_st)

            elif msg_type == "get_run":
                rep = runtime.events.replay_or_snapshot(
                    owner_id=owner_id,
                    run_id=message.get("run_id"),
                    request_id=message.get("request_id"),
                    after_seq=int(message.get("after_seq", 0) or 0),
                )
                await websocket.send_json(rep)

            elif msg_type == "start_screen_stream":
                await _stop_stream()
                try:
                    cfg = ScreenStreamConfig.model_validate(message.get("config", {}))
                except ValidationError as exc:
                    await websocket.send_json({"v": 2, "type": "error", "message": f"Invalid stream config: {exc.errors()[0].get('msg', '')}"})
                    continue
                stream_task = asyncio.create_task(_stream_frames(cfg))
                await websocket.send_json({"v": 2, "type": "screen_stream_status", "active": True, "config": cfg.model_dump()})

            elif msg_type == "stop_screen_stream":
                await _stop_stream()
                await websocket.send_json({"v": 2, "type": "screen_stream_status", "active": False})

            elif msg_type == "capture_screen":
                try:
                    cap_args = CaptureScreenArgs.model_validate(message.get("config", {}))
                    frame = await asyncio.to_thread(
                        runtime.screen.capture_jpeg, cap_args.monitor_index, cap_args.max_width, 68, True, False
                    )
                    await websocket.send_json(
                        {
                            "v": 2,
                            "type": "screen_frame",
                            "hd": True,
                            "data": frame.base64_jpeg,
                            "width": frame.width,
                            "height": frame.height,
                            "monitor_index": frame.monitor_index,
                            "capture_ms": frame.capture_ms,
                        }
                    )
                except Exception as exc:
                    await websocket.send_json({"v": 2, "type": "error", "message": f"Capture error: {scrub_sensitive_text(str(exc))}"})

            elif msg_type == "clear_overlay":
                removed = runtime.overlay.clear()
                await websocket.send_json({"v": 2, "type": "overlay_cleared", "removed": removed})

            elif msg_type == "list_windows":
                windows = await asyncio.to_thread(runtime.controller.list_windows, ListWindowsArgs(max_results=40))
                vol, muted = await asyncio.to_thread(runtime.controller._get_audio_state)
                await websocket.send_json(
                    {
                        "v": 2,
                        "type": "windows_snapshot",
                        "windows": [w.model_dump() for w in windows],
                        "volume_percent": vol,
                        "is_muted": muted,
                    }
                )

            elif msg_type == "set_volume":
                try:
                    pct = max(0, min(100, int(message.get("volume_percent", 50))))
                    new_vol, muted = await asyncio.to_thread(runtime.controller._set_audio_volume, pct)
                    await websocket.send_json({"v": 2, "type": "volume_state", "volume_percent": new_vol, "is_muted": muted})
                except Exception as exc:
                    await websocket.send_json({"v": 2, "type": "error", "message": f"Volume error: {scrub_sensitive_text(str(exc))}"})

            elif msg_type == "emergency_stop":
                runtime.session_log.record(source="ws", level="warn", event="emergency_stop", data={"owner_id": owner_id})
                await _stop_stream()
                runtime.cancel_direct_requests()
                fence = runtime.run_manager.emergency_stop_global()
                status = await asyncio.to_thread(runtime.controller.emergency_stop)
                await websocket.send_json({"v": 2, "type": "emergency_stop_ack", **status, "fence": fence})

            elif msg_type == "rearm_emergency_stop" or msg_type == "clear_emergency_stop":
                runtime.session_log.record(source="ws", level="info", event="rearm_emergency_stop", data={"owner_id": owner_id})
                runtime.controller.clear_emergency_stop()
                rearm = runtime.run_manager.rearm_emergency_stop()
                await websocket.send_json({"v": 2, "type": "emergency_stop_cleared", **rearm})

            elif msg_type == "ping":
                await websocket.send_json({"v": 2, "type": "pong", "ts": message.get("ts")})

    except WebSocketDisconnect:
        pass
    finally:
        await _stop_stream()
        # Phase 1: Disconnect cancels ONLY THIS owner's work — never touches another client's run!
        runtime.cancel_direct_requests(owner_id=owner_id)
        runtime.run_manager.cancel_owner_disconnect(owner_id)
        for task in list(tool_tasks):
            task.cancel()
        runtime.clients.discard(websocket)
        runtime._ws_owners.pop(websocket, None)
        runtime._ws_send_locks.pop(websocket, None)
        runtime.session_log.record(source="ws", level="info", event="ws_disconnected", data={"owner_id": owner_id, "clients": len(runtime.clients)})
        if not runtime.clients:
            runtime.arbiter.release_ptt_if_held()
            runtime.run_manager.input_guard.release_all_owned()
            runtime.overlay.clear()


if (FRONTEND_DIST_DIR / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIST_DIR / "assets")), name="assets")
if (FRONTEND_DIST_DIR / "worklets").is_dir():
    app.mount("/worklets", StaticFiles(directory=str(FRONTEND_DIST_DIR / "worklets")), name="worklets")


@app.get("/", include_in_schema=False)
async def serve_spa_root():
    index_path = FRONTEND_DIST_DIR / "index.html"
    if index_path.is_file():
        return FileResponse(
            str(index_path),
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )
    return {"status": "ok", "version": BRIDGE_VERSION}


def run_server() -> None:
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="warning")


if __name__ == "__main__":
    run_server()
