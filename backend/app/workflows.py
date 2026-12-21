"""Persistent Quick-Action Chips & Custom Voice Workflow Macros (v0.7.0).

Stores curated built-in workflows plus user-created custom macros in
`default_appdata_dir() / "workflows.json"` with strict Pydantic v2 validation.
"""

from __future__ import annotations

import json
from pathlib import Path
import threading
from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field

from .bridge_auth import default_appdata_dir

WorkflowIcon = Literal["paint", "browser", "scan", "layout", "settings", "zap"]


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
    """Thread-safe JSON-backed store for built-in + custom Pill workflows."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or (default_appdata_dir() / "workflows.json")
        self._lock = threading.Lock()

    def _load_custom(self) -> list[WorkflowMacro]:
        if not self._path.is_file():
            return []
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return []
            out: list[WorkflowMacro] = []
            for item in raw[:30]:
                try:
                    w = WorkflowMacro.model_validate({**item, "builtin": False})
                    out.append(w)
                except Exception:
                    continue
            return out
        except Exception:
            return []

    def _save_custom(self, items: list[WorkflowMacro]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = [w.model_dump() for w in items[:30]]
        self._path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def list_all(self) -> list[WorkflowMacro]:
        with self._lock:
            return [*BUILTIN_WORKFLOWS, *self._load_custom()]

    def create(self, req: CreateWorkflowRequest) -> WorkflowMacro:
        with self._lock:
            custom = self._load_custom()
            if len(custom) >= 20:
                raise ValueError("Maximum of 20 custom workflows reached.")
            macro = WorkflowMacro(
                id=f"wf_{uuid.uuid4().hex[:8]}",
                label=req.label.strip(),
                icon=req.icon,
                prompt=req.prompt.strip(),
                tool_shortcut=req.tool_shortcut.strip() if req.tool_shortcut else None,
                builtin=False,
            )
            custom.append(macro)
            self._save_custom(custom)
            return macro

    def delete(self, workflow_id: str) -> bool:
        if workflow_id.startswith("builtin_"):
            raise ValueError("Built-in workflows cannot be deleted.")
        with self._lock:
            custom = self._load_custom()
            remaining = [w for w in custom if w.id != workflow_id]
            if len(remaining) == len(custom):
                return False
            self._save_custom(remaining)
            return True
