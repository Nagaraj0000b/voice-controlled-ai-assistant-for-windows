"""Persistent local SQLite WAL + FTS5 Memory, Preferences & Procedural Experience store (v1.0.0).

Design & Security:
- Single local SQLite database (`%LOCALAPPDATA%\\GeminiLiveWindows\\memory.sqlite3`, WAL mode)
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

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field

from .bridge_auth import default_appdata_dir

MemoryCategory = Literal["user_preference", "workspace_fact", "app_card", "procedure", "failure_note"]
MemoryResetScope = Literal["all", "procedures", "app_cards", "facts"]
ActionSpeedPreset = Literal["deliberate", "balanced", "fast"]
KeepFocusMode = Literal["automatic", "always_pill", "yield_to_target"]
LanguageMode = Literal["auto", "locked"]
BrowserChoice = Literal["default", "edge", "chrome", "brave", "firefox"]


# ---------------------------------------------------------------------------
# Zero-Secret Gate (Rejects Credentials / Payment PANs Before Persistence)
# ---------------------------------------------------------------------------

_SECRET_REJECT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AIza[0-9A-Za-z\-_]{16,}"), "google_api_key"),
    (re.compile(r"\bsk-[A-Za-z0-9\-_]{16,}"), "openai_or_provider_key"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"), "github_token"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{16,}"), "slack_token"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{8,}"), "jwt_token"),
    (re.compile(r"-----BEGIN\s+[A-Z ]*PRIVATE KEY-----"), "private_key_block"),
    (
        re.compile(r"(?i)\b(?:password|passwd|pwd|api[_-]?key|client[_-]?secret|access[_-]?token)\s*[:=]\s*\S{4,}"),
        "credential_assignment",
    ),
)

_PAN_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")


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
    "open_url",
    "web_search",
    "browser_switch_tab",
    "browser_act",
    "click_ui_element",
    "uia_set_value",
    "keyboard_hotkey",
    "keyboard_type",
    "wait",
    "computer_use_step",
]


class RoutineStep(BaseModel):
    """Single validated step inside a Deterministic One-Voice Routine (zero arbitrary shell)."""

    model_config = ConfigDict(extra="forbid")

    kind: RoutineStepKind
    args: dict[str, Any] = Field(default_factory=dict)
    label: str = Field(default="", max_length=120)
    delay_ms: int = Field(default=150, ge=0, le=10000)
    optional: bool = False
    fallback_goal: str | None = Field(default=None, max_length=400)


class Routine(BaseModel):
    """Saved deterministic multi-step routine triggered by voice phrase or 1-click chip."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    trigger_phrases: list[str] = Field(default_factory=list)
    steps: list[RoutineStep] = Field(default_factory=list)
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
    icon: Literal["paint", "browser", "scan", "layout", "settings", "zap"] = "zap"


ErrorSeverity = Literal["low", "medium", "high"]
ErrorLessonStatus = Literal["active", "resolved"]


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


# ---------------------------------------------------------------------------
# Thread-Safe SQLite WAL + FTS5 MemoryStore
# ---------------------------------------------------------------------------


