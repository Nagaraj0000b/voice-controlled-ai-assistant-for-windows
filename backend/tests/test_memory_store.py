"""Tests for v1.0.0 persistent SQLite WAL + FTS5 MemoryStore & Zero-Secret Gate."""

from __future__ import annotations

from pathlib import Path

from app.memory_store import MemoryStore, MemoryUpsertRequest, detect_secret_reason


def test_preferences_persist_and_reload(tmp_path: Path) -> None:
    db = tmp_path / "memory.sqlite3"
    store = MemoryStore(db_path=db)

    defaults = store.get_preferences()
    assert defaults.language_mode == "auto"
    assert defaults.preferred_language_code == "en-US"
    assert defaults.action_speed == "balanced"
    assert defaults.preferred_browser == "default"

    updated = store.update_preferences(
        {
            "language_mode": "locked",
            "preferred_language_code": "en-IN",
            "preferred_language_label": "English (India)",
            "custom_instructions": "Prefer VS Code shortcuts and concise replies.",
            "action_speed": "fast",
            "preferred_browser": "chrome",
            "show_ghost_cursor": False,
            "session_budget_usd": 5.0,
        }
    )
    assert updated.language_mode == "locked"
    assert updated.action_speed == "fast"
    assert updated.preferred_browser == "chrome"

    # Re-open from disk to prove persistence
    reloaded = MemoryStore(db_path=db).get_preferences()
    assert reloaded.language_mode == "locked"
    assert reloaded.preferred_language_code == "en-IN"
    assert reloaded.custom_instructions == "Prefer VS Code shortcuts and concise replies."
    assert reloaded.show_ghost_cursor is False
    assert reloaded.session_budget_usd == 5.0


def test_zero_secret_gate_rejects_keys_tokens_passwords_and_pans(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")

    secrets = [
        ("Google API key", "My key is AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz12345"),
        ("OpenAI key", "sk-1234567890abcdef1234567890abcdef"),
        ("GitHub PAT", "ghp_1234567890abcdefghij1234567890"),
        ("Slack token", "xoxb-" + "1234567890-1234567890-abcdefghijklmnop"),
        ("JWT", "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdef123456"),
        ("Private key", "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA"),
        ("Password", "password = SuperSecretPassword!123"),
        ("Visa PAN", "Card number 4532 0151 1283 0366 expires 12/29"),
    ]
    for title, bad_content in secrets:
        assert detect_secret_reason(bad_content) is not None, f"Failed to detect {title}"
        item, err = store.upsert(
            MemoryUpsertRequest(category="workspace_fact", title=title, content=bad_content)
        )
        assert item is None and err is not None

    assert store.stats()["total"] == 0

    # Normal facts and non-Luhn numbers MUST be accepted
    ok_item, ok_err = store.upsert(
        MemoryUpsertRequest(
            category="workspace_fact",
            title="Project repo path",
            content="Main workspace is at C:\\Projects\\my-app with port 8765.",
        )
    )
    assert ok_item is not None and ok_err is None
    assert store.stats()["total"] == 1


def test_fts5_search_punctuation_safety_procedures_and_scoped_reset(tmp_path: Path) -> None:
    store = MemoryStore(db_path=tmp_path / "memory.sqlite3")

    store.upsert(
        MemoryUpsertRequest(
            category="user_preference",
            title="Default Browser",
            content="User prefers Brave browser for docs and research.",
        )
    )
    store.upsert(
        MemoryUpsertRequest(
            category="app_card",
            canonical_key="app_card:code.exe",
            app_process="code.exe",
            title="App Card: code.exe",
            content="Stack=electron_chromium; Shortcuts=[Command Palette=Ctrl+Shift+P]",
        )
    )
    proc = store.record_verified_procedure(
        goal="Open Command Palette in VS Code",
        app_process="code.exe",
        verified_steps=["hotkey(Ctrl+Shift+P)", "type(Format Document)"],
        outcome_summary="Formatted active file cleanly.",
    )
    assert proc is not None

    fail = store.record_failure_note(
        goal="Click hidden menu",
        app_process="code.exe",
        reason="Detected oscillation",
        failed_action="click",
    )
    assert fail is not None

    # Punctuation-heavy FTS query must never raise sqlite3.OperationalError
    hits = store.search('C++ / "OR" (NOT) * command palette???', app_process="code.exe")
    assert any(h.app_process == "code.exe" for h in hits)

    prompt_ctx = store.recall_for_prompt("Format document in VS Code", app_process="code.exe", max_chars=800)
    assert "APP_CARD" in prompt_ctx
    assert "PROCEDURE" in prompt_ctx
    assert len(prompt_ctx) <= 800

    # Forget single item
    assert store.forget(fail.id) is True
    assert store.forget("does-not-exist") is False

    # Scoped reset removes ONLY procedures/failure_notes while preserving app_cards and user preferences
    removed_procs = store.reset("procedures")
    assert removed_procs == 1
    st_after = store.stats()
    assert st_after.get("procedure", 0) == 0
    assert st_after.get("app_card", 0) == 1
    assert st_after.get("user_preference", 0) == 1

    # Full reset clears all items atomically
    removed_all = store.reset("all")
    assert removed_all == 2
    assert store.stats()["total"] == 0
