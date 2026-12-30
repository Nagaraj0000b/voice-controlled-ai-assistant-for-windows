"""Persistent local SQLite WAL + FTS5 Memory, Preferences & Procedural Experience store (v1.0.0).

Design & Security:
- Single local SQLite database (`%LOCALAPPDATA%\\voice-controlled-ai-assistant-for-windows\\memory.sqlite3`, WAL mode)
  holding user preferences (language preference, custom instructions, decoupled action speed,
  keep-focus policy, overlay theme, preferred browser, soft session budget) and structured
  memory items (`user_preference`, `workspace_fact`, `app_card`, `procedure`, `failure_note`).
- Indexed via SQLite FTS5 (`bm25()` ranking) with strict query tokenization so punctuation
  never causes FTS syntax errors.
- Zero-Secret Gate: deterministically rejects API keys, bearer tokens, JWTs, PEM blocks,
  password assignments, and Luhn-valid payment PANs before any row is written.
- Verified-Only Procedural Learning: procedures are stored strictly from verified successful
  runs (`state == "succeeded"` and `verified_actions >= 1`), deduplicated by `canonical_key`.
- Explicit Forget & Scoped Reset: deleting or resetting memory removes rows atomically from
  both `memory_items` and `memory_fts` immediately.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Iterator, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .bridge_auth import default_appdata_dir

logger = logging.getLogger(__name__)

MemoryCategory = Literal["user_preference", "workspace_fact", "app_card", "procedure", "failure_note"]
MemoryResetScope = Literal["all", "procedures", "app_cards", "facts"]
ActionSpeedPreset = Literal["deliberate", "balanced", "fast"]
KeepFocusMode = Literal["automatic", "always_pill", "yield_to_target"]
LanguageMode = Literal["auto", "locked"]
BrowserChoice = Literal["default", "edge", "chrome", "brave", "firefox"]
AppLaunchKind = Literal["executable", "shortcut", "aumid", "app_uri"]
AppBindingSource = Literal["demonstration", "manual", "discovered"]

_BINDING_BLOCKED_SCHEMES: tuple[str, ...] = (
    "file:",
    "javascript:",
    "data:",
    "vbscript:",
    "ms-msdt:",
    "search-ms:",
    "shell:",
    "mhtml:",
    "ms-appinstaller:",
    "ms-officecmd:",
    "jscript:",
)
_BINDING_FORBIDDEN_CHARS: frozenset[str] = frozenset(";&|`$<>\"'\n\r\x00")


def normalize_app_alias_key(raw: str) -> str:
    """Normalize a spoken app alias or display name into a deterministic lookup key.

    Parameters
    ----------
    raw:
        Raw spoken name, executable filename, or shortcut stem (e.g. ``"Antigravity_IDE.lnk"``).

    Returns
    -------
    str
        Lowercased, whitespace-collapsed key with ``.exe``/``.lnk`` stripped and
        underscores/hyphens folded to spaces.
    """
    cleaned = (raw or "").strip().lower()
    if cleaned.endswith((".exe", ".lnk")):
        cleaned = cleaned[:-4]
    return " ".join(re.sub(r"[_-]+", " ", cleaned).split())


# ---------------------------------------------------------------------------
# Zero-Secret Gate (Rejects Credentials / Payment PANs Before Persistence)
# ---------------------------------------------------------------------------

_SECRET_REJECT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AIza[0-9A-Za-z\-_]{16,}"), "google_api_key"),
    (re.compile(r"\bauth_tokens/[A-Za-z0-9._-]{8,}"), "gemini_ephemeral_token"),
    (re.compile(r"\b(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{16,}"), "stripe_key"),
    (re.compile(r"\bsk-[A-Za-z0-9\-_]{16,}"), "openai_or_provider_key"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "aws_access_key"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"), "github_token"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{16,}"), "slack_token"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{16,}"), "bearer_token"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{8,}"), "jwt_token"),
    (re.compile(r"-----BEGIN\s+[A-Z ]*PRIVATE KEY-----"), "private_key_block"),
    (
        re.compile(r"(?i)\b(?:password|passwd|pwd|api[_-]?key|client[_-]?secret|access[_-]?token)\s*[:=]\s*\S{4,}"),
        "credential_assignment",
    ),
)

def _escape_sql_like(raw: str) -> str:
    """Escape SQL LIKE wildcards (`\\`, `%`, `_`) so substring searches match literally."""
    return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

_PAN_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9_])(?:\d[ -]?){13,19}(?![A-Za-z0-9_])")


def _passes_luhn(digits: str) -> bool:
    """Return True if an all-digit string passes the Luhn checksum (payment card PAN check)."""
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    rev = digits[::-1]
    for idx, ch in enumerate(rev):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def detect_secret_reason(text: str) -> str | None:
    """Return a short reason string if `text` appears to contain a secret or payment card, else None."""
    if not text:
        return None
    for pat, reason in _SECRET_REJECT_PATTERNS:
        if pat.search(text):
            return reason
    for match in _PAN_CANDIDATE_RE.finditer(text):
        digits = re.sub(r"\D", "", match.group(0))
        if _passes_luhn(digits):
            return "payment_card_pan"
    return None


def _sanitize_fts_query(raw: str) -> str:
    """Convert arbitrary text into a safe SQLite FTS5 OR-token query (never throws syntax errors)."""
    tokens = re.findall(r"[A-Za-z0-9_]{2,32}", (raw or "").lower())
    seen: list[str] = []
    for tok in tokens:
        if tok in ("and", "or", "not", "near"):
            continue
        if tok not in seen:
            seen.append(tok)
        if len(seen) >= 10:
            break
    if not seen:
        return ""
    return " OR ".join(f'"{t}"*' for t in seen)


# ---------------------------------------------------------------------------
# Strict Pydantic v2 Schemas
# ---------------------------------------------------------------------------


class UserPreferences(BaseModel):
    """Persisted daily-driver preferences (Skydive parity + anti-drift language policy)."""

    model_config = ConfigDict(extra="ignore")

    language_mode: LanguageMode = "auto"
    preferred_language_code: str = Field(default="en-US", max_length=24)
    preferred_language_label: str = Field(default="English (US)", max_length=64)
    custom_instructions: str = Field(default="", max_length=2000)
    action_speed: ActionSpeedPreset = "balanced"
    keep_focus_mode: KeepFocusMode = "automatic"
    preferred_browser: BrowserChoice = "default"
    show_ghost_cursor: bool = True
    overlay_bg_color: str = Field(default="#111827", max_length=24)
    overlay_text_color: str = Field(default="#F9FAFB", max_length=24)
    overlay_accent_color: str = Field(default="#22D3EE", max_length=24)
    session_budget_usd: float = Field(default=0.0, ge=0.0, le=500.0)
    # Screen Privacy Shield (v1.1.0)
    privacy_shield_enabled: bool = True
    privacy_mask_passwords: bool = True
    privacy_mask_incognito: bool = True
    privacy_redaction_mode: Literal["mask_rects", "pause_frame"] = "mask_rects"
    privacy_blocked_processes: list[str] = Field(
        default_factory=lambda: [
            "1password.exe",
            "bitwarden.exe",
            "keepass.exe",
            "keepassxc.exe",
            "dashlane.exe",
            "lastpass.exe",
            "credentialuibroker.exe",
            "consent.exe",
        ],
        max_length=64,
    )
    privacy_blocked_title_keywords: list[str] = Field(
        default_factory=lambda: [
            "inprivate",
            "incognito",
            "private browsing",
            "password manager",
            "authenticator",
        ],
        max_length=64,
    )
    privacy_blocked_domains: list[str] = Field(
        default_factory=lambda: [
            "1password.com",
            "vault.bitwarden.com",
            "lastpass.com",
            "dashlane.com",
            "keepassxc.org",
        ],
        max_length=64,
    )


class MemoryItem(BaseModel):
    """Single persisted memory entry (preference, fact, App Card, verified procedure, or failure note)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    category: MemoryCategory
    canonical_key: str
    app_process: str = ""
    title: str
    content: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    confidence: float = 1.0
    hit_count: int = 0
    created_utc: str
    updated_utc: str
    last_used_utc: str | None = None


class MemoryUpsertRequest(BaseModel):
    """Zero-trust payload to save or update a persistent memory entry."""

    model_config = ConfigDict(extra="forbid")

    category: MemoryCategory = "workspace_fact"
    canonical_key: str | None = Field(default=None, max_length=120)
    app_process: str = Field(default="", max_length=96)
    title: str = Field(min_length=1, max_length=140)
    content: str = Field(min_length=1, max_length=2400)
    metadata: dict[str, Any] = Field(default_factory=dict)
    confidence: float = Field(default=1.0, ge=0.1, le=1.0)


RoutineStepKind = Literal[
    "launch_app",
    "focus_window",
    "manage_window",
    "organize_windows",
    "open_url",
    "web_search",
    "browser_switch_tab",
    "browser_act",
    "media_control",
    "click_ui_element",
    "uia_set_value",
    "keyboard_hotkey",
    "keyboard_type",
    "file_action",
    "open_windows_setting",
    "clipboard_action",
    "calculator_compute",
    "wait",
    "computer_use_step",
]

_ROUTINE_STEP_META_KEYS: frozenset[str] = frozenset({"kind", "args", "label", "delay_ms", "optional", "fallback_goal"})


class RoutineStep(BaseModel):
    """Single validated step inside a Deterministic One-Voice Routine (zero arbitrary shell)."""

    model_config = ConfigDict(extra="forbid")

    kind: RoutineStepKind
    args: dict[str, Any] = Field(default_factory=dict)
    label: str = Field(default="", max_length=120)
    delay_ms: int = Field(default=150, ge=0, le=10000)
    optional: bool = False
    fallback_goal: str | None = Field(default=None, max_length=400)

    @model_validator(mode="before")
    @classmethod
    def _normalize_step_payload(cls, raw: Any) -> Any:
        """Fold flat step-specific keys into ``args`` and strip ephemeral browser IDs."""
        if not isinstance(raw, dict):
            return raw
        data = dict(raw)
        nested_args = dict(data.get("args")) if isinstance(data.get("args"), dict) else {}
        for k in list(data.keys()):
            if k not in _ROUTINE_STEP_META_KEYS:
                val = data.pop(k)
                # Avoid clobbering nested args with redundant top-level kind alias (e.g. action='open_url').
                if k == "action" and str(val).strip().lower() == str(data.get("kind") or "").strip().lower():
                    continue
                if k not in nested_args:
                    nested_args[k] = val
        kind = str(data.get("kind") or "").strip().lower()
        if kind == "browser_act":
            # Ephemeral tab_id / snapshot ref never survive across browser sessions.
            nested_args.pop("tab_id", None)
            if nested_args.get("target") or nested_args.get("selector"):
                nested_args.pop("ref", None)
            if not nested_args.get("action"):
                nested_args["action"] = "click"
        elif kind == "media_control":
            act = str(nested_args.get("action") or "").strip().lower()
            if act in ("play", "pause", "resume", "toggle"):
                nested_args["action"] = "play_pause"
            elif act in ("next", "skip"):
                nested_args["action"] = "next_track"
            elif act in ("prev", "previous", "back"):
                nested_args["action"] = "prev_track"
            elif act == "mute":
                nested_args["action"] = "volume_mute"
        data["args"] = nested_args
        return data

    @model_validator(mode="after")
    def _validate_required_args(self) -> "RoutineStep":
        """Reject empty/broken routine steps at save time instead of failing silently at runtime."""
        a = self.args or {}
        if self.kind == "open_url" and not str(a.get("url") or "").strip():
            raise ValueError("open_url step requires non-empty args.url")
        if self.kind == "web_search" and not str(a.get("query") or "").strip():
            raise ValueError("web_search step requires non-empty args.query")
        if self.kind == "launch_app" and not str(a.get("target") or "").strip():
            raise ValueError("launch_app step requires non-empty args.target")
        if self.kind == "browser_act" and not (a.get("target") or a.get("selector") or a.get("ref")):
            raise ValueError("browser_act step requires args.target or args.selector")
        if self.kind == "media_control" and not str(a.get("action") or "").strip():
            raise ValueError("media_control step requires args.action (e.g. play_pause, next_track, set_volume)")
        return self


class RoutineParameter(BaseModel):
    """Named reusable parameter slot inside a taught or manually defined Routine."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=48)
    description: str = Field(default="", max_length=160)
    default_value: str = Field(default="", max_length=240)
    required: bool = False


RoutineSource = Literal["manual", "agent", "user_demo"]


class Routine(BaseModel):
    """Saved deterministic multi-step routine triggered by voice phrase or 1-click chip."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    trigger_phrases: list[str] = Field(default_factory=list)
    steps: list[RoutineStep] = Field(default_factory=list)
    parameters: list[RoutineParameter] = Field(default_factory=list)
    source: RoutineSource = "manual"
    icon: Literal["paint", "browser", "scan", "layout", "settings", "zap"] = "zap"
    run_count: int = 0
    last_run_utc: str | None = None
    created_utc: str
    updated_utc: str


