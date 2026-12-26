"""Unit tests for hardened memory_store.py concurrency, caching, LIKE escaping, and secret gate (v1.17.26)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading

import pytest

from app.memory_store import (
    AppBindingUpsertRequest,
    MemoryStore,
    MemoryUpsertRequest,
    _escape_sql_like,
    detect_secret_reason,
)


def test_detect_secret_reason_catches_extended_tokens_and_escapes_like_wildcards() -> None:
    assert detect_secret_reason("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9_abcdef123456") is not None
    assert detect_secret_reason("token=auth_tokens/live_ephemeral_12345") == "gemini_ephemeral_token"
    assert detect_secret_reason("AKIAIOSFODNN7EXAMPLE") == "aws_access_key"
    assert detect_secret_reason("sk_live_abcdefghijklmnop123456") == "stripe_key"
    assert detect_secret_reason("Regular user preference: use dark mode") is None

    assert _escape_sql_like(r"100%_test\app") == r"100\%\_test\\app"


def test_memory_store_atomic_preferences_caching_and_bulk_touch_hits() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = MemoryStore(db_path=Path(td) / "memory.sqlite3")

        # Concurrent disjoint preference patches must NOT overwrite each other (no TOCTOU lost update)
        errors: list[Exception] = []

        def _patch(payload: dict) -> None:
            try:
                store.update_preferences(payload)
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_patch, args=({"action_speed": "fast"},))
        t2 = threading.Thread(target=_patch, args=({"preferred_browser": "edge"},))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert not errors

        prefs = store.get_preferences()
        assert prefs.action_speed == "fast"
        assert prefs.preferred_browser == "edge"
        # Mutating returned prefs must NOT corrupt cache
        prefs.preferred_browser = "chrome"
        assert store.get_preferences().preferred_browser == "edge"
        assert store.debug_snapshot()["counters"]["prefs_cache_hits"] >= 1

        # Bulk touch_hits increments hit_count atomically across search results
        item1, err1 = store.upsert(
            MemoryUpsertRequest(category="workspace_fact", title="Build Tool", content="Use uv pytest for tests")
        )
        item2, err2 = store.upsert(
            MemoryUpsertRequest(category="workspace_fact", title="Test Command", content="Run pytest fast suite")
        )
        assert item1 is not None and err1 is None and item2 is not None and err2 is None
        found = store.search("pytest", touch_hits=True, limit=5)
        assert len(found) == 2
        reloaded = {i.id: i.hit_count for i in store.list_items(category="workspace_fact")}
        assert reloaded[item1.id] == 1 and reloaded[item2.id] == 1

        # App bindings cache hits & invalidates on delete/reset
        binding, berr = store.upsert_app_binding(
            AppBindingUpsertRequest(
                canonical_name="Code Editor",
                aliases=["editor"],
                launch_kind="executable",
                launch_target=r"C:\Apps\Code.exe",
            )
        )
        assert binding is not None and berr is None
        assert store.resolve_app_binding("editor") is not None
        assert store.resolve_app_binding("editor") is not None
        assert store.debug_snapshot()["counters"]["bindings_cache_hits"] >= 1
        assert store.delete_app_binding(binding.id) is True
        assert store.resolve_app_binding("editor") is None

        # LIKE wildcards in installed_apps query must match literally, not match everything
        store.sync_installed_apps(
            [
                {"display_name": "Alpha App", "launch_kind": "executable", "launch_target": r"C:\Apps\alpha.exe"},
                {"display_name": "100% Real", "launch_kind": "executable", "launch_target": r"C:\Apps\real.exe"},
            ]
        )
        pct_hits = store.list_installed_apps(query="100%")
        assert [e.display_name for e in pct_hits] == ["100% Real"]
        assert "MemoryStore" in store.format_debug_report()