class MemoryStore:
    """Thread-safe local SQLite WAL + FTS5 store for preferences, App Cards, and verified procedures."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = db_path or (default_appdata_dir() / "memory.sqlite3")
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            with self._connect() as conn:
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
                    """
                )

    # ------------------------------------------------------------------
    # Preferences (Skydive Custom Instructions, Language, Speed, Focus)
    # ------------------------------------------------------------------

    def get_preferences(self) -> UserPreferences:
        """Load persisted preferences merged with defaults."""
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute("SELECT pref_key, value_json FROM preferences").fetchall()
        raw: dict[str, Any] = {}
        for k, v_json in rows:
            try:
                raw[str(k)] = json.loads(v_json)
            except Exception:
                continue
        return UserPreferences.model_validate(raw)

    def update_preferences(self, patch: dict[str, Any]) -> UserPreferences:
        """Validate and persist a partial or full preferences update (rejects secrets in custom_instructions)."""
        cur = self.get_preferences().model_dump()
        for k, v in patch.items():
            if k in cur and v is not None:
                cur[k] = v
        validated = UserPreferences.model_validate(cur)
        secret_hit = detect_secret_reason(validated.custom_instructions)
        if secret_hit:
            raise ValueError(f"Rejected custom instructions containing sensitive secret ({secret_hit}).")
        now = datetime.now(timezone.utc).isoformat()
        dumped = validated.model_dump()
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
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
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise
        return validated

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
                    for item in results:
                        conn.execute(
                            "UPDATE memory_items SET hit_count = hit_count + 1, last_used_utc = ? WHERE id = ?",
                            (now, item.id),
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
                        deleted = int(cur.rowcount or 0) + int(cur_el.rowcount or 0) + int(cur_pb.rowcount or 0)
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
                    return deleted
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

    def stats(self) -> dict[str, int]:
        """Return per-category memory, error lesson, and playbook counts for UI diagnostics."""
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute("SELECT category, COUNT(*) FROM memory_items GROUP BY category").fetchall()
                el_count = int(conn.execute("SELECT COUNT(*) FROM error_lessons").fetchone()[0] or 0)
                pb_count = int(conn.execute("SELECT COUNT(*) FROM playbooks").fetchone()[0] or 0)
        counts = {str(r[0]): int(r[1]) for r in rows}
        base_total = sum(counts.values())
        if el_count:
            counts["error_lesson"] = el_count
        if pb_count:
            counts["playbook"] = pb_count
        counts["total"] = base_total + el_count + pb_count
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
        """Build a compact, bounded memory context snippet for Live or Computer Use prompts."""
        items = self.search(query, app_process=app_process, limit=limit, touch_hits=True)
        # Also include top user preferences on session startup queries
        if not app_process and len(items) < limit:
            prefs = self.list_items(category="user_preference", limit=4)
            seen = {i.id for i in items}
            for p in prefs:
                if p.id not in seen:
                    items.append(p)
                    seen.add(p.id)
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
        icon_val = str(row[4] or "zap")
        if icon_val not in ("paint", "browser", "scan", "layout", "settings", "zap"):
            icon_val = "zap"
        return Routine(
            id=str(row[0]),
            name=str(row[1]),
            trigger_phrases=[str(t) for t in triggers if str(t).strip()],
            steps=steps,
            icon=icon_val,  # type: ignore[arg-type]
            run_count=int(row[5] or 0),
            last_run_utc=str(row[6]) if row[6] else None,
            created_utc=str(row[7]),
            updated_utc=str(row[8]),
        )

    def upsert_routine(self, req: RoutineUpsertRequest) -> tuple[Routine | None, str | None]:
        """Validate (including Zero-Secret Gate) and persist a deterministic routine."""
        secret_hit = detect_secret_reason(req.name) or detect_secret_reason(" ".join(req.trigger_phrases))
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
                            SET name = ?, trigger_phrases_json = ?, steps_json = ?, icon = ?, updated_utc = ?
                            WHERE id = ?
                            """,
                            (clean_name, triggers_json, steps_json, req.icon, now, rid),
                        )
                        conn.execute("DELETE FROM routines_fts WHERE routine_id = ?", (rid,))
                    else:
                        rid = f"rtn_{uuid.uuid4().hex[:12]}"
                        conn.execute(
                            """
                            INSERT INTO routines (id, name, trigger_phrases_json, steps_json, icon, run_count, last_run_utc, created_utc, updated_utc)
                            VALUES (?, ?, ?, ?, ?, 0, NULL, ?, ?)
                            """,
                            (rid, clean_name, triggers_json, steps_json, req.icon, now, now),
                        )
                    conn.execute(
                        "INSERT INTO routines_fts (routine_id, name, triggers) VALUES (?, ?, ?)",
                        (rid, clean_name, triggers_text),
                    )
                    row = conn.execute(
                        "SELECT id, name, trigger_phrases_json, steps_json, icon, run_count, last_run_utc, created_utc, updated_utc FROM routines WHERE id = ?",
                        (rid,),
                    ).fetchone()
                    conn.execute("COMMIT;")
                    return (self._row_to_routine(row) if row else None), None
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
                    SELECT id, name, trigger_phrases_json, steps_json, icon, run_count, last_run_utc, created_utc, updated_utc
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
                    SELECT id, name, trigger_phrases_json, steps_json, icon, run_count, last_run_utc, created_utc, updated_utc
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
                    SELECT r.id, r.name, r.trigger_phrases_json, r.steps_json, r.icon, r.run_count, r.last_run_utc, r.created_utc, r.updated_utc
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
            `(ErrorLesson, None)` on success, or `(None, "rejected_secret:<reason>")` if blocked.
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
                        "SELECT id, occurrence_count, resolution, status, created_utc FROM error_lessons WHERE signature = ?",
                        (sig,),
                    ).fetchone()
                    if existing:
                        lid = str(existing[0])
                        occ = int(existing[1] or 1) + 1
                        prev_res = str(existing[2] or "")
                        new_res = req.resolution.strip() or prev_res
                        sev = self._compute_severity(occ)
                        status: ErrorLessonStatus = "resolved" if new_res else "active"
                        conn.execute(
                            """
                            UPDATE error_lessons
                            SET app_process=?, domain=?, tool_name=?, error_pattern=?, avoid_rule=?,
                                resolution=?, occurrence_count=?, severity=?, status=?, updated_utc=?, last_seen_utc=?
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
                                now,
                                now,
                                lid,
                            ),
                        )
                        conn.execute("DELETE FROM error_lessons_fts WHERE lesson_id = ?", (lid,))
                    else:
                        lid = f"les_{uuid.uuid4().hex[:10]}"
                        new_res = req.resolution.strip()
                        sev = self._compute_severity(1)
                        status = "resolved" if new_res else "active"
                        conn.execute(
                            """
                            INSERT INTO error_lessons
                            (id, signature, app_process, domain, tool_name, error_pattern, avoid_rule,
                             resolution, occurrence_count, prevented_count, severity, status, created_utc, updated_utc, last_seen_utc)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?, ?, ?)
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
                               created_utc, updated_utc, last_seen_utc
                        FROM error_lessons WHERE id = ?
                        """,
                        (lid,),
                    ).fetchone()
                    conn.execute("COMMIT;")
                    return (self._row_to_error_lesson(row) if row else None), None
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise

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
                   created_utc, updated_utc, last_seen_utc
            FROM error_lessons
            {where}
            ORDER BY CASE severity WHEN 'high' THEN 3 WHEN 'medium' THEN 2 ELSE 1 END DESC,
                     occurrence_count DESC, updated_utc DESC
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
                               created_utc, updated_utc, last_seen_utc
                        FROM error_lessons
                        WHERE {' OR '.join(scope_clauses)}
                        ORDER BY CASE severity WHEN 'high' THEN 3 WHEN 'medium' THEN 2 ELSE 1 END DESC,
                                 occurrence_count DESC, last_seen_utc DESC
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
                               l.created_utc, l.updated_utc, l.last_seen_utc
                        FROM error_lessons_fts f
                        JOIN error_lessons l ON l.id = f.lesson_id
                        WHERE error_lessons_fts MATCH ?
                        ORDER BY bm25(error_lessons_fts) ASC, l.occurrence_count DESC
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
    # Unified Closed-Loop Execution Brief (v1.3.0)
    # ------------------------------------------------------------------

    def build_execution_brief(
        self,
        query: str,
        *,
        app_process: str | None = None,
        domain: str | None = None,
        max_chars: int = 1400,
    ) -> str:
        """Build a compact, prioritized 3-section context brief for Live, CU, and Agent Browser.

        Ordering priority guarantees critical safety/mistake-avoidance rules fit first:
        1. `[AVOID — LEARNED ERRORS]`
        2. `[VERIFIED PROCESS / PLAYBOOK]`
        3. `[APP CARD & MEMORY]`
        """
        cap = max(200, int(max_chars))
        sections: list[str] = []
        used = 0

        def _append_section(header: str, lines: list[str], budget: int) -> None:
            nonlocal used
            if not lines or used + len(header) + 4 >= cap:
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

        lessons = self.search_error_lessons(query, app_process=app_process, domain=domain, limit=3)
        if lessons:
            l_lines = []
            for les in lessons:
                scope = les.domain or les.app_process or les.tool_name or "general"
                fix = f" FIX: {les.resolution}" if les.resolution else ""
                l_lines.append(f"- [{les.severity.upper()} x{les.occurrence_count} {scope}] {les.avoid_rule}{fix}")
            _append_section("[AVOID — LEARNED ERRORS]", l_lines, min(550, cap))

        playbooks = self.search_playbooks(query, app_process=app_process, domain=domain, limit=2)
        if playbooks:
            pb_lines = []
            for pb in playbooks:
                step_preview = " -> ".join((s.label or s.tool_or_action)[:36] for s in pb.steps[:6])
                tag = "REPLAY" if pb.deterministic_ready else "GUIDE"
                pb_lines.append(f"- [{tag} conf={pb.confidence:.2f} ok={pb.success_count}] {pb.name}: {step_preview}")
            _append_section("[VERIFIED PROCESS / PLAYBOOK]", pb_lines, min(500, cap - used))

        mem_ctx = self.recall_for_prompt(query, app_process=app_process, limit=4, max_chars=max(120, cap - used - 32))
        if mem_ctx:
            _append_section("[APP CARD & MEMORY]", mem_ctx.splitlines(), max(120, cap - used))

        return "\n\n".join(sections)[:cap]