class RoutineUpsertRequest(BaseModel):
    """Zero-trust payload to create or update a Deterministic One-Voice Routine."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(default=None, max_length=64)
    name: str = Field(min_length=1, max_length=80)
    trigger_phrases: list[str] = Field(default_factory=list, max_length=12)
    steps: list[RoutineStep] = Field(min_length=1, max_length=20)
    parameters: list[RoutineParameter] = Field(default_factory=list, max_length=12)
    source: RoutineSource = "manual"
    icon: Literal["paint", "browser", "scan", "layout", "settings", "zap"] = "zap"


ErrorSeverity = Literal["low", "medium", "high"]
ErrorLessonStatus = Literal["active", "resolved"]
ErrorLessonSource = Literal["tool_error", "verifier", "trace_miner", "user_correction"]


class ErrorLesson(BaseModel):
    """Deduplicated, escalating lesson learned from repeatable tool or GUI errors."""

    model_config = ConfigDict(extra="forbid")

    id: str
    signature: str
    app_process: str = ""
    domain: str = ""
    tool_name: str = ""
    error_pattern: str
    avoid_rule: str
    resolution: str = ""
    occurrence_count: int = 1
    prevented_count: int = 0
    severity: ErrorSeverity = "low"
    status: ErrorLessonStatus = "active"
    confidence: float = 0.6
    pinned: bool = False
    source: ErrorLessonSource = "tool_error"
    last_verified_utc: str | None = None
    created_utc: str
    updated_utc: str
    last_seen_utc: str


class ErrorLessonUpsertRequest(BaseModel):
    """Zero-trust payload to record or escalate a deduplicated Error Lesson."""

    model_config = ConfigDict(extra="forbid")

    signature: str | None = Field(default=None, max_length=160)
    app_process: str = Field(default="", max_length=96)
    domain: str = Field(default="", max_length=120)
    tool_name: str = Field(default="", max_length=64)
    error_pattern: str = Field(min_length=1, max_length=320)
    avoid_rule: str = Field(min_length=1, max_length=400)
    resolution: str = Field(default="", max_length=400)
    source: ErrorLessonSource = "tool_error"
    pinned: bool = False
    confidence: float = Field(default=0.65, ge=0.1, le=1.0)


class PlaybookStep(BaseModel):
    """Single verified step inside a learned Playbook (semantic + optional deterministic step)."""

    model_config = ConfigDict(extra="forbid")

    tool_or_action: str = Field(min_length=1, max_length=64)
    label: str = Field(default="", max_length=160)
    args: dict[str, Any] = Field(default_factory=dict)
    target_name: str | None = Field(default=None, max_length=140)
    expected_evidence: str = Field(default="", max_length=160)
    deterministic_step: RoutineStep | None = None
    fallback_goal: str | None = Field(default=None, max_length=400)


class Playbook(BaseModel):
    """Verified, confidence-scored multi-step process compiled from successful runs."""

    model_config = ConfigDict(extra="forbid")

    id: str
    canonical_key: str
    name: str
    goal_pattern: str
    trigger_phrases: list[str] = Field(default_factory=list)
    app_process: str = ""
    domain: str = ""
    steps: list[PlaybookStep] = Field(default_factory=list)
    verification_summary: str = ""
    deterministic_ready: bool = False
    success_count: int = 1
    fail_count: int = 0
    consecutive_failures: int = 0
    confidence: float = 0.67
    auto_compiled: bool = True
    created_utc: str
    updated_utc: str
    last_run_utc: str | None = None


class PlaybookUpsertRequest(BaseModel):
    """Zero-trust payload to save or update a verified Playbook."""

    model_config = ConfigDict(extra="forbid")

    canonical_key: str | None = Field(default=None, max_length=160)
    name: str = Field(min_length=1, max_length=120)
    goal_pattern: str = Field(min_length=1, max_length=240)
    trigger_phrases: list[str] = Field(default_factory=list, max_length=12)
    app_process: str = Field(default="", max_length=96)
    domain: str = Field(default="", max_length=120)
    steps: list[PlaybookStep] = Field(min_length=1, max_length=20)
    verification_summary: str = Field(default="", max_length=320)
    deterministic_ready: bool = False
    auto_compiled: bool = True


class AppBinding(BaseModel):
    """Persistent, deterministic mapping from spoken aliases to a concrete Windows app identity."""

    model_config = ConfigDict(extra="forbid")

    id: str
    canonical_name: str
    aliases: list[str] = Field(default_factory=list)
    launch_kind: AppLaunchKind
    launch_target: str
    launch_args: list[str] = Field(default_factory=list)
    working_dir: str = ""
    process_name: str = ""
    exe_path: str = ""
    aumid: str = ""
    window_class: str = ""
    window_title_hint: str = ""
    source: AppBindingSource = "demonstration"
    use_count: int = 0
    created_utc: str
    updated_utc: str
    last_used_utc: str | None = None


class AppBindingUpsertRequest(BaseModel):
    """Zero-trust payload to save or update a learned Windows App Binding."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(default=None, max_length=64)
    canonical_name: str = Field(min_length=1, max_length=120)
    aliases: list[str] = Field(default_factory=list, max_length=12)
    launch_kind: AppLaunchKind
    launch_target: str = Field(min_length=1, max_length=1024)
    launch_args: list[str] = Field(default_factory=list, max_length=10)
    working_dir: str = Field(default="", max_length=512)
    process_name: str = Field(default="", max_length=128)
    exe_path: str = Field(default="", max_length=1024)
    aumid: str = Field(default="", max_length=256)
    window_class: str = Field(default="", max_length=128)
    window_title_hint: str = Field(default="", max_length=160)
    source: AppBindingSource = "demonstration"
    replace_aliases: bool = False

    @field_validator("launch_target")
    @classmethod
    def validate_launch_target(cls, value: str) -> str:
        """Reject empty targets, shell metacharacters, and disallowed URI schemes."""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("launch_target cannot be empty.")
        if any(ch in _BINDING_FORBIDDEN_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise ValueError("launch_target contains disallowed shell metacharacters.")
        low = cleaned.lower()
        if any(low.startswith(bad) for bad in _BINDING_BLOCKED_SCHEMES):
            raise ValueError("launch_target uses a disallowed URI scheme.")
        return cleaned

    @field_validator("launch_args")
    @classmethod
    def validate_launch_args(cls, values: list[str]) -> list[str]:
        """Validate optional launch arguments against shell metacharacters and length bounds."""
        cleaned: list[str] = []
        for raw in values:
            item = str(raw).strip()
            if not item:
                continue
            if len(item) > 512:
                raise ValueError("Individual launch argument exceeds 512 characters.")
            if any(ch in _BINDING_FORBIDDEN_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in item):
                raise ValueError("Launch argument contains disallowed shell metacharacters.")
            cleaned.append(item)
        return cleaned


class InstalledAppEntry(BaseModel):
    """Persisted ground-truth installed Windows application in the local SQLite registry."""

    model_config = ConfigDict(extra="forbid")

    id: str
    display_name: str
    norm_name: str
    launch_kind: AppLaunchKind
    launch_target: str
    launch_args: list[str] = Field(default_factory=list)
    working_dir: str = ""
    exe_path: str = ""
    process_name: str = ""
    aumid: str = ""
    source: str = "start_menu"
    description: str = ""
    pinned: bool = False
    launch_count: int = 0
    last_seen_utc: str
    updated_utc: str


# ---------------------------------------------------------------------------
# Thread-Safe SQLite WAL + FTS5 MemoryStore
# ---------------------------------------------------------------------------


class MemoryStore:
    """Thread-safe local SQLite WAL + FTS5 store for preferences, App Cards, and verified procedures."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = db_path or (default_appdata_dir() / "memory.sqlite3")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._prefs_cache: UserPreferences | None = None
        self._bindings_cache: list[AppBinding] | None = None
        self._stats_counters: dict[str, int] = {
            "prefs_cache_hits": 0,
            "prefs_cache_misses": 0,
            "bindings_cache_hits": 0,
            "bindings_cache_misses": 0,
            "secret_rejections": 0,
            "fts_queries": 0,
            "fts_fallbacks": 0,
            "writes_committed": 0,
        }
        self._init_schema()

    def debug_snapshot(self) -> dict[str, Any]:
        """Return privacy-safe SQLite store health and cache telemetry."""
        counts = self.stats()
        with self._lock:
            counters = dict(self._stats_counters)
            prefs_cached = self._prefs_cache is not None
            bindings_cached = len(self._bindings_cache) if self._bindings_cache is not None else None
        return {
            "db_name": self._db_path.name,
            "prefs_cached": prefs_cached,
            "bindings_cached": bindings_cached,
            "counts": counts,
            "counters": counters,
        }

    def format_debug_report(self) -> str:
        """Return a compact single-line testing-mode summary."""
        snap = self.debug_snapshot()
        c = snap["counters"]
        return (
            f"MemoryStore db={snap['db_name']} total={snap['counts'].get('total', 0)} "
            f"prefs_cache={c['prefs_cache_hits']}h/{c['prefs_cache_misses']}m "
            f"bindings_cache={c['bindings_cache_hits']}h/{c['bindings_cache_misses']}m "
            f"fts={c['fts_queries']} writes={c['writes_committed']} secret_blocks={c['secret_rejections']}"
        )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS preferences (
                        pref_key TEXT PRIMARY KEY,
                        value_json TEXT NOT NULL,
                        updated_utc TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS memory_items (
                        id TEXT PRIMARY KEY,
                        category TEXT NOT NULL CHECK (category IN (
                            'user_preference', 'workspace_fact', 'app_card', 'procedure', 'failure_note'
                        )),
                        canonical_key TEXT NOT NULL UNIQUE,
                        app_process TEXT NOT NULL DEFAULT '',
                        title TEXT NOT NULL,
                        content TEXT NOT NULL,
                        metadata_json TEXT NOT NULL DEFAULT '{}',
                        confidence REAL NOT NULL DEFAULT 1.0,
                        hit_count INTEGER NOT NULL DEFAULT 0,
                        created_utc TEXT NOT NULL,
                        updated_utc TEXT NOT NULL,
                        last_used_utc TEXT
                    );

                    CREATE INDEX IF NOT EXISTS idx_memory_category ON memory_items(category);
                    CREATE INDEX IF NOT EXISTS idx_memory_app_process ON memory_items(app_process);

                    CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                        item_id UNINDEXED,
                        category UNINDEXED,
                        app_process,
                        canonical_key,
                        title,
                        content,
                        tokenize='unicode61'
                    );

                    CREATE TABLE IF NOT EXISTS routines (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL UNIQUE,
                        trigger_phrases_json TEXT NOT NULL DEFAULT '[]',
                        steps_json TEXT NOT NULL DEFAULT '[]',
                        icon TEXT NOT NULL DEFAULT 'zap',
                        run_count INTEGER NOT NULL DEFAULT 0,
                        last_run_utc TEXT,
                        created_utc TEXT NOT NULL,
                        updated_utc TEXT NOT NULL
                    );

                    CREATE VIRTUAL TABLE IF NOT EXISTS routines_fts USING fts5(
                        routine_id UNINDEXED,
                        name,
                        triggers,
                        tokenize='unicode61'
                    );

                    CREATE TABLE IF NOT EXISTS error_lessons (
                        id TEXT PRIMARY KEY,
                        signature TEXT NOT NULL UNIQUE,
                        app_process TEXT NOT NULL DEFAULT '',
                        domain TEXT NOT NULL DEFAULT '',
                        tool_name TEXT NOT NULL DEFAULT '',
                        error_pattern TEXT NOT NULL,
                        avoid_rule TEXT NOT NULL,
                        resolution TEXT NOT NULL DEFAULT '',
                        occurrence_count INTEGER NOT NULL DEFAULT 1,
                        prevented_count INTEGER NOT NULL DEFAULT 0,
                        severity TEXT NOT NULL DEFAULT 'low' CHECK (severity IN ('low', 'medium', 'high')),
                        status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'resolved')),
                        created_utc TEXT NOT NULL,
                        updated_utc TEXT NOT NULL,
                        last_seen_utc TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_error_lessons_proc ON error_lessons(app_process);
                    CREATE INDEX IF NOT EXISTS idx_error_lessons_domain ON error_lessons(domain);
                    CREATE INDEX IF NOT EXISTS idx_error_lessons_tool ON error_lessons(tool_name);

                    CREATE VIRTUAL TABLE IF NOT EXISTS error_lessons_fts USING fts5(
                        lesson_id UNINDEXED,
                        app_process,
                        domain,
                        tool_name,
                        error_pattern,
                        avoid_rule,
                        resolution,
                        tokenize='unicode61'
                    );

                    CREATE TABLE IF NOT EXISTS playbooks (
                        id TEXT PRIMARY KEY,
                        canonical_key TEXT NOT NULL UNIQUE,
                        name TEXT NOT NULL,
                        goal_pattern TEXT NOT NULL,
                        trigger_phrases_json TEXT NOT NULL DEFAULT '[]',
                        app_process TEXT NOT NULL DEFAULT '',
                        domain TEXT NOT NULL DEFAULT '',
                        steps_json TEXT NOT NULL DEFAULT '[]',
                        verification_summary TEXT NOT NULL DEFAULT '',
                        deterministic_ready INTEGER NOT NULL DEFAULT 0,
                        success_count INTEGER NOT NULL DEFAULT 1,
                        fail_count INTEGER NOT NULL DEFAULT 0,
                        consecutive_failures INTEGER NOT NULL DEFAULT 0,
                        confidence REAL NOT NULL DEFAULT 0.67,
                        auto_compiled INTEGER NOT NULL DEFAULT 1,
                        created_utc TEXT NOT NULL,
                        updated_utc TEXT NOT NULL,
                        last_run_utc TEXT
                    );

                    CREATE INDEX IF NOT EXISTS idx_playbooks_proc ON playbooks(app_process);
                    CREATE INDEX IF NOT EXISTS idx_playbooks_domain ON playbooks(domain);

                    CREATE VIRTUAL TABLE IF NOT EXISTS playbooks_fts USING fts5(
                        playbook_id UNINDEXED,
                        app_process,
                        domain,
                        name,
                        goal_pattern,
                        triggers,
                        tokenize='unicode61'
                    );

                    CREATE TABLE IF NOT EXISTS app_bindings (
                        id TEXT PRIMARY KEY,
                        canonical_name TEXT NOT NULL,
                        aliases_json TEXT NOT NULL DEFAULT '[]',
                        launch_kind TEXT NOT NULL CHECK (launch_kind IN (
                            'executable', 'shortcut', 'aumid', 'app_uri'
                        )),
                        launch_target TEXT NOT NULL,
                        launch_args_json TEXT NOT NULL DEFAULT '[]',
                        working_dir TEXT NOT NULL DEFAULT '',
                        process_name TEXT NOT NULL DEFAULT '',
                        exe_path TEXT NOT NULL DEFAULT '',
                        aumid TEXT NOT NULL DEFAULT '',
                        window_class TEXT NOT NULL DEFAULT '',
                        window_title_hint TEXT NOT NULL DEFAULT '',
                        source TEXT NOT NULL DEFAULT 'demonstration' CHECK (source IN (
                            'demonstration', 'manual', 'discovered'
                        )),
                        use_count INTEGER NOT NULL DEFAULT 0,
                        created_utc TEXT NOT NULL,
                        updated_utc TEXT NOT NULL,
                        last_used_utc TEXT
                    );

                    CREATE INDEX IF NOT EXISTS idx_app_bindings_proc ON app_bindings(process_name);
                    CREATE INDEX IF NOT EXISTS idx_app_bindings_exe ON app_bindings(exe_path);

                    CREATE VIRTUAL TABLE IF NOT EXISTS app_bindings_fts USING fts5(
                        binding_id UNINDEXED,
                        canonical_name,
                        aliases,
                        process_name,
                        window_title_hint,
                        tokenize='unicode61'
                    );

                    CREATE TABLE IF NOT EXISTS installed_apps (
                        id TEXT PRIMARY KEY,
                        identity_key TEXT NOT NULL UNIQUE,
                        display_name TEXT NOT NULL,
                        norm_name TEXT NOT NULL,
                        launch_kind TEXT NOT NULL CHECK (launch_kind IN (
                            'executable', 'shortcut', 'aumid', 'app_uri'
                        )),
                        launch_target TEXT NOT NULL,
                        launch_args_json TEXT NOT NULL DEFAULT '[]',
                        working_dir TEXT NOT NULL DEFAULT '',
                        exe_path TEXT NOT NULL DEFAULT '',
                        process_name TEXT NOT NULL DEFAULT '',
                        aumid TEXT NOT NULL DEFAULT '',
                        source TEXT NOT NULL DEFAULT 'start_menu',
                        description TEXT NOT NULL DEFAULT '',
                        pinned INTEGER NOT NULL DEFAULT 0,
                        launch_count INTEGER NOT NULL DEFAULT 0,
                        last_seen_utc TEXT NOT NULL,
                        updated_utc TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_installed_apps_norm ON installed_apps(norm_name);
                    CREATE INDEX IF NOT EXISTS idx_installed_apps_proc ON installed_apps(process_name);

                    CREATE VIRTUAL TABLE IF NOT EXISTS installed_apps_fts USING fts5(
                        app_id UNINDEXED,
                        display_name,
                        norm_name,
                        process_name,
                        description,
                        tokenize='unicode61'
                    );
                    """
                )
                self._ensure_column(conn, "routines", "parameters_json", "TEXT NOT NULL DEFAULT '[]'")
                self._ensure_column(conn, "routines", "source", "TEXT NOT NULL DEFAULT 'manual'")
                self._ensure_column(conn, "error_lessons", "confidence", "REAL NOT NULL DEFAULT 0.65")
                self._ensure_column(conn, "error_lessons", "pinned", "INTEGER NOT NULL DEFAULT 0")
                self._ensure_column(conn, "error_lessons", "source", "TEXT NOT NULL DEFAULT 'tool_error'")
                self._ensure_column(conn, "error_lessons", "last_verified_utc", "TEXT")

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl_type: str) -> None:
        """Idempotently add a column to an existing SQLite table without losing data."""
        existing = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")

    # ------------------------------------------------------------------
    # Preferences (Skydive Custom Instructions, Language, Speed, Focus)
    # ------------------------------------------------------------------

    def _load_preferences_locked(self, conn: sqlite3.Connection) -> UserPreferences:
        rows = conn.execute("SELECT pref_key, value_json FROM preferences").fetchall()
        raw: dict[str, Any] = {}
        for k, v_json in rows:
            try:
                raw[str(k)] = json.loads(v_json)
            except Exception:
                continue
        return UserPreferences.model_validate(raw)

    def get_preferences(self) -> UserPreferences:
        """Load persisted preferences merged with defaults (cached in memory across reads)."""
        with self._lock:
            if self._prefs_cache is not None:
                self._stats_counters["prefs_cache_hits"] += 1
                return self._prefs_cache.model_copy(deep=True)
            self._stats_counters["prefs_cache_misses"] += 1
            with self._connect() as conn:
                loaded = self._load_preferences_locked(conn)
            self._prefs_cache = loaded
            return loaded.model_copy(deep=True)

    def update_preferences(self, patch: dict[str, Any]) -> UserPreferences:
        """Atomically validate and persist a partial or full preferences update (rejects secrets)."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    current_prefs = self._prefs_cache or self._load_preferences_locked(conn)
                    cur = current_prefs.model_dump()
                    for k, v in patch.items():
                        if k in cur and v is not None:
                            cur[k] = v
                    validated = UserPreferences.model_validate(cur)
                    secret_hit = detect_secret_reason(validated.custom_instructions)
                    if secret_hit:
                        self._stats_counters["secret_rejections"] += 1
                        conn.execute("ROLLBACK;")
                        raise ValueError(f"Rejected custom instructions containing sensitive secret ({secret_hit}).")
                    dumped = validated.model_dump()
                    for k, v in dumped.items():
                        conn.execute(
                            """
                            INSERT INTO preferences (pref_key, value_json, updated_utc)
                            VALUES (?, ?, ?)
                            ON CONFLICT(pref_key) DO UPDATE SET value_json=excluded.value_json, updated_utc=excluded.updated_utc
                            """,
                            (k, json.dumps(v, ensure_ascii=False), now),
                        )
                    conn.execute("COMMIT;")
                    self._prefs_cache = validated
                    self._stats_counters["writes_committed"] += 1
                except Exception:
                    try:
                        conn.execute("ROLLBACK;")
                    except sqlite3.OperationalError:
                        pass
                    raise
            return validated.model_copy(deep=True)

    # ------------------------------------------------------------------
    # Memory CRUD, Deduplication & Zero-Secret Gate
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_item(row: tuple[Any, ...]) -> MemoryItem:
        meta: dict[str, Any] = {}
        try:
            parsed = json.loads(row[6]) if row[6] else {}
            if isinstance(parsed, dict):
                meta = parsed
        except Exception:
            meta = {}
        return MemoryItem(
            id=str(row[0]),
            category=row[1],
            canonical_key=str(row[2]),
            app_process=str(row[3] or ""),
            title=str(row[4]),
            content=str(row[5]),
            metadata=meta,
            confidence=float(row[7]),
            hit_count=int(row[8]),
            created_utc=str(row[9]),
            updated_utc=str(row[10]),
            last_used_utc=str(row[11]) if row[11] else None,
        )

    @staticmethod
    def _make_canonical_key(category: str, app_process: str, title: str, explicit: str | None) -> str:
        if explicit and explicit.strip():
            return re.sub(r"[^a-z0-9._:-]+", "_", explicit.strip().lower())[:120]
        slug = re.sub(r"[^a-z0-9]+", "_", title.strip().lower()).strip("_")[:64] or "entry"
        proc = re.sub(r"[^a-z0-9._-]+", "", app_process.strip().lower())[:32]
        return f"{category}:{proc}:{slug}" if proc else f"{category}:{slug}"

    def upsert(self, req: MemoryUpsertRequest) -> tuple[MemoryItem | None, str | None]:
        """Insert or supersede a memory item by `canonical_key`, rejecting any secret content.

        Returns:
            Tuple `(MemoryItem, None)` on success, or `(None, "rejected_secret:<reason>")` if blocked.
        """
        combined = f"{req.title}\n{req.content}\n{json.dumps(req.metadata, ensure_ascii=False)}"
        secret_reason = detect_secret_reason(combined)
        if secret_reason:
            with self._lock:
                self._stats_counters["secret_rejections"] += 1
            return None, f"rejected_secret:{secret_reason}"

        now = datetime.now(timezone.utc).isoformat()
        proc = req.app_process.strip().lower()
        ckey = self._make_canonical_key(req.category, proc, req.title, req.canonical_key)
        meta_json = json.dumps(req.metadata, ensure_ascii=False)

        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    existing = conn.execute(
                        "SELECT id, hit_count, created_utc FROM memory_items WHERE canonical_key = ?",
                        (ckey,),
                    ).fetchone()
                    if existing:
                        item_id, hit_count, created_utc = str(existing[0]), int(existing[1]), str(existing[2])
                        conn.execute(
                            """
                            UPDATE memory_items
                            SET category=?, app_process=?, title=?, content=?, metadata_json=?, confidence=?, updated_utc=?
                            WHERE id=?
                            """,
                            (req.category, proc, req.title.strip(), req.content.strip(), meta_json, req.confidence, now, item_id),
                        )
                        conn.execute("DELETE FROM memory_fts WHERE item_id = ?", (item_id,))
                    else:
                        item_id = f"mem_{uuid.uuid4().hex[:10]}"
                        hit_count = 0
                        created_utc = now
                        conn.execute(
                            """
                            INSERT INTO memory_items
                            (id, category, canonical_key, app_process, title, content, metadata_json, confidence, hit_count, created_utc, updated_utc, last_used_utc)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, NULL)
                            """,
                            (item_id, req.category, ckey, proc, req.title.strip(), req.content.strip(), meta_json, req.confidence, now, now),
                        )
                    conn.execute(
                        """
                        INSERT INTO memory_fts (item_id, category, app_process, canonical_key, title, content)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (item_id, req.category, proc, ckey, req.title.strip(), req.content.strip()),
                    )
                    conn.execute("COMMIT;")
                    self._stats_counters["writes_committed"] += 1
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

        return (
            MemoryItem(
                id=item_id,
                category=req.category,
                canonical_key=ckey,
                app_process=proc,
                title=req.title.strip(),
                content=req.content.strip(),
                metadata=dict(req.metadata),
                confidence=req.confidence,
                hit_count=hit_count,
                created_utc=created_utc,
                updated_utc=now,
                last_used_utc=None,
            ),
            None,
        )

    def list_items(
        self,
        *,
        category: MemoryCategory | None = None,
        app_process: str | None = None,
        limit: int = 50,
    ) -> list[MemoryItem]:
        """List stored memory items ordered by recency and hit count."""
        lim = max(1, min(200, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if category:
            clauses.append("category = ?")
            params.append(category)
        if app_process:
            clauses.append("app_process = ?")
            params.append(app_process.strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT id, category, canonical_key, app_process, title, content, metadata_json,
                   confidence, hit_count, created_utc, updated_utc, last_used_utc
            FROM memory_items
            {where}
            ORDER BY updated_utc DESC, hit_count DESC
            LIMIT ?
        """
        params.append(lim)
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        return [self._row_to_item(r) for r in rows]

    def search(
        self,
        query: str,
        *,
        category: MemoryCategory | None = None,
        app_process: str | None = None,
        limit: int = 8,
        touch_hits: bool = False,
    ) -> list[MemoryItem]:
        """Search memory via SQLite FTS5 `bm25()` + optional process/category filters."""
        lim = max(1, min(50, int(limit)))
        fts_q = _sanitize_fts_query(query)
        proc = (app_process or "").strip().lower()
        results: list[MemoryItem] = []
        seen_ids: set[str] = set()

        with self._lock:
            with self._connect() as conn:
                # 1. Exact App Card match for active process always ranks first
                if proc and (category is None or category == "app_card"):
                    rows = conn.execute(
                        """
                        SELECT id, category, canonical_key, app_process, title, content, metadata_json,
                               confidence, hit_count, created_utc, updated_utc, last_used_utc
                        FROM memory_items
                        WHERE app_process = ? AND category = 'app_card'
                        ORDER BY updated_utc DESC
                        LIMIT 2
                        """,
                        (proc,),
                    ).fetchall()
                    for r in rows:
                        item = self._row_to_item(r)
                        seen_ids.add(item.id)
                        results.append(item)

                # 2. FTS5 BM25 search
                if fts_q and len(results) < lim:
                    extra_clauses: list[str] = []
                    params: list[Any] = [fts_q]
                    if category:
                        extra_clauses.append("m.category = ?")
                        params.append(category)
                    if proc:
                        extra_clauses.append("(m.app_process = '' OR m.app_process = ?)")
                        params.append(proc)
                    extra_where = f"AND {' AND '.join(extra_clauses)}" if extra_clauses else ""
                    params.append(lim * 2)
                    self._stats_counters["fts_queries"] += 1
                    try:
                        rows = conn.execute(
                            f"""
                            SELECT m.id, m.category, m.canonical_key, m.app_process, m.title, m.content,
                                   m.metadata_json, m.confidence, m.hit_count, m.created_utc, m.updated_utc, m.last_used_utc
                            FROM memory_fts f
                            JOIN memory_items m ON m.id = f.item_id
                            WHERE memory_fts MATCH ?
                            {extra_where}
                            ORDER BY bm25(memory_fts) ASC, m.hit_count DESC
                            LIMIT ?
                            """,
                            params,
                        ).fetchall()
                    except sqlite3.OperationalError as exc:
                        self._stats_counters["fts_fallbacks"] += 1
                        logger.debug("memory_store: FTS5 memory search fallback (%s)", exc)
                        rows = []
                    for r in rows:
                        item = self._row_to_item(r)
                        if item.id not in seen_ids:
                            seen_ids.add(item.id)
                            results.append(item)
                        if len(results) >= lim:
                            break

                # 3. Fallback recent process-scoped procedures/failure notes if FTS had sparse hits
                if proc and len(results) < lim:
                    rows = conn.execute(
                        """
                        SELECT id, category, canonical_key, app_process, title, content, metadata_json,
                               confidence, hit_count, created_utc, updated_utc, last_used_utc
                        FROM memory_items
                        WHERE app_process = ?
                        ORDER BY hit_count DESC, updated_utc DESC
                        LIMIT ?
                        """,
                        (proc, lim),
                    ).fetchall()
                    for r in rows:
                        item = self._row_to_item(r)
                        if item.id not in seen_ids:
                            seen_ids.add(item.id)
                            results.append(item)
                        if len(results) >= lim:
                            break

                if touch_hits and results:
                    now = datetime.now(timezone.utc).isoformat()
                    placeholders = ",".join("?" for _ in results)
                    conn.execute(
                        f"UPDATE memory_items SET hit_count = hit_count + 1, last_used_utc = ? WHERE id IN ({placeholders})",
                        [now, *[item.id for item in results]],
                    )
        return results[:lim]

    def forget(self, item_id_or_key: str) -> bool:
        """Immediately remove one memory item by `id` or `canonical_key` from table + FTS index."""
        needle = item_id_or_key.strip()
        if not needle:
            return False
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    row = conn.execute(
                        "SELECT id FROM memory_items WHERE id = ? OR canonical_key = ?",
                        (needle, needle.lower()),
                    ).fetchone()
                    if not row:
                        conn.execute("COMMIT;")
                        return False
                    target_id = str(row[0])
                    conn.execute("DELETE FROM memory_items WHERE id = ?", (target_id,))
                    conn.execute("DELETE FROM memory_fts WHERE item_id = ?", (target_id,))
                    conn.execute("COMMIT;")
                    return True
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

    def reset(self, scope: MemoryResetScope = "all") -> int:
        """Delete stored memory entries by scope immediately (Skydive 'Reset memory' parity)."""
        cat_map: dict[MemoryResetScope, tuple[str, ...] | None] = {
            "all": None,
            "procedures": ("procedure", "failure_note"),
            "app_cards": ("app_card",),
            "facts": ("user_preference", "workspace_fact"),
        }
        cats = cat_map[scope]
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    if cats is None:
                        cur = conn.execute("DELETE FROM memory_items")
                        conn.execute("DELETE FROM memory_fts")
                        cur_el = conn.execute("DELETE FROM error_lessons")
                        conn.execute("DELETE FROM error_lessons_fts")
                        cur_pb = conn.execute("DELETE FROM playbooks")
                        conn.execute("DELETE FROM playbooks_fts")
                        cur_ab = conn.execute("DELETE FROM app_bindings")
                        conn.execute("DELETE FROM app_bindings_fts")
                        deleted = (
                            int(cur.rowcount or 0)
                            + int(cur_el.rowcount or 0)
                            + int(cur_pb.rowcount or 0)
                            + int(cur_ab.rowcount or 0)
                        )
                    else:
                        placeholders = ",".join("?" for _ in cats)
                        ids = [
                            str(r[0])
                            for r in conn.execute(
                                f"SELECT id FROM memory_items WHERE category IN ({placeholders})", cats
                            ).fetchall()
                        ]
                        cur = conn.execute(f"DELETE FROM memory_items WHERE category IN ({placeholders})", cats)
                        for iid in ids:
                            conn.execute("DELETE FROM memory_fts WHERE item_id = ?", (iid,))
                        deleted = int(cur.rowcount or 0)
                        if scope == "procedures":
                            cur_el = conn.execute("DELETE FROM error_lessons")
                            conn.execute("DELETE FROM error_lessons_fts")
                            cur_pb = conn.execute("DELETE FROM playbooks")
                            conn.execute("DELETE FROM playbooks_fts")
                            deleted += int(cur_el.rowcount or 0) + int(cur_pb.rowcount or 0)
                    conn.execute("COMMIT;")
                    if cats is None:
                        self._bindings_cache = None
                    self._stats_counters["writes_committed"] += 1
                    return deleted
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

    def stats(self) -> dict[str, int]:
        """Return per-category memory, error lesson, playbook, app binding, and installed app counts."""
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute("SELECT category, COUNT(*) FROM memory_items GROUP BY category").fetchall()
                el_count = int(conn.execute("SELECT COUNT(*) FROM error_lessons").fetchone()[0] or 0)
                pb_count = int(conn.execute("SELECT COUNT(*) FROM playbooks").fetchone()[0] or 0)
                ab_count = int(conn.execute("SELECT COUNT(*) FROM app_bindings").fetchone()[0] or 0)
                ia_count = int(conn.execute("SELECT COUNT(*) FROM installed_apps").fetchone()[0] or 0)
        counts = {str(r[0]): int(r[1]) for r in rows}
        base_total = sum(counts.values())
        if el_count:
            counts["error_lesson"] = el_count
        if pb_count:
            counts["playbook"] = pb_count
        if ab_count:
            counts["app_binding"] = ab_count
        if ia_count:
            counts["installed_app"] = ia_count
        counts["total"] = base_total + el_count + pb_count + ab_count
        return counts

    # ------------------------------------------------------------------
    # High-Level Agent Recall & Verified Experience Distillation
    # ------------------------------------------------------------------

    def recall_for_prompt(
        self,
        query: str,
        *,
        app_process: str | None = None,
        limit: int = 6,
        max_chars: int = 1200,
    ) -> str:
        """Build a compact, bounded memory context snippet for Live or Computer Use prompts.

        Always preserves top global ``user_preference`` items and (when ``query`` is empty)
        recent global ``workspace_fact`` items even when ``app_process`` is active, so window
        switches never evict user-taught rules or workspace facts from session memory.
        """
        items = self.search(query, app_process=app_process, limit=limit, touch_hits=True)
        seen = {i.id for i in items}
        if len(items) < limit:
            prefs = self.list_items(category="user_preference", limit=4)
            for p in prefs:
                if p.id not in seen:
                    items.append(p)
                    seen.add(p.id)
                if len(items) >= limit:
                    break
        if not (query or "").strip() and len(items) < limit:
            facts = self.list_items(category="workspace_fact", limit=4)
            for f in facts:
                if f.id not in seen and (not f.app_process or f.app_process == (app_process or "").strip().lower()):
                    items.append(f)
                    seen.add(f.id)
                if len(items) >= limit:
                    break
        if not items:
            return ""
        lines: list[str] = []
        used = 0
        for item in items:
            tag = item.category.upper()
            proc_part = f" [{item.app_process}]" if item.app_process else ""
            entry = f"- ({tag}{proc_part}) {item.title}: {item.content}"
            if len(entry) > 340:
                entry = entry[:337] + "..."
            if used + len(entry) + 1 > max_chars:
                break
            lines.append(entry)
            used += len(entry) + 1
        return "\n".join(lines)

    def record_verified_procedure(
        self,
        *,
        goal: str,
        app_process: str,
        verified_steps: list[str],
        outcome_summary: str,
    ) -> MemoryItem | None:
        """Distill a verified successful run into a reusable procedural memory entry."""
        clean_steps = [s.strip() for s in verified_steps if s and s.strip()][:8]
        if not clean_steps or not goal.strip():
            return None
        proc = (app_process or "").strip().lower()
        title = goal.strip()[:120]
        content = f"Verified steps: {' -> '.join(clean_steps)}. Result: {outcome_summary[:180]}"
        item, _err = self.upsert(
            MemoryUpsertRequest(
                category="procedure",
                app_process=proc,
                title=title,
                content=content[:2000],
                metadata={"step_count": len(clean_steps)},
                confidence=0.95,
            )
        )
        return item

    def record_failure_note(
        self,
        *,
        goal: str,
        app_process: str,
        reason: str,
        failed_action: str | None = None,
    ) -> MemoryItem | None:
        """Record a concise failure note when a run gets stuck so future runs avoid the same dead-end."""
        if not goal.strip() or not reason.strip():
            return None
        proc = (app_process or "").strip().lower()
        detail = f"Avoid repeating: {failed_action} failed ({reason[:180]})." if failed_action else f"Stalled: {reason[:200]}"
        item, _err = self.upsert(
            MemoryUpsertRequest(
                category="failure_note",
                app_process=proc,
                title=f"Dead-end for: {goal.strip()[:96]}",
                content=detail,
                confidence=0.8,
            )
        )
        return item

    # ------------------------------------------------------------------
    # Deterministic One-Voice Routines (v1.2.0)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_routine(row: tuple[Any, ...]) -> Routine:
        try:
            triggers = json.loads(row[2]) if row[2] else []
            if not isinstance(triggers, list):
                triggers = []
        except Exception:
            triggers = []
        steps: list[RoutineStep] = []
        try:
            raw_steps = json.loads(row[3]) if row[3] else []
            if isinstance(raw_steps, list):
                for s in raw_steps:
                    try:
                        steps.append(RoutineStep.model_validate(s))
                    except Exception:
                        continue
        except Exception:
            steps = []
        parameters: list[RoutineParameter] = []
        if len(row) > 9 and row[9]:
            try:
                raw_params = json.loads(row[9])
                if isinstance(raw_params, list):
                    for p in raw_params:
                        try:
                            parameters.append(RoutineParameter.model_validate(p))
                        except Exception:
                            continue
            except Exception:
                parameters = []
        source_val = str(row[10]) if len(row) > 10 and row[10] else "manual"
        if source_val not in ("manual", "agent", "user_demo"):
            source_val = "manual"
        icon_val = str(row[4] or "zap")
        if icon_val not in ("paint", "browser", "scan", "layout", "settings", "zap"):
            icon_val = "zap"
        return Routine(
            id=str(row[0]),
            name=str(row[1]),
            trigger_phrases=[str(t) for t in triggers if str(t).strip()],
            steps=steps,
            parameters=parameters,
            source=source_val,  # type: ignore[arg-type]
            icon=icon_val,  # type: ignore[arg-type]
            run_count=int(row[5] or 0),
            last_run_utc=str(row[6]) if row[6] else None,
            created_utc=str(row[7]),
            updated_utc=str(row[8]),
        )

    def upsert_routine(self, req: RoutineUpsertRequest) -> tuple[Routine | None, str | None]:
        """Validate (including Zero-Secret Gate) and persist a deterministic or parameterized routine."""
        secret_hit = detect_secret_reason(req.name) or detect_secret_reason(" ".join(req.trigger_phrases))
        if not secret_hit:
            for p in req.parameters:
                secret_hit = detect_secret_reason(f"{p.name} {p.description} {p.default_value}")
                if secret_hit:
                    break
        if not secret_hit:
            for st in req.steps:
                blob = f"{st.label} {st.fallback_goal or ''} {json.dumps(st.args, ensure_ascii=False)}"
                secret_hit = detect_secret_reason(blob)
                if secret_hit:
                    break
        if secret_hit:
            return None, f"Rejected routine containing sensitive secret ({secret_hit})."

        clean_name = req.name.strip()
        clean_triggers = [t.strip() for t in req.trigger_phrases if t and t.strip()]
        if clean_name.lower() not in {t.lower() for t in clean_triggers}:
            clean_triggers.insert(0, clean_name)
        now = datetime.now(timezone.utc).isoformat()
        steps_json = json.dumps([s.model_dump() for s in req.steps], ensure_ascii=False)
        params_json = json.dumps([p.model_dump() for p in req.parameters], ensure_ascii=False)
        triggers_json = json.dumps(clean_triggers, ensure_ascii=False)
        triggers_text = " ".join(clean_triggers)

        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    existing = None
                    if req.id:
                        existing = conn.execute(
                            "SELECT id, created_utc, run_count, last_run_utc FROM routines WHERE id = ?",
                            (req.id,),
                        ).fetchone()
                    if existing is None:
                        existing = conn.execute(
                            "SELECT id, created_utc, run_count, last_run_utc FROM routines WHERE lower(name) = lower(?)",
                            (clean_name,),
                        ).fetchone()

                    if existing:
                        rid = str(existing[0])
                        conn.execute(
                            """
                            UPDATE routines
                            SET name = ?, trigger_phrases_json = ?, steps_json = ?, parameters_json = ?,
                                source = ?, icon = ?, updated_utc = ?
                            WHERE id = ?
                            """,
                            (clean_name, triggers_json, steps_json, params_json, req.source, req.icon, now, rid),
                        )
                        conn.execute("DELETE FROM routines_fts WHERE routine_id = ?", (rid,))
                    else:
                        rid = f"rtn_{uuid.uuid4().hex[:12]}"
                        conn.execute(
                            """
                            INSERT INTO routines (
                                id, name, trigger_phrases_json, steps_json, icon, run_count, last_run_utc,
                                created_utc, updated_utc, parameters_json, source
                            )
                            VALUES (?, ?, ?, ?, ?, 0, NULL, ?, ?, ?, ?)
                            """,
                            (rid, clean_name, triggers_json, steps_json, req.icon, now, now, params_json, req.source),
                        )
                    conn.execute(
                        "INSERT INTO routines_fts (routine_id, name, triggers) VALUES (?, ?, ?)",
                        (rid, clean_name, triggers_text),
                    )
                    row = conn.execute(
                        """
                        SELECT id, name, trigger_phrases_json, steps_json, icon, run_count, last_run_utc,
                               created_utc, updated_utc, parameters_json, source
                        FROM routines WHERE id = ?
                        """,
                        (rid,),
                    ).fetchone()
                    conn.execute("COMMIT;")
                    return (self._row_to_routine(row) if row else None), None
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

    def patch_routine_step(self, routine_id: str, step_index: int, new_step: RoutineStep) -> Routine | None:
        """Self-heal a single step inside a saved routine after a verified fallback recovery.

        Parameters
        ----------
        routine_id:
            Target routine ID.
        step_index:
            Zero-based step index inside ``routine.steps``.
        new_step:
            Validated replacement ``RoutineStep``.

        Returns
        -------
        Routine | None
            Updated routine, or ``None`` if not found or rejected by Zero-Secret Gate.
        """
        blob = f"{new_step.label} {new_step.fallback_goal or ''} {json.dumps(new_step.args, ensure_ascii=False)}"
        if detect_secret_reason(blob):
            return None
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    row = conn.execute(
                        """
                        SELECT id, name, trigger_phrases_json, steps_json, icon, run_count, last_run_utc,
                               created_utc, updated_utc, parameters_json, source
                        FROM routines WHERE id = ?
                        """,
                        (routine_id,),
                    ).fetchone()
                    if not row:
                        conn.execute("ROLLBACK;")
                        return None
                    routine = self._row_to_routine(row)
                    if not (0 <= step_index < len(routine.steps)):
                        conn.execute("ROLLBACK;")
                        return None
                    updated_steps = list(routine.steps)
                    updated_steps[step_index] = new_step
                    steps_json = json.dumps([s.model_dump() for s in updated_steps], ensure_ascii=False)
                    conn.execute(
                        "UPDATE routines SET steps_json = ?, updated_utc = ? WHERE id = ?",
                        (steps_json, now, routine_id),
                    )
                    new_row = conn.execute(
                        """
                        SELECT id, name, trigger_phrases_json, steps_json, icon, run_count, last_run_utc,
                               created_utc, updated_utc, parameters_json, source
                        FROM routines WHERE id = ?
                        """,
                        (routine_id,),
                    ).fetchone()
                    conn.execute("COMMIT;")
                    return self._row_to_routine(new_row) if new_row else None
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

    def list_routines(self, *, limit: int = 50) -> list[Routine]:
        """List all persisted deterministic routines ordered by popularity and recency."""
        cap = max(1, min(100, int(limit)))
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT id, name, trigger_phrases_json, steps_json, icon, run_count, last_run_utc,
                           created_utc, updated_utc, parameters_json, source
                    FROM routines
                    ORDER BY run_count DESC, updated_utc DESC
                    LIMIT ?
                    """,
                    (cap,),
                ).fetchall()
        return [self._row_to_routine(r) for r in rows]

    def get_routine(self, id_or_name: str) -> Routine | None:
        """Fetch a routine by exact ID or case-insensitive name."""
        needle = (id_or_name or "").strip()
        if not needle:
            return None
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT id, name, trigger_phrases_json, steps_json, icon, run_count, last_run_utc,
                           created_utc, updated_utc, parameters_json, source
                    FROM routines
                    WHERE id = ? OR lower(name) = lower(?)
                    LIMIT 1
                    """,
                    (needle, needle),
                ).fetchone()
        return self._row_to_routine(row) if row else None

    def find_routine_by_trigger(self, query: str) -> Routine | None:
        """Find the best matching routine by exact name, trigger phrase, or FTS5 match."""
        direct = self.get_routine(query)
        if direct is not None:
            return direct
        low = (query or "").strip().lower()
        if not low:
            return None
        for r in self.list_routines(limit=50):
            if low == r.name.lower() or any(low == t.lower() or t.lower() in low or low in t.lower() for t in r.trigger_phrases):
                return r
        fts_q = _sanitize_fts_query(query)
        if not fts_q:
            return None
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT r.id, r.name, r.trigger_phrases_json, r.steps_json, r.icon, r.run_count, r.last_run_utc,
                           r.created_utc, r.updated_utc, r.parameters_json, r.source
                    FROM routines_fts f
                    JOIN routines r ON r.id = f.routine_id
                    WHERE routines_fts MATCH ?
                    ORDER BY bm25(routines_fts) ASC
                    LIMIT 1
                    """,
                    (fts_q,),
                ).fetchone()
        return self._row_to_routine(row) if row else None

    def record_routine_run(self, routine_id: str) -> None:
        """Increment run count and timestamp after a routine finishes."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE routines SET run_count = run_count + 1, last_run_utc = ? WHERE id = ?",
                    (now, routine_id),
                )

    def delete_routine(self, id_or_name: str) -> bool:
        """Delete a routine by ID or case-insensitive name."""
        needle = (id_or_name or "").strip()
        if not needle:
            return False
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    row = conn.execute(
                        "SELECT id FROM routines WHERE id = ? OR lower(name) = lower(?) LIMIT 1",
                        (needle, needle),
                    ).fetchone()
                    if not row:
                        conn.execute("ROLLBACK;")
                        return False
                    rid = str(row[0])
                    conn.execute("DELETE FROM routines WHERE id = ?", (rid,))
                    conn.execute("DELETE FROM routines_fts WHERE routine_id = ?", (rid,))
                    conn.execute("COMMIT;")
                    return True
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

    # ------------------------------------------------------------------
    # Experiential Error Lessons (v1.3.0)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_error_lesson(row: tuple[Any, ...]) -> ErrorLesson:
        conf = float(row[15]) if len(row) > 15 and row[15] is not None else 0.65
        pinned = bool(int(row[16])) if len(row) > 16 and row[16] is not None else False
        src_val = str(row[17]) if len(row) > 17 and row[17] else "tool_error"
        if src_val not in ("tool_error", "verifier", "trace_miner", "user_correction"):
            src_val = "tool_error"
        last_ver = str(row[18]) if len(row) > 18 and row[18] else None
        return ErrorLesson(
            id=str(row[0]),
            signature=str(row[1]),
            app_process=str(row[2] or ""),
            domain=str(row[3] or ""),
            tool_name=str(row[4] or ""),
            error_pattern=str(row[5]),
            avoid_rule=str(row[6]),
            resolution=str(row[7] or ""),
            occurrence_count=int(row[8] or 1),
            prevented_count=int(row[9] or 0),
            severity=row[10],  # type: ignore[arg-type]
            status=row[11],  # type: ignore[arg-type]
            confidence=round(max(0.1, min(1.0, conf)), 3),
            pinned=pinned,
            source=src_val,  # type: ignore[arg-type]
            last_verified_utc=last_ver,
            created_utc=str(row[12]),
            updated_utc=str(row[13]),
            last_seen_utc=str(row[14]),
        )

    @staticmethod
    def _compute_severity(occurrence_count: int) -> ErrorSeverity:
        if occurrence_count >= 3:
            return "high"
        if occurrence_count == 2:
            return "medium"
        return "low"

    @staticmethod
    def _make_lesson_signature(tool_name: str, app_process: str, domain: str, error_pattern: str, explicit: str | None) -> str:
        if explicit and explicit.strip():
            return re.sub(r"[^a-z0-9._:-]+", "_", explicit.strip().lower())[:160]
        scope = re.sub(r"[^a-z0-9._-]+", "", (domain or app_process or "global").strip().lower())[:40]
        tool = re.sub(r"[^a-z0-9._-]+", "", (tool_name or "general").strip().lower())[:32]
        slug = re.sub(r"[^a-z0-9]+", "_", (error_pattern or "error").strip().lower()).strip("_")[:64] or "error"
        return f"{tool}:{scope}:{slug}"[:160]

    def record_error_lesson(
        self,
        req: ErrorLessonUpsertRequest,
    ) -> tuple[ErrorLesson | None, str | None]:
        """Insert or escalate a deduplicated error lesson, rejecting any secret content.

        Parameters
        ----------
        req:
            Validated error lesson request.

        Returns
        -------
        tuple[ErrorLesson | None, str | None]
            ``(ErrorLesson, None)`` on success, or ``(None, "rejected_secret:<reason>")`` if blocked.
        """
        blob = f"{req.error_pattern}\n{req.avoid_rule}\n{req.resolution}"
        secret_hit = detect_secret_reason(blob)
        if secret_hit:
            return None, f"rejected_secret:{secret_hit}"

        now = datetime.now(timezone.utc).isoformat()
        proc = req.app_process.strip().lower()
        dom = req.domain.strip().lower()
        tool = req.tool_name.strip().lower()
        sig = self._make_lesson_signature(tool, proc, dom, req.error_pattern, req.signature)

        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    existing = conn.execute(
                        "SELECT id, occurrence_count, resolution, status, created_utc, confidence, pinned, source FROM error_lessons WHERE signature = ?",
                        (sig,),
                    ).fetchone()
                    if existing:
                        lid = str(existing[0])
                        occ = int(existing[1] or 1) + 1
                        prev_res = str(existing[2] or "")
                        new_res = req.resolution.strip() or prev_res
                        sev = self._compute_severity(occ)
                        status: ErrorLessonStatus = "resolved" if new_res else "active"
                        prev_conf = float(existing[5] if existing[5] is not None else 0.65)
                        new_conf = min(1.0, max(prev_conf, req.confidence) + 0.08)
                        new_pinned = 1 if (bool(existing[6]) or req.pinned) else 0
                        new_source = req.source if req.source == "user_correction" else str(existing[7] or req.source)
                        conn.execute(
                            """
                            UPDATE error_lessons
                            SET app_process=?, domain=?, tool_name=?, error_pattern=?, avoid_rule=?,
                                resolution=?, occurrence_count=?, severity=?, status=?, confidence=?,
                                pinned=?, source=?, updated_utc=?, last_seen_utc=?
                            WHERE id=?
                            """,
                            (
                                proc,
                                dom,
                                tool,
                                req.error_pattern.strip(),
                                req.avoid_rule.strip(),
                                new_res,
                                occ,
                                sev,
                                status,
                                round(new_conf, 3),
                                new_pinned,
                                new_source,
                                now,
                                now,
                                lid,
                            ),
                        )
                        conn.execute("DELETE FROM error_lessons_fts WHERE lesson_id = ?", (lid,))
                    else:
                        lid = f"les_{uuid.uuid4().hex[:10]}"
                        new_res = req.resolution.strip()
                        sev = "high" if req.source == "user_correction" else self._compute_severity(1)
                        status = "resolved" if new_res else "active"
                        init_conf = 0.92 if req.source == "user_correction" else float(req.confidence)
                        conn.execute(
                            """
                            INSERT INTO error_lessons
                            (id, signature, app_process, domain, tool_name, error_pattern, avoid_rule,
                             resolution, occurrence_count, prevented_count, severity, status, created_utc,
                             updated_utc, last_seen_utc, confidence, pinned, source, last_verified_utc)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                            """,
                            (
                                lid,
                                sig,
                                proc,
                                dom,
                                tool,
                                req.error_pattern.strip(),
                                req.avoid_rule.strip(),
                                new_res,
                                sev,
                                status,
                                now,
                                now,
                                now,
                                round(max(0.1, min(1.0, init_conf)), 3),
                                1 if req.pinned else 0,
                                req.source,
                            ),
                        )
                    conn.execute(
                        """
                        INSERT INTO error_lessons_fts
                        (lesson_id, app_process, domain, tool_name, error_pattern, avoid_rule, resolution)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (lid, proc, dom, tool, req.error_pattern.strip(), req.avoid_rule.strip(), new_res),
                    )
                    row = conn.execute(
                        """
                        SELECT id, signature, app_process, domain, tool_name, error_pattern, avoid_rule,
                               resolution, occurrence_count, prevented_count, severity, status,
                               created_utc, updated_utc, last_seen_utc, confidence, pinned, source, last_verified_utc
                        FROM error_lessons WHERE id = ?
                        """,
                        (lid,),
                    ).fetchone()
                    conn.execute("COMMIT;")
                    return (self._row_to_error_lesson(row) if row else None), None
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

    def record_error_lesson_prevented(
        self,
        *,
        app_process: str = "",
        domain: str = "",
        tool_name: str = "",
    ) -> int:
        """Promote confidence and increment ``prevented_count`` on active lessons after a verified success.

        Unpinned active lessons that reach 5+ clean prevented runs are automatically marked
        ``resolved`` while preserving their rule text for auditability.
        """
        proc = (app_process or "").strip().lower()
        dom = (domain or "").strip().lower()
        tool = (tool_name or "").strip().lower()
        if not (proc or dom or tool):
            return 0
        clauses: list[str] = []
        params: list[Any] = []
        if proc:
            clauses.append("app_process = ?")
            params.append(proc)
        if dom:
            clauses.append("domain = ?")
            params.append(dom)
        if tool:
            clauses.append("tool_name = ?")
            params.append(tool)
        now = datetime.now(timezone.utc).isoformat()
        updated = 0
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    rows = conn.execute(
                        f"""
                        SELECT id, prevented_count, confidence, pinned, status
                        FROM error_lessons
                        WHERE status = 'active' AND ({' OR '.join(clauses)})
                        ORDER BY pinned DESC, occurrence_count DESC
                        LIMIT 6
                        """,
                        params,
                    ).fetchall()
                    for lid, prev_cnt, conf, pinned_flag, cur_status in rows:
                        next_prev = int(prev_cnt or 0) + 1
                        next_conf = round(min(1.0, float(conf if conf is not None else 0.65) + 0.05), 3)
                        next_status = "resolved" if (not bool(pinned_flag) and next_prev >= 5) else str(cur_status)
                        conn.execute(
                            """
                            UPDATE error_lessons
                            SET prevented_count = ?, confidence = ?, status = ?, last_verified_utc = ?, updated_utc = ?
                            WHERE id = ?
                            """,
                            (next_prev, next_conf, next_status, now, now, str(lid)),
                        )
                        updated += 1
                    conn.execute("COMMIT;")
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise
        return updated

    def update_error_lesson(
        self,
        lesson_id: str,
        *,
        pinned: bool | None = None,
        status: ErrorLessonStatus | None = None,
        avoid_rule: str | None = None,
        resolution: str | None = None,
    ) -> ErrorLesson | None:
        """Update pin/status/rule fields of an existing error lesson from the Dashboard."""
        lid = (lesson_id or "").strip()
        if not lid:
            return None
        for txt in (avoid_rule, resolution):
            if txt and detect_secret_reason(txt):
                raise ValueError("Rejected secret in error lesson update.")
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    row = conn.execute(
                        """
                        SELECT id, signature, app_process, domain, tool_name, error_pattern, avoid_rule,
                               resolution, occurrence_count, prevented_count, severity, status,
                               created_utc, updated_utc, last_seen_utc, confidence, pinned, source, last_verified_utc
                        FROM error_lessons WHERE id = ?
                        """,
                        (lid,),
                    ).fetchone()
                    if not row:
                        conn.execute("ROLLBACK;")
                        return None
                    cur = self._row_to_error_lesson(row)
                    new_pinned = cur.pinned if pinned is None else bool(pinned)
                    new_status = cur.status if status is None else status
                    new_avoid = cur.avoid_rule if avoid_rule is None else avoid_rule.strip()[:400]
                    new_res = cur.resolution if resolution is None else resolution.strip()[:400]
                    conn.execute(
                        """
                        UPDATE error_lessons
                        SET pinned = ?, status = ?, avoid_rule = ?, resolution = ?, updated_utc = ?
                        WHERE id = ?
                        """,
                        (1 if new_pinned else 0, new_status, new_avoid, new_res, now, lid),
                    )
                    conn.execute("DELETE FROM error_lessons_fts WHERE lesson_id = ?", (lid,))
                    conn.execute(
                        """
                        INSERT INTO error_lessons_fts
                        (lesson_id, app_process, domain, tool_name, error_pattern, avoid_rule, resolution)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (lid, cur.app_process, cur.domain, cur.tool_name, cur.error_pattern, new_avoid, new_res),
                    )
                    updated_row = conn.execute(
                        """
                        SELECT id, signature, app_process, domain, tool_name, error_pattern, avoid_rule,
                               resolution, occurrence_count, prevented_count, severity, status,
                               created_utc, updated_utc, last_seen_utc, confidence, pinned, source, last_verified_utc
                        FROM error_lessons WHERE id = ?
                        """,
                        (lid,),
                    ).fetchone()
                    conn.execute("COMMIT;")
                    return self._row_to_error_lesson(updated_row) if updated_row else None
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

    def decay_stale_error_lessons(self, *, stale_days: int = 21) -> int:
        """Gently decay confidence on old unpinned error lessons so outdated noise fades."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(stale_days)))).isoformat()
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    """
                    UPDATE error_lessons
                    SET confidence = MAX(0.2, ROUND(confidence * 0.85, 3)), updated_utc = ?
                    WHERE pinned = 0 AND last_seen_utc < ? AND confidence > 0.25
                    """,
                    (now, cutoff),
                )
                return int(cur.rowcount or 0)

    def resolve_error_lesson(
        self,
        signature_or_query: str,
        *,
        app_process: str = "",
        resolution: str = "",
    ) -> int:
        """Attach a verified resolution to matching active error lessons."""
        res_text = resolution.strip()[:400]
        if not res_text or detect_secret_reason(res_text):
            return 0
        needle = (signature_or_query or "").strip().lower()
        proc = (app_process or "").strip().lower()
        now = datetime.now(timezone.utc).isoformat()
        updated = 0
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    if needle:
                        rows = conn.execute(
                            """
                            SELECT id, app_process, domain, tool_name, error_pattern, avoid_rule
                            FROM error_lessons
                            WHERE status = 'active' AND (
                                signature = ? OR id = ? OR lower(tool_name) = ?
                                OR (lower(error_pattern) LIKE ? AND (? = '' OR app_process = ?))
                            )
                            LIMIT 5
                            """,
                            (needle, needle, needle, f"%{needle[:48]}%", proc, proc),
                        ).fetchall()
                    elif proc:
                        rows = conn.execute(
                            """
                            SELECT id, app_process, domain, tool_name, error_pattern, avoid_rule
                            FROM error_lessons
                            WHERE status = 'active' AND app_process = ?
                            ORDER BY updated_utc DESC
                            LIMIT 3
                            """,
                            (proc,),
                        ).fetchall()
                    else:
                        rows = []
                    for r in rows:
                        lid = str(r[0])
                        conn.execute(
                            "UPDATE error_lessons SET resolution=?, status='resolved', updated_utc=? WHERE id=?",
                            (res_text, now, lid),
                        )
                        conn.execute("DELETE FROM error_lessons_fts WHERE lesson_id = ?", (lid,))
                        conn.execute(
                            """
                            INSERT INTO error_lessons_fts
                            (lesson_id, app_process, domain, tool_name, error_pattern, avoid_rule, resolution)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (lid, str(r[1]), str(r[2]), str(r[3]), str(r[4]), str(r[5]), res_text),
                        )
                        updated += 1
                    conn.execute("COMMIT;")
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise
        return updated

    def list_error_lessons(
        self,
        *,
        app_process: str | None = None,
        domain: str | None = None,
        limit: int = 50,
    ) -> list[ErrorLesson]:
        """List stored error lessons ordered by severity, recurrence, and recency."""
        lim = max(1, min(200, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if app_process:
            clauses.append("app_process = ?")
            params.append(app_process.strip().lower())
        if domain:
            clauses.append("domain = ?")
            params.append(domain.strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(lim)
        sql = f"""
            SELECT id, signature, app_process, domain, tool_name, error_pattern, avoid_rule,
                   resolution, occurrence_count, prevented_count, severity, status,
                   created_utc, updated_utc, last_seen_utc, confidence, pinned, source, last_verified_utc
            FROM error_lessons
            {where}
            ORDER BY pinned DESC,
                     CASE severity WHEN 'high' THEN 3 WHEN 'medium' THEN 2 ELSE 1 END DESC,
                     confidence DESC, occurrence_count DESC, updated_utc DESC
            LIMIT ?
        """
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        return [self._row_to_error_lesson(r) for r in rows]

    def search_error_lessons(
        self,
        query: str,
        *,
        app_process: str | None = None,
        domain: str | None = None,
        tool_name: str | None = None,
        limit: int = 5,
    ) -> list[ErrorLesson]:
        """Search error lessons prioritizing exact process/domain/tool match, severity, and FTS5 relevance."""
        lim = max(1, min(30, int(limit)))
        proc = (app_process or "").strip().lower()
        dom = (domain or "").strip().lower()
        tool = (tool_name or "").strip().lower()
        fts_q = _sanitize_fts_query(query)
        results: list[ErrorLesson] = []
        seen: set[str] = set()

        with self._lock:
            with self._connect() as conn:
                # 1. Exact tool/process/domain scoped lessons
                if proc or dom or tool:
                    scope_clauses: list[str] = []
                    scope_params: list[Any] = []
                    if tool:
                        scope_clauses.append("tool_name = ?")
                        scope_params.append(tool)
                    if proc:
                        scope_clauses.append("app_process = ?")
                        scope_params.append(proc)
                    if dom:
                        scope_clauses.append("domain = ?")
                        scope_params.append(dom)
                    scope_sql = f"""
                        SELECT id, signature, app_process, domain, tool_name, error_pattern, avoid_rule,
                               resolution, occurrence_count, prevented_count, severity, status,
                               created_utc, updated_utc, last_seen_utc, confidence, pinned, source, last_verified_utc
                        FROM error_lessons
                        WHERE {' OR '.join(scope_clauses)}
                        ORDER BY pinned DESC,
                                 CASE severity WHEN 'high' THEN 3 WHEN 'medium' THEN 2 ELSE 1 END DESC,
                                 confidence DESC, occurrence_count DESC, last_seen_utc DESC
                        LIMIT ?
                    """
                    scope_params.append(lim)
                    for r in conn.execute(scope_sql, scope_params).fetchall():
                        les = self._row_to_error_lesson(r)
                        if les.id not in seen:
                            seen.add(les.id)
                            results.append(les)

                # 2. FTS5 search
                if fts_q and len(results) < lim:
                    rows = conn.execute(
                        """
                        SELECT l.id, l.signature, l.app_process, l.domain, l.tool_name, l.error_pattern, l.avoid_rule,
                               l.resolution, l.occurrence_count, l.prevented_count, l.severity, l.status,
                               l.created_utc, l.updated_utc, l.last_seen_utc, l.confidence, l.pinned, l.source, l.last_verified_utc
                        FROM error_lessons_fts f
                        JOIN error_lessons l ON l.id = f.lesson_id
                        WHERE error_lessons_fts MATCH ?
                        ORDER BY l.pinned DESC, bm25(error_lessons_fts) ASC, l.confidence DESC, l.occurrence_count DESC
                        LIMIT ?
                        """,
                        (fts_q, lim * 2),
                    ).fetchall()
                    for r in rows:
                        les = self._row_to_error_lesson(r)
                        if les.id not in seen:
                            seen.add(les.id)
                            results.append(les)
                        if len(results) >= lim:
                            break
        return results[:lim]

    def delete_error_lesson(self, lesson_id_or_sig: str) -> bool:
        """Delete an error lesson by ID or signature."""
        needle = (lesson_id_or_sig or "").strip()
        if not needle:
            return False
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    row = conn.execute(
                        "SELECT id FROM error_lessons WHERE id = ? OR signature = ?",
                        (needle, needle.lower()),
                    ).fetchone()
                    if not row:
                        conn.execute("ROLLBACK;")
                        return False
                    lid = str(row[0])
                    conn.execute("DELETE FROM error_lessons WHERE id = ?", (lid,))
                    conn.execute("DELETE FROM error_lessons_fts WHERE lesson_id = ?", (lid,))
                    conn.execute("COMMIT;")
                    return True
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

    # ------------------------------------------------------------------
    # Verified Playbooks (v1.3.0)
    # ------------------------------------------------------------------

    @staticmethod
    def _bayesian_confidence(success_count: int, fail_count: int) -> float:
        return round((max(0, success_count) + 1.0) / (max(0, success_count) + max(0, fail_count) + 2.0), 3)

    @staticmethod
    def _row_to_playbook(row: tuple[Any, ...]) -> Playbook:
        try:
            triggers = json.loads(row[4]) if row[4] else []
            if not isinstance(triggers, list):
                triggers = []
        except Exception:
            triggers = []
        steps: list[PlaybookStep] = []
        try:
            raw_steps = json.loads(row[7]) if row[7] else []
            if isinstance(raw_steps, list):
                for s in raw_steps:
                    try:
                        steps.append(PlaybookStep.model_validate(s))
                    except Exception:
                        continue
        except Exception:
            steps = []
        return Playbook(
            id=str(row[0]),
            canonical_key=str(row[1]),
            name=str(row[2]),
            goal_pattern=str(row[3]),
            trigger_phrases=[str(t) for t in triggers if str(t).strip()],
            app_process=str(row[5] or ""),
            domain=str(row[6] or ""),
            steps=steps,
            verification_summary=str(row[8] or ""),
            deterministic_ready=bool(row[9]),
            success_count=int(row[10] or 0),
            fail_count=int(row[11] or 0),
            consecutive_failures=int(row[12] or 0),
            confidence=float(row[13] or 0.67),
            auto_compiled=bool(row[14]),
            created_utc=str(row[15]),
            updated_utc=str(row[16]),
            last_run_utc=str(row[17]) if row[17] else None,
        )

    @staticmethod
    def _make_playbook_key(app_process: str, domain: str, goal_pattern: str, explicit: str | None) -> str:
        if explicit and explicit.strip():
            return re.sub(r"[^a-z0-9._:-]+", "_", explicit.strip().lower())[:160]
        scope = re.sub(r"[^a-z0-9._-]+", "", (domain or app_process or "global").strip().lower())[:40]
        slug = re.sub(r"[^a-z0-9]+", "_", goal_pattern.strip().lower()).strip("_")[:72] or "process"
        return f"pb:{scope}:{slug}"[:160]

    def upsert_playbook(self, req: PlaybookUpsertRequest) -> tuple[Playbook | None, str | None]:
        """Validate (Zero-Secret Gate) and persist or reinforce a verified Playbook."""
        blob = (
            f"{req.name}\n{req.goal_pattern}\n{req.verification_summary}\n"
            f"{' '.join(req.trigger_phrases)}\n"
            + "\n".join(json.dumps(s.model_dump(), ensure_ascii=False) for s in req.steps)
        )
        secret_hit = detect_secret_reason(blob)
        if secret_hit:
            return None, f"rejected_secret:{secret_hit}"

        now = datetime.now(timezone.utc).isoformat()
        proc = req.app_process.strip().lower()
        dom = req.domain.strip().lower()
        ckey = self._make_playbook_key(proc, dom, req.goal_pattern, req.canonical_key)
        clean_triggers = [t.strip() for t in req.trigger_phrases if t and t.strip()]
        if req.name.strip().lower() not in {t.lower() for t in clean_triggers}:
            clean_triggers.insert(0, req.name.strip())
        steps_json = json.dumps([s.model_dump() for s in req.steps], ensure_ascii=False)
        triggers_json = json.dumps(clean_triggers, ensure_ascii=False)
        triggers_text = " ".join(clean_triggers)

        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    existing = conn.execute(
                        "SELECT id, success_count, fail_count, auto_compiled FROM playbooks WHERE canonical_key = ?",
                        (ckey,),
                    ).fetchone()
                    if existing:
                        pid = str(existing[0])
                        succ = int(existing[1] or 0) + 1
                        fail = int(existing[2] or 0)
                        conf = self._bayesian_confidence(succ, fail)
                        is_auto = bool(existing[3]) and req.auto_compiled
                        det_ready = 1 if req.deterministic_ready else 0
                        conn.execute(
                            """
                            UPDATE playbooks
                            SET name=?, goal_pattern=?, trigger_phrases_json=?, app_process=?, domain=?,
                                steps_json=?, verification_summary=?, deterministic_ready=?,
                                success_count=?, consecutive_failures=0, confidence=?, auto_compiled=?,
                                updated_utc=?, last_run_utc=?
                            WHERE id=?
                            """,
                            (
                                req.name.strip(),
                                req.goal_pattern.strip(),
                                triggers_json,
                                proc,
                                dom,
                                steps_json,
                                req.verification_summary.strip(),
                                det_ready,
                                succ,
                                conf,
                                1 if is_auto else 0,
                                now,
                                now,
                                pid,
                            ),
                        )
                        conn.execute("DELETE FROM playbooks_fts WHERE playbook_id = ?", (pid,))
                    else:
                        pid = f"pb_{uuid.uuid4().hex[:10]}"
                        init_succ = 1
                        conf = self._bayesian_confidence(init_succ, 0) if req.auto_compiled else 0.85
                        conn.execute(
                            """
                            INSERT INTO playbooks
                            (id, canonical_key, name, goal_pattern, trigger_phrases_json, app_process, domain,
                             steps_json, verification_summary, deterministic_ready, success_count, fail_count,
                             consecutive_failures, confidence, auto_compiled, created_utc, updated_utc, last_run_utc)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?)
                            """,
                            (
                                pid,
                                ckey,
                                req.name.strip(),
                                req.goal_pattern.strip(),
                                triggers_json,
                                proc,
                                dom,
                                steps_json,
                                req.verification_summary.strip(),
                                1 if req.deterministic_ready else 0,
                                init_succ,
                                conf,
                                1 if req.auto_compiled else 0,
                                now,
                                now,
                                now,
                            ),
                        )
                    conn.execute(
                        """
                        INSERT INTO playbooks_fts (playbook_id, app_process, domain, name, goal_pattern, triggers)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (pid, proc, dom, req.name.strip(), req.goal_pattern.strip(), triggers_text),
                    )
                    row = conn.execute(
                        """
                        SELECT id, canonical_key, name, goal_pattern, trigger_phrases_json, app_process, domain,
                               steps_json, verification_summary, deterministic_ready, success_count, fail_count,
                               consecutive_failures, confidence, auto_compiled, created_utc, updated_utc, last_run_utc
                        FROM playbooks WHERE id = ?
                        """,
                        (pid,),
                    ).fetchone()
                    conn.execute("COMMIT;")
                    return (self._row_to_playbook(row) if row else None), None
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

    def record_playbook_outcome(
        self,
        playbook_id: str,
        *,
        succeeded: bool,
        updated_steps: list[PlaybookStep] | None = None,
    ) -> Playbook | None:
        """Update playbook success/fail counts, Bayesian confidence, and auto-demote on repeated failure."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    row = conn.execute(
                        "SELECT success_count, fail_count, consecutive_failures, deterministic_ready FROM playbooks WHERE id = ?",
                        (playbook_id,),
                    ).fetchone()
                    if not row:
                        conn.execute("ROLLBACK;")
                        return None
                    succ = int(row[0] or 0)
                    fail = int(row[1] or 0)
                    consec = int(row[2] or 0)
                    det = int(row[3] or 0)
                    if succeeded:
                        succ += 1
                        consec = 0
                    else:
                        fail += 1
                        consec += 1
                        if consec >= 2:
                            det = 0
                    conf = self._bayesian_confidence(succ, fail)
                    if updated_steps is not None:
                        steps_json = json.dumps([s.model_dump() for s in updated_steps], ensure_ascii=False)
                        conn.execute(
                            """
                            UPDATE playbooks
                            SET success_count=?, fail_count=?, consecutive_failures=?, deterministic_ready=?,
                                confidence=?, steps_json=?, updated_utc=?, last_run_utc=?
                            WHERE id=?
                            """,
                            (succ, fail, consec, det, conf, steps_json, now, now, playbook_id),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE playbooks
                            SET success_count=?, fail_count=?, consecutive_failures=?, deterministic_ready=?,
                                confidence=?, updated_utc=?, last_run_utc=?
                            WHERE id=?
                            """,
                            (succ, fail, consec, det, conf, now, now, playbook_id),
                        )
                    full = conn.execute(
                        """
                        SELECT id, canonical_key, name, goal_pattern, trigger_phrases_json, app_process, domain,
                               steps_json, verification_summary, deterministic_ready, success_count, fail_count,
                               consecutive_failures, confidence, auto_compiled, created_utc, updated_utc, last_run_utc
                        FROM playbooks WHERE id = ?
                        """,
                        (playbook_id,),
                    ).fetchone()
                    conn.execute("COMMIT;")
                    return self._row_to_playbook(full) if full else None
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

    def get_playbook(self, id_or_key: str) -> Playbook | None:
        """Fetch a playbook by ID, canonical key, or case-insensitive name."""
        needle = (id_or_key or "").strip()
        if not needle:
            return None
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT id, canonical_key, name, goal_pattern, trigger_phrases_json, app_process, domain,
                           steps_json, verification_summary, deterministic_ready, success_count, fail_count,
                           consecutive_failures, confidence, auto_compiled, created_utc, updated_utc, last_run_utc
                    FROM playbooks
                    WHERE id = ? OR canonical_key = ? OR lower(name) = lower(?)
                    LIMIT 1
                    """,
                    (needle, needle.lower(), needle),
                ).fetchone()
        return self._row_to_playbook(row) if row else None

    def list_playbooks(
        self,
        *,
        app_process: str | None = None,
        domain: str | None = None,
        limit: int = 50,
    ) -> list[Playbook]:
        """List stored verified playbooks ordered by confidence, successes, and recency."""
        lim = max(1, min(200, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if app_process:
            clauses.append("app_process = ?")
            params.append(app_process.strip().lower())
        if domain:
            clauses.append("domain = ?")
            params.append(domain.strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(lim)
        sql = f"""
            SELECT id, canonical_key, name, goal_pattern, trigger_phrases_json, app_process, domain,
                   steps_json, verification_summary, deterministic_ready, success_count, fail_count,
                   consecutive_failures, confidence, auto_compiled, created_utc, updated_utc, last_run_utc
            FROM playbooks
            {where}
            ORDER BY confidence DESC, success_count DESC, updated_utc DESC
            LIMIT ?
        """
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        return [self._row_to_playbook(r) for r in rows]

    def search_playbooks(
        self,
        query: str,
        *,
        app_process: str | None = None,
        domain: str | None = None,
        limit: int = 5,
    ) -> list[Playbook]:
        """Search verified playbooks via FTS5 BM25 + optional process/domain affinity."""
        lim = max(1, min(30, int(limit)))
        proc = (app_process or "").strip().lower()
        dom = (domain or "").strip().lower()
        fts_q = _sanitize_fts_query(query)
        results: list[Playbook] = []
        seen: set[str] = set()

        with self._lock:
            with self._connect() as conn:
                if fts_q:
                    extra: list[str] = []
                    params: list[Any] = [fts_q]
                    if proc:
                        extra.append("(p.app_process = '' OR p.app_process = ?)")
                        params.append(proc)
                    if dom:
                        extra.append("(p.domain = '' OR p.domain = ?)")
                        params.append(dom)
                    where_extra = f"AND {' AND '.join(extra)}" if extra else ""
                    params.append(lim * 2)
                    rows = conn.execute(
                        f"""
                        SELECT p.id, p.canonical_key, p.name, p.goal_pattern, p.trigger_phrases_json,
                               p.app_process, p.domain, p.steps_json, p.verification_summary,
                               p.deterministic_ready, p.success_count, p.fail_count,
                               p.consecutive_failures, p.confidence, p.auto_compiled,
                               p.created_utc, p.updated_utc, p.last_run_utc
                        FROM playbooks_fts f
                        JOIN playbooks p ON p.id = f.playbook_id
                        WHERE playbooks_fts MATCH ?
                        {where_extra}
                        ORDER BY bm25(playbooks_fts) ASC, p.confidence DESC, p.success_count DESC
                        LIMIT ?
                        """,
                        params,
                    ).fetchall()
                    for r in rows:
                        pb = self._row_to_playbook(r)
                        if pb.id not in seen:
                            seen.add(pb.id)
                            results.append(pb)
                        if len(results) >= lim:
                            break
                if (proc or dom) and len(results) < lim:
                    rows = conn.execute(
                        """
                        SELECT id, canonical_key, name, goal_pattern, trigger_phrases_json, app_process, domain,
                               steps_json, verification_summary, deterministic_ready, success_count, fail_count,
                               consecutive_failures, confidence, auto_compiled, created_utc, updated_utc, last_run_utc
                        FROM playbooks
                        WHERE (app_process != '' AND app_process = ?) OR (domain != '' AND domain = ?)
                        ORDER BY confidence DESC, success_count DESC, updated_utc DESC
                        LIMIT ?
                        """,
                        (proc, dom, lim),
                    ).fetchall()
                    for r in rows:
                        pb = self._row_to_playbook(r)
                        if pb.id not in seen:
                            seen.add(pb.id)
                            results.append(pb)
                        if len(results) >= lim:
                            break
        return results[:lim]

    def find_replayable_playbook(
        self,
        goal: str,
        *,
        app_process: str = "",
        domain: str = "",
    ) -> Playbook | None:
        """Return a deterministic playbook eligible for instant replay, or None.

        Graduation Gate (prevents brittle one-off replay):
        - `deterministic_ready == True`
        - `consecutive_failures == 0`
        - `confidence >= 0.75`
        - `success_count >= 2` OR explicitly saved by user (`auto_compiled == False`)
        - Exact normalized goal/trigger match OR high token overlap (`>= 0.75`)
        """
        low_goal = (goal or "").strip().lower()
        if not low_goal:
            return None
        goal_tokens = set(re.findall(r"[a-z0-9]{2,32}", low_goal))
        candidates = self.search_playbooks(goal, app_process=app_process or None, domain=domain or None, limit=8)
        for pb in candidates:
            if not pb.deterministic_ready or pb.consecutive_failures > 0 or pb.confidence < 0.75:
                continue
            if pb.auto_compiled and pb.success_count < 2:
                continue
            if not any(s.deterministic_step is not None for s in pb.steps):
                continue
            if low_goal == pb.goal_pattern.lower() or low_goal == pb.name.lower():
                return pb
            if any(low_goal == t.lower() for t in pb.trigger_phrases):
                return pb
            pb_tokens = set(re.findall(r"[a-z0-9]{2,32}", pb.goal_pattern.lower()))
            if goal_tokens and pb_tokens:
                overlap = len(goal_tokens & pb_tokens) / float(max(len(goal_tokens), len(pb_tokens)))
                if overlap >= 0.75:
                    return pb
        return None

    def delete_playbook(self, id_or_key: str) -> bool:
        """Delete a playbook by ID, canonical key, or name."""
        needle = (id_or_key or "").strip()
        if not needle:
            return False
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    row = conn.execute(
                        "SELECT id FROM playbooks WHERE id = ? OR canonical_key = ? OR lower(name) = lower(?)",
                        (needle, needle.lower(), needle),
                    ).fetchone()
                    if not row:
                        conn.execute("ROLLBACK;")
                        return False
                    pid = str(row[0])
                    conn.execute("DELETE FROM playbooks WHERE id = ?", (pid,))
                    conn.execute("DELETE FROM playbooks_fts WHERE playbook_id = ?", (pid,))
                    conn.execute("COMMIT;")
                    return True
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

    def promote_playbook_to_routine(
        self,
        playbook_id: str,
        *,
        name: str | None = None,
        trigger_phrases: list[str] | None = None,
    ) -> tuple[Routine | None, str | None]:
        """Convert a verified playbook into a runnable Deterministic One-Voice Routine."""
        pb = self.get_playbook(playbook_id)
        if pb is None:
            return None, "Playbook not found."
        r_steps: list[RoutineStep] = []
        for ps in pb.steps:
            if ps.deterministic_step is not None:
                r_steps.append(ps.deterministic_step)
            elif ps.fallback_goal:
                r_steps.append(
                    RoutineStep(
                        kind="computer_use_step",
                        args={"goal": ps.fallback_goal, "max_steps": 6},
                        label=ps.label or ps.tool_or_action,
                    )
                )
        if not r_steps:
            return None, "Playbook has no replayable steps."
        return self.upsert_routine(
            RoutineUpsertRequest(
                name=(name or pb.name)[:80],
                trigger_phrases=trigger_phrases if trigger_phrases is not None else pb.trigger_phrases,
                steps=r_steps[:20],
                icon="zap",
            )
        )

    # ------------------------------------------------------------------
    # Persistent Learned App Bindings (v1.10.0)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_app_binding(row: tuple[Any, ...]) -> AppBinding:
        """Hydrate a SQLite `app_bindings` row into a validated `AppBinding` model."""
        try:
            aliases = json.loads(row[2]) if row[2] else []
            if not isinstance(aliases, list):
                aliases = []
        except Exception:
            aliases = []
        try:
            launch_args = json.loads(row[5]) if row[5] else []
            if not isinstance(launch_args, list):
                launch_args = []
        except Exception:
            launch_args = []
        return AppBinding(
            id=str(row[0]),
            canonical_name=str(row[1]),
            aliases=[str(a) for a in aliases if str(a).strip()],
            launch_kind=row[3],  # type: ignore[arg-type]
            launch_target=str(row[4]),
            launch_args=[str(a) for a in launch_args if str(a).strip()],
            working_dir=str(row[6] or ""),
            process_name=str(row[7] or ""),
            exe_path=str(row[8] or ""),
            aumid=str(row[9] or ""),
            window_class=str(row[10] or ""),
            window_title_hint=str(row[11] or ""),
            source=row[12] if row[12] in ("demonstration", "manual", "discovered") else "demonstration",  # type: ignore[arg-type]
            use_count=int(row[13] or 0),
            created_utc=str(row[14]),
            updated_utc=str(row[15]),
            last_used_utc=str(row[16]) if row[16] else None,
        )

    def upsert_app_binding(self, req: AppBindingUpsertRequest) -> tuple[AppBinding | None, str | None]:
        """Persist or update a learned App Binding with exclusive alias ownership and Zero-Secret Gate.

        Strategy
        --------
        - Rejects any secret-like text before writing to SQLite.
        - Deduplicates by explicit ``id``, exact launch identity
          ``(launch_kind, launch_target, launch_args, window_title_hint)``, or case-insensitive
          ``canonical_name``.
        - Enforces exclusive alias ownership: any normalized alias claimed by this binding is
          atomically removed from other bindings so remapping (e.g. moving ``"antigravity"``
          from an IDE to a 2.0 app) never leaves ambiguous duplicate aliases behind.

        Parameters
        ----------
        req:
            Validated ``AppBindingUpsertRequest`` payload.

        Returns
        -------
        tuple[AppBinding | None, str | None]
            ``(AppBinding, None)`` on success, or ``(None, "rejected_secret:<reason>")`` if blocked.
        """
        blob = "\n".join(
            [
                req.canonical_name,
                " ".join(req.aliases),
                req.launch_target,
                " ".join(req.launch_args),
                req.working_dir,
                req.window_title_hint,
            ]
        )
        secret_hit = detect_secret_reason(blob)
        if secret_hit:
            return None, f"rejected_secret:{secret_hit}"

        clean_name = req.canonical_name.strip()
        raw_aliases = [a.strip() for a in req.aliases if a and a.strip()]
        if not raw_aliases:
            raw_aliases = [clean_name]

        # Deduplicate requested aliases by normalized key while preserving display casing
        requested_aliases: list[str] = []
        requested_norm_keys: set[str] = set()
        for al in raw_aliases:
            nk = normalize_app_alias_key(al)
            if not nk or nk in requested_norm_keys:
                continue
            requested_norm_keys.add(nk)
            requested_aliases.append(al[:80])
            if len(requested_aliases) >= 12:
                break
        if not requested_aliases:
            requested_aliases = [clean_name[:80]]
            requested_norm_keys = {normalize_app_alias_key(clean_name)}

        now = datetime.now(timezone.utc).isoformat()
        proc = req.process_name.strip().lower()
        exe_norm = req.exe_path.strip()
        aumid_clean = req.aumid.strip()
        win_cls = req.window_class.strip()
        title_hint = req.window_title_hint.strip()
        args_json = json.dumps(req.launch_args, ensure_ascii=False)
        args_cmp = json.dumps([a.lower() for a in req.launch_args], ensure_ascii=False)

        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    existing_rows = conn.execute(
                        """
                        SELECT id, canonical_name, aliases_json, launch_kind, launch_target,
                               launch_args_json, working_dir, process_name, exe_path, aumid,
                               window_class, window_title_hint, source, use_count,
                               created_utc, updated_utc, last_used_utc
                        FROM app_bindings
                        """
                    ).fetchall()
                    existing_bindings = [self._row_to_app_binding(r) for r in existing_rows]

                    target_binding: AppBinding | None = None
                    if req.id:
                        target_binding = next((b for b in existing_bindings if b.id == req.id), None)
                    if target_binding is None:
                        target_binding = next(
                            (
                                b
                                for b in existing_bindings
                                if b.launch_kind == req.launch_kind
                                and b.launch_target.lower() == req.launch_target.lower()
                                and json.dumps([a.lower() for a in b.launch_args], ensure_ascii=False) == args_cmp
                                and b.window_title_hint.lower() == title_hint.lower()
                            ),
                            None,
                        )
                    if target_binding is None:
                        target_binding = next(
                            (b for b in existing_bindings if b.canonical_name.lower() == clean_name.lower()),
                            None,
                        )

                    # Exclusive alias ownership: strip newly claimed aliases from all OTHER bindings
                    for other in existing_bindings:
                        if target_binding is not None and other.id == target_binding.id:
                            continue
                        kept = [a for a in other.aliases if normalize_app_alias_key(a) not in requested_norm_keys]
                        if len(kept) != len(other.aliases):
                            other_aliases_json = json.dumps(kept, ensure_ascii=False)
                            conn.execute(
                                "UPDATE app_bindings SET aliases_json = ?, updated_utc = ? WHERE id = ?",
                                (other_aliases_json, now, other.id),
                            )
                            conn.execute("DELETE FROM app_bindings_fts WHERE binding_id = ?", (other.id,))
                            conn.execute(
                                """
                                INSERT INTO app_bindings_fts (binding_id, canonical_name, aliases, process_name, window_title_hint)
                                VALUES (?, ?, ?, ?, ?)
                                """,
                                (other.id, other.canonical_name, " ".join(kept), other.process_name, other.window_title_hint),
                            )

                    final_aliases = list(requested_aliases)
                    if target_binding is not None and not req.replace_aliases:
                        seen_final = set(requested_norm_keys)
                        for prev_al in target_binding.aliases:
                            nk = normalize_app_alias_key(prev_al)
                            if nk and nk not in seen_final and len(final_aliases) < 12:
                                seen_final.add(nk)
                                final_aliases.append(prev_al)

                    aliases_json = json.dumps(final_aliases, ensure_ascii=False)
                    aliases_text = " ".join(final_aliases)

                    if target_binding is not None:
                        bid = target_binding.id
                        conn.execute(
                            """
                            UPDATE app_bindings
                            SET canonical_name=?, aliases_json=?, launch_kind=?, launch_target=?,
                                launch_args_json=?, working_dir=?, process_name=?, exe_path=?,
                                aumid=?, window_class=?, window_title_hint=?, source=?, updated_utc=?
                            WHERE id=?
                            """,
                            (
                                clean_name,
                                aliases_json,
                                req.launch_kind,
                                req.launch_target,
                                args_json,
                                req.working_dir.strip(),
                                proc,
                                exe_norm,
                                aumid_clean,
                                win_cls,
                                title_hint,
                                req.source,
                                now,
                                bid,
                            ),
                        )
                        conn.execute("DELETE FROM app_bindings_fts WHERE binding_id = ?", (bid,))
                    else:
                        bid = f"appb_{uuid.uuid4().hex[:10]}"
                        conn.execute(
                            """
                            INSERT INTO app_bindings
                            (id, canonical_name, aliases_json, launch_kind, launch_target,
                             launch_args_json, working_dir, process_name, exe_path, aumid,
                             window_class, window_title_hint, source, use_count,
                             created_utc, updated_utc, last_used_utc)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, NULL)
                            """,
                            (
                                bid,
                                clean_name,
                                aliases_json,
                                req.launch_kind,
                                req.launch_target,
                                args_json,
                                req.working_dir.strip(),
                                proc,
                                exe_norm,
                                aumid_clean,
                                win_cls,
                                title_hint,
                                req.source,
                                now,
                                now,
                            ),
                        )
                    conn.execute(
                        """
                        INSERT INTO app_bindings_fts (binding_id, canonical_name, aliases, process_name, window_title_hint)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (bid, clean_name, aliases_text, proc, title_hint),
                    )
                    row = conn.execute(
                        """
                        SELECT id, canonical_name, aliases_json, launch_kind, launch_target,
                               launch_args_json, working_dir, process_name, exe_path, aumid,
                               window_class, window_title_hint, source, use_count,
                               created_utc, updated_utc, last_used_utc
                        FROM app_bindings WHERE id = ?
                        """,
                        (bid,),
                    ).fetchone()
                    conn.execute("COMMIT;")
                    self._bindings_cache = None
                    self._stats_counters["writes_committed"] += 1
                    return (self._row_to_app_binding(row) if row else None), None
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

    def list_app_bindings(self, *, limit: int = 50) -> list[AppBinding]:
        """List all persisted App Bindings ordered by popularity and recency (cached in memory)."""
        cap = max(1, min(200, int(limit)))
        with self._lock:
            if self._bindings_cache is not None:
                self._stats_counters["bindings_cache_hits"] += 1
                return [b.model_copy(deep=True) for b in self._bindings_cache[:cap]]
            self._stats_counters["bindings_cache_misses"] += 1
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT id, canonical_name, aliases_json, launch_kind, launch_target,
                           launch_args_json, working_dir, process_name, exe_path, aumid,
                           window_class, window_title_hint, source, use_count,
                           created_utc, updated_utc, last_used_utc
                    FROM app_bindings
                    ORDER BY use_count DESC, updated_utc DESC
                    LIMIT 200
                    """
                ).fetchall()
            loaded = [self._row_to_app_binding(r) for r in rows]
            self._bindings_cache = loaded
            return [b.model_copy(deep=True) for b in loaded[:cap]]

    def resolve_app_binding(self, query: str) -> AppBinding | None:
        """Deterministically resolve a spoken app name to a learned `AppBinding`.

        Strategy
        --------
        1. Exact normalized match against any binding's ``aliases``.
        2. Exact normalized match against ``canonical_name``.
        Never fuzzily collapses distinct names (so ``"antigravity"`` and
        ``"antigravity ide"`` remain cleanly separated).
        """
        raw_low = (query or "").strip().lower()
        raw_aumid = raw_low.removeprefix("shell:appsfolder\\")
        q_norm = normalize_app_alias_key(query)
        if not q_norm and not raw_low:
            return None
        bindings = self.list_app_bindings(limit=200)
        if q_norm:
            for b in bindings:
                if any(normalize_app_alias_key(al) == q_norm for al in b.aliases):
                    return b
            for b in bindings:
                if normalize_app_alias_key(b.canonical_name) == q_norm:
                    return b
        if raw_low:
            for b in bindings:
                b_aumid = (b.aumid or "").strip().lower()
                b_target = (b.launch_target or "").strip().lower()
                if (b_aumid and b_aumid == raw_aumid) or (b_target and b_target in (raw_low, raw_aumid)):
                    return b
        return None

    def record_app_binding_use(self, binding_id: str) -> None:
        """Increment usage counter and last-used timestamp when a binding launches/focuses an app."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE app_bindings SET use_count = use_count + 1, last_used_utc = ? WHERE id = ?",
                    (now, binding_id),
                )
            self._bindings_cache = None

    def delete_app_binding(self, id_or_alias: str) -> bool:
        """Delete a learned App Binding by ID, canonical name, or exact alias."""
        needle = (id_or_alias or "").strip()
        if not needle:
            return False
        q_norm = normalize_app_alias_key(needle)
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    rows = conn.execute(
                        """
                        SELECT id, canonical_name, aliases_json, launch_kind, launch_target,
                               launch_args_json, working_dir, process_name, exe_path, aumid,
                               window_class, window_title_hint, source, use_count,
                               created_utc, updated_utc, last_used_utc
                        FROM app_bindings
                        """
                    ).fetchall()
                    target_id: str | None = None
                    for r in rows:
                        b = self._row_to_app_binding(r)
                        if (
                            b.id == needle
                            or b.canonical_name.lower() == needle.lower()
                            or (q_norm and any(normalize_app_alias_key(a) == q_norm for a in b.aliases))
                        ):
                            target_id = b.id
                            break
                    if target_id is None:
                        conn.execute("ROLLBACK;")
                        return False
                    conn.execute("DELETE FROM app_bindings WHERE id = ?", (target_id,))
                    conn.execute("DELETE FROM app_bindings_fts WHERE binding_id = ?", (target_id,))
                    conn.execute("COMMIT;")
                    self._bindings_cache = None
                    self._stats_counters["writes_committed"] += 1
                    return True
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

    # ------------------------------------------------------------------
    # Persisted Ground-Truth Installed Apps Map (v1.10.0)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_installed_app(row: tuple[Any, ...]) -> InstalledAppEntry:
        """Hydrate a SQLite ``installed_apps`` row into an ``InstalledAppEntry`` model."""
        try:
            launch_args = json.loads(row[6]) if row[6] else []
            if not isinstance(launch_args, list):
                launch_args = []
        except Exception:
            launch_args = []
        return InstalledAppEntry(
            id=str(row[0]),
            display_name=str(row[2]),
            norm_name=str(row[3]),
            launch_kind=row[4],  # type: ignore[arg-type]
            launch_target=str(row[5]),
            launch_args=[str(a) for a in launch_args if str(a).strip()],
            working_dir=str(row[7] or ""),
            exe_path=str(row[8] or ""),
            process_name=str(row[9] or ""),
            aumid=str(row[10] or ""),
            source=str(row[11] or "start_menu"),
            description=str(row[12] or ""),
            pinned=bool(int(row[13] or 0)),
            launch_count=int(row[14] or 0),
            last_seen_utc=str(row[15]),
            updated_utc=str(row[16]),
        )

    @staticmethod
    def _installed_app_identity_key(
        launch_kind: str,
        launch_target: str,
        launch_args: list[str],
        display_name: str,
    ) -> str:
        """Build a deterministic deduplication key for an installed application entry."""
        args_norm = " ".join(a.strip().lower() for a in launch_args if a and a.strip())
        target_norm = launch_target.strip().lower()
        name_norm = normalize_app_alias_key(display_name)
        return f"{launch_kind.lower()}|{target_norm}|{args_norm}|{name_norm}"[:360]

    def sync_installed_apps(self, apps: list[Any], *, prune_missing: bool = True) -> dict[str, int]:
        """Atomically synchronize discovered Windows installed apps into SQLite + FTS5.

        Preserves user ``pinned`` flags and ``launch_count`` statistics across rescans.
        Secret-like strings are skipped deterministically via the Zero-Secret Gate.

        Parameters
        ----------
        apps:
            Sequence of ``DiscoveredApp`` instances or compatible dicts.
        prune_missing:
            When True, unpinned entries absent from ``apps`` are pruned cleanly.

        Returns
        -------
        dict[str, int]
            Counts ``{"total", "added", "updated", "removed"}``.
        """
        now = datetime.now(timezone.utc).isoformat()
        prepared: list[tuple[str, str, str, str, str, str, str, str, str, str, str, str]] = []
        seen_keys: set[str] = set()

        for raw in apps:
            if hasattr(raw, "model_dump"):
                d = raw.model_dump()
            elif isinstance(raw, dict):
                d = raw
            else:
                continue
            display_name = str(d.get("display_name") or "").strip()[:140]
            launch_kind = str(d.get("launch_kind") or "executable").strip()
            launch_target = str(d.get("launch_target") or "").strip()[:1024]
            if not display_name or not launch_target or launch_kind not in ("executable", "shortcut", "aumid", "app_uri"):
                continue
            if any(ch in _BINDING_FORBIDDEN_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in launch_target):
                continue
            low_t = launch_target.lower()
            if any(low_t.startswith(bad) for bad in _BINDING_BLOCKED_SCHEMES):
                continue
            launch_args = [str(a).strip()[:512] for a in (d.get("launch_args") or []) if str(a).strip()][:10]
            working_dir = str(d.get("working_dir") or "").strip()[:512]
            exe_path = str(d.get("resolved_exe_path") or d.get("exe_path") or "").strip()[:1024]
            process_name = str(d.get("process_name") or "").strip().lower()[:128]
            aumid = str(d.get("aumid") or "").strip()[:256]
            source = str(d.get("source") or "start_menu").strip()[:48]
            description = str(d.get("description") or "").strip()[:240]
            if detect_secret_reason(f"{display_name} {launch_target} {description}"):
                continue
            norm_name = normalize_app_alias_key(display_name)
            if not norm_name:
                continue
            id_key = self._installed_app_identity_key(launch_kind, launch_target, launch_args, display_name)
            if id_key in seen_keys:
                continue
            seen_keys.add(id_key)
            prepared.append(
                (
                    id_key,
                    display_name,
                    norm_name,
                    launch_kind,
                    launch_target,
                    json.dumps(launch_args, ensure_ascii=False),
                    working_dir,
                    exe_path,
                    process_name,
                    aumid,
                    source,
                    description,
                )
            )

        added = 0
        updated = 0
        removed = 0
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    existing_rows = conn.execute(
                        "SELECT id, identity_key, pinned FROM installed_apps"
                    ).fetchall()
                    existing_by_key = {str(r[1]): (str(r[0]), int(r[2] or 0)) for r in existing_rows}

                    for item in prepared:
                        (
                            id_key,
                            display_name,
                            norm_name,
                            launch_kind,
                            launch_target,
                            args_json,
                            working_dir,
                            exe_path,
                            process_name,
                            aumid,
                            source,
                            description,
                        ) = item
                        prev = existing_by_key.get(id_key)
                        if prev is not None:
                            aid = prev[0]
                            conn.execute(
                                """
                                UPDATE installed_apps
                                SET display_name=?, norm_name=?, launch_kind=?, launch_target=?,
                                    launch_args_json=?, working_dir=?, exe_path=?, process_name=?,
                                    aumid=?, source=?, description=?, last_seen_utc=?, updated_utc=?
                                WHERE id=?
                                """,
                                (
                                    display_name,
                                    norm_name,
                                    launch_kind,
                                    launch_target,
                                    args_json,
                                    working_dir,
                                    exe_path,
                                    process_name,
                                    aumid,
                                    source,
                                    description,
                                    now,
                                    now,
                                    aid,
                                ),
                            )
                            conn.execute("DELETE FROM installed_apps_fts WHERE app_id = ?", (aid,))
                            updated += 1
                        else:
                            aid = f"iapp_{uuid.uuid4().hex[:10]}"
                            conn.execute(
                                """
                                INSERT INTO installed_apps (
                                    id, identity_key, display_name, norm_name, launch_kind, launch_target,
                                    launch_args_json, working_dir, exe_path, process_name, aumid, source,
                                    description, pinned, launch_count, last_seen_utc, updated_utc
                                )
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                                """,
                                (
                                    aid,
                                    id_key,
                                    display_name,
                                    norm_name,
                                    launch_kind,
                                    launch_target,
                                    args_json,
                                    working_dir,
                                    exe_path,
                                    process_name,
                                    aumid,
                                    source,
                                    description,
                                    now,
                                    now,
                                ),
                            )
                            added += 1
                        conn.execute(
                            """
                            INSERT INTO installed_apps_fts (app_id, display_name, norm_name, process_name, description)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (aid, display_name, norm_name, process_name, description),
                        )

                    if prune_missing and prepared:
                        for id_key, (aid, pinned_flag) in existing_by_key.items():
                            if id_key not in seen_keys and not pinned_flag:
                                conn.execute("DELETE FROM installed_apps WHERE id = ?", (aid,))
                                conn.execute("DELETE FROM installed_apps_fts WHERE app_id = ?", (aid,))
                                removed += 1

                    total = int(conn.execute("SELECT COUNT(*) FROM installed_apps").fetchone()[0] or 0)
                    conn.execute("COMMIT;")
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise
        return {"total": total, "added": added, "updated": updated, "removed": removed}

    def list_installed_apps(self, *, query: str = "", limit: int = 200) -> list[InstalledAppEntry]:
        """List persisted installed apps, optionally filtered via FTS5/substring query."""
        cap = max(1, min(500, int(limit)))
        q = (query or "").strip()
        with self._lock:
            with self._connect() as conn:
                if not q:
                    rows = conn.execute(
                        """
                        SELECT id, identity_key, display_name, norm_name, launch_kind, launch_target,
                               launch_args_json, working_dir, exe_path, process_name, aumid, source,
                               description, pinned, launch_count, last_seen_utc, updated_utc
                        FROM installed_apps
                        ORDER BY pinned DESC, launch_count DESC, display_name COLLATE NOCASE ASC
                        LIMIT ?
                        """,
                        (cap,),
                    ).fetchall()
                    return [self._row_to_installed_app(r) for r in rows]

                fts_q = _sanitize_fts_query(q)
                seen: set[str] = set()
                out: list[InstalledAppEntry] = []
                if fts_q:
                    rows = conn.execute(
                        """
                        SELECT a.id, a.identity_key, a.display_name, a.norm_name, a.launch_kind, a.launch_target,
                               a.launch_args_json, a.working_dir, a.exe_path, a.process_name, a.aumid, a.source,
                               a.description, a.pinned, a.launch_count, a.last_seen_utc, a.updated_utc
                        FROM installed_apps_fts f
                        JOIN installed_apps a ON a.id = f.app_id
                        WHERE installed_apps_fts MATCH ?
                        ORDER BY a.pinned DESC, bm25(installed_apps_fts) ASC, a.launch_count DESC
                        LIMIT ?
                        """,
                        (fts_q, cap),
                    ).fetchall()
                    for r in rows:
                        entry = self._row_to_installed_app(r)
                        if entry.id not in seen:
                            seen.add(entry.id)
                            out.append(entry)
                if len(out) < cap:
                    like = f"%{_escape_sql_like(q.lower())}%"
                    rows = conn.execute(
                        """
                        SELECT id, identity_key, display_name, norm_name, launch_kind, launch_target,
                               launch_args_json, working_dir, exe_path, process_name, aumid, source,
                               description, pinned, launch_count, last_seen_utc, updated_utc
                        FROM installed_apps
                        WHERE lower(display_name) LIKE ? ESCAPE '\\'
                           OR lower(process_name) LIKE ? ESCAPE '\\'
                           OR lower(norm_name) LIKE ? ESCAPE '\\'
                        ORDER BY pinned DESC, launch_count DESC, display_name COLLATE NOCASE ASC
                        LIMIT ?
                        """,
                        (like, like, like, cap),
                    ).fetchall()
                    for r in rows:
                        entry = self._row_to_installed_app(r)
                        if entry.id not in seen:
                            seen.add(entry.id)
                            out.append(entry)
                        if len(out) >= cap:
                            break
                return out[:cap]

    def search_installed_apps_db(self, query: str, *, limit: int = 8) -> list[tuple[int, InstalledAppEntry]]:
        """Score persisted SQLite ``installed_apps`` against ``query`` using ``app_catalog.score_app_query``."""
        from .app_catalog import score_app_query

        q = (query or "").strip()
        if not q:
            return []
        q_low = q.lower()
        q_aumid = q_low.removeprefix("shell:appsfolder\\")
        entries = self.list_installed_apps(limit=500)
        scored: list[tuple[int, InstalledAppEntry]] = []
        for entry in entries:
            e_aumid = (entry.aumid or "").strip().lower()
            e_target = (entry.launch_target or "").strip().lower()
            if (e_aumid and e_aumid == q_aumid) or (e_target and e_target in (q_low, q_aumid)):
                sc = 100
            else:
                exe_stem = Path(entry.exe_path).stem if entry.exe_path else entry.process_name.removesuffix(".exe")
                sc = score_app_query(
                    q,
                    entry.display_name,
                    exe_stem=exe_stem,
                    description=entry.description,
                )
            if sc > 0:
                if entry.pinned and sc >= 70:
                    sc = min(100, sc + 4)
                scored.append((sc, entry))
        scored.sort(key=lambda pair: (-pair[0], not pair[1].pinned, -pair[1].launch_count, len(pair[1].display_name)))
        return scored[: max(1, min(20, int(limit)))]

    def set_installed_app_pinned(self, app_id: str, pinned: bool) -> InstalledAppEntry | None:
        """Toggle ``pinned`` status on a persisted installed app so it stays prioritized in Live context."""
        aid = (app_id or "").strip()
        if not aid:
            return None
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE installed_apps SET pinned = ?, updated_utc = ? WHERE id = ?",
                    (1 if pinned else 0, now, aid),
                )
                row = conn.execute(
                    """
                    SELECT id, identity_key, display_name, norm_name, launch_kind, launch_target,
                           launch_args_json, working_dir, exe_path, process_name, aumid, source,
                           description, pinned, launch_count, last_seen_utc, updated_utc
                    FROM installed_apps WHERE id = ?
                    """,
                    (aid,),
                ).fetchone()
        return self._row_to_installed_app(row) if row else None

    def record_installed_app_launch(self, app_id: str) -> None:
        """Increment ``launch_count`` when a persisted installed app is launched."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE installed_apps SET launch_count = launch_count + 1, updated_utc = ? WHERE id = ?",
                    (now, app_id),
                )

    def build_installed_apps_directory(self, *, limit: int = 40, max_chars: int = 420) -> str:
        """Build a compact comma-separated ground-truth list of installed apps for Live context."""
        entries = self.list_installed_apps(limit=limit)
        if not entries:
            return ""
        names: list[str] = []
        seen: set[str] = set()
        used = 0
        for e in entries:
            clean = e.display_name.strip()
            low = clean.lower()
            if not clean or low in seen:
                continue
            seen.add(low)
            piece = f"{clean}*" if e.pinned else clean
            extra = len(piece) + (2 if names else 0)
            if used + extra > max_chars:
                break
            names.append(piece)
            used += extra
        return ", ".join(names)

    # ------------------------------------------------------------------
    # Unified Closed-Loop Execution Brief (v1.3.0 / v1.10.0)
    # ------------------------------------------------------------------

    def build_execution_brief(
        self,
        query: str,
        *,
        app_process: str | None = None,
        domain: str | None = None,
        max_chars: int = 1800,
    ) -> str:
        """Build a compact, prioritized context brief for Live, CU, Browser, and Routines.

        Ordering priority guarantees user-taught app mappings, standing preferences,
        error guardrails, and taught workflows always survive truncation:
        1. ``[LEARNED APP ALIASES]``
        2. ``[INSTALLED APPS MAP]`` (ground-truth synced apps on this PC)
        3. ``[USER PREFERENCES]`` (standing browser/speed/focus/custom preferences)
        4. ``[AVOID — LEARNED ERRORS]`` (pinned + high-confidence error lessons)
        5. ``[TAUGHT WORKFLOWS & PLAYBOOKS]`` (parameterized routines + verified playbooks)
        6. ``[APP CARD & MEMORY]``
        """
        cap = max(200, int(max_chars))
        sections: list[str] = []
        used = 0

        def _append_section(header: str, lines: list[str], budget: int) -> None:
            nonlocal used
            if not lines or budget <= len(header) + 4 or used + len(header) + 4 >= cap:
                return
            kept: list[str] = []
            sec_used = len(header) + 1
            for ln in lines:
                trimmed = ln if len(ln) <= 300 else ln[:297] + "..."
                if sec_used + len(trimmed) + 1 > budget or used + sec_used + len(trimmed) + 2 > cap:
                    break
                kept.append(trimmed)
                sec_used += len(trimmed) + 1
            if kept:
                block = header + "\n" + "\n".join(kept)
                sections.append(block)
                used += len(block) + 2

        bindings = self.list_app_bindings(limit=10)
        if bindings:
            ab_lines: list[str] = []
            for b in bindings:
                alias_str = ", ".join(f'"{a}"' for a in b.aliases[:4]) or f'"{b.canonical_name}"'
                detail = b.process_name or b.launch_kind
                hint = f" [{b.window_title_hint[:32]}]" if b.window_title_hint else ""
                ab_lines.append(f"- {alias_str} -> {b.canonical_name} ({detail}{hint})")
            _append_section("[LEARNED APP ALIASES]", ab_lines, min(420, cap))

        installed_dir = self.build_installed_apps_directory(limit=35, max_chars=min(340, max(120, cap // 4)))
        if installed_dir:
            _append_section(
                "[INSTALLED APPS MAP]",
                [f"- Verified installed apps (*=pinned): {installed_dir}"],
                min(380, cap - used),
            )

        prefs = self.get_preferences()
        pref_parts: list[str] = []
        if prefs.preferred_browser and prefs.preferred_browser != "default":
            pref_parts.append(f"browser={prefs.preferred_browser}")
        if prefs.action_speed != "balanced":
            pref_parts.append(f"speed={prefs.action_speed}")
        if prefs.keep_focus_mode != "automatic":
            pref_parts.append(f"focus={prefs.keep_focus_mode}")
        if pref_parts:
            _append_section("[USER PREFERENCES]", ["- " + ", ".join(pref_parts)], min(180, cap - used))

        lessons = self.search_error_lessons(query, app_process=app_process, domain=domain, limit=4)
        active_lessons = [les for les in lessons if les.status == "active" or les.pinned] or lessons[:2]
        if active_lessons:
            l_lines = []
            for les in active_lessons[:3]:
                scope = les.domain or les.app_process or les.tool_name or "general"
                pin_tag = "PIN " if les.pinned else ""
                fix = f" FIX: {les.resolution}" if les.resolution else ""
                l_lines.append(
                    f"- [{pin_tag}{les.severity.upper()} x{les.occurrence_count} c={les.confidence:.2f} {scope}] {les.avoid_rule}{fix}"
                )
            _append_section("[AVOID — LEARNED ERRORS]", l_lines, min(480, cap - used))

        workflow_lines: list[str] = []
        routines = self.list_routines(limit=6)
        for r in routines:
            p_txt = (
                " params={" + ",".join(p.name for p in r.parameters[:5]) + "}"
                if r.parameters
                else ""
            )
            triggers = f" triggers={r.trigger_phrases[:2]}" if r.trigger_phrases else ""
            step_preview = " -> ".join((s.label or s.kind)[:28] for s in r.steps[:5])
            tag = "TAUGHT" if r.source == "user_demo" else "ROUTINE"
            workflow_lines.append(f"- [{tag}:{r.name}{p_txt}{triggers}] {step_preview}")
        playbooks = self.search_playbooks(query, app_process=app_process, domain=domain, limit=2)
        for pb in playbooks:
            step_preview = " -> ".join((s.label or s.tool_or_action)[:34] for s in pb.steps[:6])
            tag = "REPLAY" if pb.deterministic_ready else "GUIDE"
            workflow_lines.append(f"- [{tag} conf={pb.confidence:.2f} ok={pb.success_count}] {pb.name}: {step_preview}")
        if workflow_lines:
            _append_section("[VERIFIED PROCESS / PLAYBOOK]", workflow_lines[:6], min(460, cap - used))

        mem_ctx = self.recall_for_prompt(query, app_process=app_process, limit=5, max_chars=max(140, cap - used - 32))
        if mem_ctx:
            _append_section("[APP CARD & MEMORY]", mem_ctx.splitlines(), max(140, cap - used))

        return "\n\n".join(sections)[:cap]
