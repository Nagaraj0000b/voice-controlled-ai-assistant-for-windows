"""Tests for v0.7.0 fast macros, ms-settings allowlist, quick_read, and Workflows store."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.quick_reader import quick_read
from app.schemas import OpenWindowsSettingArgs
from app.workflows import CreateWorkflowRequest, WorkflowStore


def test_open_windows_setting_rejects_arbitrary_uri() -> None:
    valid = OpenWindowsSettingArgs(page="wifi")
    assert valid.page == "wifi"
    with pytest.raises(ValidationError):
        OpenWindowsSettingArgs(page="powershell:evil")  # type: ignore[arg-type]


def test_quick_read_blocks_sensitive_files(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("API_KEY=secret123", encoding="utf-8")
    with pytest.raises(ValueError, match="Blocked sensitive file"):
        quick_read(source="file", path=str(env_file))


def test_quick_read_file_reads_and_summarizes(tmp_path: Path) -> None:
    doc = tmp_path / "notes.txt"
    doc.write_text("Hello world\nTask: build fast Pill v0.7", encoding="utf-8")

    class _FakeModels:
        def generate_content(self, **_kwargs):
            return SimpleNamespace(
                text="Build fast Pill v0.7.",
                usage_metadata=SimpleNamespace(prompt_token_count=40, cached_content_token_count=0, candidates_token_count=8, thoughts_token_count=0),
            )

    fake_client = SimpleNamespace(models=_FakeModels(), close=lambda: None)
    res = quick_read(source="file", path=str(doc), question="What is the task?", client=fake_client)  # type: ignore[arg-type]
    assert res["source"] == "file"
    assert "v0.7" in res["summary"]
    assert res["telemetry"]["input_tokens"] == 40


def test_workflow_store_crud_and_protects_builtins(tmp_path: Path) -> None:
    store = WorkflowStore(path=tmp_path / "workflows.json")
    initial = store.list_all()
    assert len(initial) >= 5
    assert all(w.builtin for w in initial)

    created = store.create(
        CreateWorkflowRequest(label="Clean Desk", icon="zap", prompt="Minimize other windows and tidy up.")
    )
    assert created.id.startswith("wf_")
    assert not created.builtin
    assert any(w.id == created.id for w in store.list_all())

    with pytest.raises(ValueError, match="Built-in workflows cannot be deleted"):
        store.delete("builtin_draw_paint")

    assert store.delete(created.id) is True
    assert store.delete(created.id) is False
