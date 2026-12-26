"""Unit tests for GlobalHotkeyManager callback isolation and WorkflowStore atomic persistence/caching."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.hotkeys import HOTKEY_EMERGENCY_STOP, HOTKEY_TOGGLE_MIC, GlobalHotkeyManager


def test_global_hotkey_manager_isolates_callback_errors_and_preserves_estop() -> None:
    fired: list[str] = []

    def _flaky(name: str) -> None:
        fired.append(name)
        if name == "toggle_mic":
            raise RuntimeError("audio engine error")

    mgr = GlobalHotkeyManager(on_hotkey=_flaky)
    # Callback failure in toggle_mic MUST NOT abort future emergency_stop dispatches!
    assert mgr._dispatch_hotkey_id(HOTKEY_TOGGLE_MIC) == "toggle_mic"
    assert mgr._dispatch_hotkey_id(HOTKEY_EMERGENCY_STOP) == "emergency_stop"
    assert mgr._dispatch_hotkey_id(999) is None
    assert fired == ["toggle_mic", "emergency_stop"]

    snap = mgr.debug_snapshot()
    assert snap["stats"]["toggle_mic_fired"] == 1
    assert snap["stats"]["emergency_stop_fired"] == 1
    assert snap["stats"]["unknown_id"] == 1
    assert snap["stats"]["callback_errors"] == 1
    assert "[GlobalHotkeys]" in mgr.format_debug_report()


def test_workflow_store_atomic_cache_blank_validation_and_corrupt_recovery(tmp_path: Path) -> None:
    from app.workflows import CreateWorkflowRequest, WorkflowStore

    wf_path = tmp_path / "workflows.json"
    store = WorkflowStore(path=wf_path)

    # Blank label / prompt rejected cleanly
    with pytest.raises(ValueError, match="label"):
        store.create(CreateWorkflowRequest(label="   ", prompt="Do thing"))
    with pytest.raises(ValueError, match="prompt"):
        store.create(CreateWorkflowRequest(label="Valid", prompt="   "))

    created = store.create(CreateWorkflowRequest(label="  Quick Note  ", prompt="  Open Notepad  "))
    assert created.label == "Quick Note" and created.prompt == "Open Notepad"

    # Repeated list_all hits mtime cache instead of reparsing disk
    first = store.list_all()
    second = store.list_all()
    assert len(first) == len(second) and any(w.id == created.id for w in second)
    assert store.debug_snapshot()["stats"]["cache_hits"] >= 2

    # Built-in workflows cannot be deleted
    with pytest.raises(ValueError, match="Built-in"):
        store.delete("builtin_settings")

    assert store.delete(created.id) is True
    assert store.delete(created.id) is False

    # Corrupt / non-dict entries on disk recover gracefully
    wf_path.write_text('["not-a-dict", {"id":"bad"}]', encoding="utf-8")
    all_after = store.list_all()
    assert all(w.builtin for w in all_after)
    assert "[WorkflowStore]" in store.format_debug_report()
