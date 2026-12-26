"""Persistent Quick-Action Chips & Custom Voice Workflow Macros (v0.7.0).

Stores curated built-in workflows plus user-created custom macros in
`default_appdata_dir() / "workflows.json"` with strict Pydantic v2 validation,
atomic writes, and mtime-validated in-memory caching.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import secrets
import threading
from typing import Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field

from .bridge_auth import default_appdata_dir

logger = logging.getLogger(__name__)

WorkflowIcon = Literal["paint", "browser", "scan", "layout", "settings", "zap"]
MAX_CUSTOM_WORKFLOWS = 20


class WorkflowMacro(BaseModel):
    """Single 1-click quick action / voice workflow chip."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=32)
    icon: WorkflowIcon = "zap"
    prompt: str = Field(min_length=1, max_length=500)
    tool_shortcut: str | None = Field(default=None, max_length=64)
    builtin: bool = False


class CreateWorkflowRequest(BaseModel):
    """Validated creation payload for a user-defined workflow chip."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=32)
    icon: WorkflowIcon = "zap"
    prompt: str = Field(min_length=1, max_length=500)
    tool_shortcut: str | None = Field(default=None, max_length=64)


BUILTIN_WORKFLOWS: tuple[WorkflowMacro, ...] = (
    WorkflowMacro(
        id="builtin_summarize_screen",
        label="Summarize Screen",
        icon="scan",
        prompt="Summarize what is currently on my screen using quick_read_screen.",
        tool_shortcut="quick_read_screen",
        builtin=True,
    ),
    WorkflowMacro(
        id="builtin_inspect_app",
        label="Inspect App UI",
        icon="zap",
        prompt="Inspect the active application's controls and keyboard shortcuts using inspect_app_capabilities.",
        tool_shortcut="inspect_app_capabilities",
        builtin=True,
    ),
    WorkflowMacro(
        id="builtin_organize_windows",
        label="Organize Windows",
        icon="layout",
        prompt="Organize my open windows side by side.",
        tool_shortcut="organize_windows",
        builtin=True,
    ),
    WorkflowMacro(
        id="builtin_agent_browser",
        label="Agent Browser",
        icon="browser",
        prompt="Open Agent Browser view.",
        tool_shortcut="open_agent_tab",
        builtin=True,
    ),
    WorkflowMacro(
        id="builtin_settings",
        label="Settings",
        icon="settings",
        prompt="Open Windows Settings using open_windows_setting.",
        tool_shortcut="open_windows_setting",
        builtin=True,
    ),
)


class WorkflowStore:
    """Thread-safe JSON-backed store for built-in + custom Pill workflows with atomic writes and mtime cache."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or (default_appdata_dir() / "workflows.json")
        self._lock = threading.Lock()
        self._cached_sig: tuple[int, int] | None = None  # (mtime_ns, size)
        self._cached_custom: list[WorkflowMacro] = []
        self._stats: dict[str, int] = {
            "cache_hits": 0,
            "disk_loads": 0,
            "saves": 0,
            "created": 0,
            "deleted": 0,
            "load_errors": 0,
        }

    def _file_sig(self) -> tuple[int, int] | None:
        try:
            st = self._path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _load_custom_locked(self) -> list[WorkflowMacro]:
        sig = self._file_sig()
        if sig is None:
            self._cached_sig = None
            self._cached_custom = []
            return []
        if sig == self._cached_sig:
            self._stats["cache_hits"] += 1
            return list(self._cached_custom)

        self._stats["disk_loads"] += 1
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                self._cached_sig = sig
                self._cached_custom = []
                return []
            out: list[WorkflowMacro] = []
            for item in raw[:30]:
                if not isinstance(item, dict):
                    continue
                try:
                    w = WorkflowMacro.model_validate({**item, "builtin": False})
                    out.append(w)
                except Exception:
                    continue
            self._cached_sig = sig
            self._cached_custom = out
            return list(out)
        except Exception as exc:
            self._stats["load_errors"] += 1
            logger.warning("workflows.load_failed path=%s error=%s", self._path.name, exc)
            return []

    def _save_custom_locked(self, items: list[WorkflowMacro]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = [w.model_dump() for w in items[:30]]
        serialized = json.dumps(payload, indent=2, ensure_ascii=True)
        tmp_path = self._path.with_name(f"{self._path.name}.{secrets.token_hex(6)}.tmp")
        try:
            tmp_path.write_text(serialized, encoding="utf-8")
            os.replace(tmp_path, self._path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        self._cached_custom = list(items[:30])
        self._cached_sig = self._file_sig()
        self._stats["saves"] += 1

    def list_all(self) -> list[WorkflowMacro]:
        with self._lock:
            return [*BUILTIN_WORKFLOWS, *self._load_custom_locked()]

    def create(self, req: CreateWorkflowRequest) -> WorkflowMacro:
        label = req.label.strip()
        prompt = req.prompt.strip()
        if not label:
            raise ValueError("Workflow label must not be blank.")
        if not prompt:
            raise ValueError("Workflow prompt must not be blank.")
        shortcut = req.tool_shortcut.strip() if isinstance(req.tool_shortcut, str) and req.tool_shortcut.strip() else None

        with self._lock:
            custom = self._load_custom_locked()
            if len(custom) >= MAX_CUSTOM_WORKFLOWS:
                raise ValueError(f"Maximum of {MAX_CUSTOM_WORKFLOWS} custom workflows reached.")
            macro = WorkflowMacro(
                id=f"wf_{uuid.uuid4().hex[:8]}",
                label=label,
                icon=req.icon,
                prompt=prompt,
                tool_shortcut=shortcut,
                builtin=False,
            )
            custom.append(macro)
            self._save_custom_locked(custom)
            self._stats["created"] += 1
            return macro

    def delete(self, workflow_id: str) -> bool:
        if not isinstance(workflow_id, str) or not workflow_id.strip():
            return False
        if workflow_id.startswith("builtin_"):
            raise ValueError("Built-in workflows cannot be deleted.")
        with self._lock:
            custom = self._load_custom_locked()
            remaining = [w for w in custom if w.id != workflow_id]
            if len(remaining) == len(custom):
                return False
            self._save_custom_locked(remaining)
            self._stats["deleted"] += 1
            return True

    def debug_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "path": str(self._path),
                "builtin_count": len(BUILTIN_WORKFLOWS),
                "cached_custom_count": len(self._cached_custom),
                "stats": dict(self._stats),
            }

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"[WorkflowStore] builtin={snap['builtin_count']} custom={snap['cached_custom_count']} "
            f"hits={s['cache_hits']} loads={s['disk_loads']} saves={s['saves']} "
            f"created={s['created']} deleted={s['deleted']} load_err={s['load_errors']}"
        )
