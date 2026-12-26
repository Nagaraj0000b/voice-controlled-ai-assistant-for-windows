"""Unified, privacy-safe Session Debug Flight Recorder & Agent Bundle Formatter (v1.11.0).

Design & Security:
- Captures a single chronological timeline across backend, Computer Use, direct tools,
  WebSocket lifecycle, Gemini Live client, browser extension, hotkeys, privacy shield,
  and Electron watchdog events into a bounded in-memory ring buffer (`deque(maxlen=1500)`)
  plus rotating allowlisted JSONL storage (`backend/logs/session.jsonl`, or
  `session_fixture.jsonl` under pytest).
- Zero-Trust Validation: all externally submitted events (HTTP `/api/debug/events`) are
  strictly validated with Pydantic v2 (`ConfigDict(extra="forbid")`), bounded in batch size,
  recursion depth, key count, list length, and byte size.
- Secret & Privacy Hygiene: recursively scrubs API keys (`AIza...`, `sk-...`, `ghp_...`,
  `xox...`), bearer tokens, JWTs, PEM blocks, capability headers, credential handles,
  cookies, query strings, Luhn-valid payment PANs, base64 image payloads, and
  `PrivacyShield`-blocked URLs before persistence or export.
- Test Isolation: user debug bundles NEVER include `cu_fixture.jsonl` or records with
  `origin != "user"`.
- Agent-Ready Formatting: renders a compact, paste-ready Markdown (or JSON) report capped
  under ~120 KB so a debugging agent gets full session context, highlights, failed run
  diagnostics, `cu.jsonl` telemetry, `tool_errors.jsonl`, and `backend.log` tail in one paste.
"""

from __future__ import annotations

from collections import Counter, deque
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Literal
from urllib.parse import urlsplit, urlunsplit
import uuid

from pydantic import BaseModel, ConfigDict, Field

from .bridge_auth import default_appdata_dir
from .memory_store import detect_secret_reason
from .outcomes import scrub_sensitive_text
from .trace import BUILD_ID, LOG_DIR, LOG_FILE as CU_LOG_FILE

SESSION_LOG_FILE = LOG_DIR / "session.jsonl"
SESSION_FIXTURE_LOG_FILE = LOG_DIR / "session_fixture.jsonl"

MAX_MEMORY_EVENTS = 1500
MAX_FAILED_RUN_DETAILS = 12
MAX_LOG_BYTES = 5 * 1024 * 1024  # 5 MiB
MAX_LOG_BACKUPS = 4
RETENTION_SECONDS = 7 * 24 * 3600  # 7 days
MAX_BUNDLE_BYTES = 120_000
MAX_CLIENT_BATCH_EVENTS = 50
MAX_CLIENT_BODY_BYTES = 64 * 1024

_SENSITIVE_KEY_SUBSTRINGS: tuple[str, ...] = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "credential",
    "authorization",
    "cookie",
    "capability",
    "private_key",
    "image_base64",
    "base64_jpeg",
    "base64_png",
    "screenshot",
    "audio_b64",
    "pcm",
    "thought_signature",
    "thoughts",
    "raw_audio",
    "raw_image",
)

_SENSITIVE_EXACT_KEYS: frozenset[str] = frozenset(
    {"pan", "cvv", "cvc", "card", "otp", "passcode", "pin", "raw_image"}
)

_URL_KEY_NAMES: frozenset[str] = frozenset(
    {"url", "uri", "href", "target_url", "page_url", "origin_url"}
)

_HTTP_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_BASE64_DATA_URI_RE = re.compile(r"data:[a-z0-9/+.-]+;base64,[A-Za-z0-9+/=]{24,}", re.IGNORECASE)
_KEY_EXTRA_SCRUB_RE = re.compile(
    r"(?:\bsk-[A-Za-z0-9\-_]{16,}|\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|\bxox[baprs]-[A-Za-z0-9\-]{16,}|-----BEGIN\s+[A-Z ]*PRIVATE KEY-----[\s\S]*?-----END\s+[A-Z ]*PRIVATE KEY-----)"
)

SessionEventSource = Literal[
    "backend",
    "cu",
    "tool",
    "ws",
    "frontend",
    "live",
    "electron",
    "hotkey",
    "privacy",
    "browser_ext",
    "teach",
]
SessionEventLevel = Literal["debug", "info", "warn", "error"]
BundleFormat = Literal["markdown", "json"]


class ClientDebugEvent(BaseModel):
    """Zero-Trust validated telemetry event submitted by the frontend or Electron renderer."""

    model_config = ConfigDict(extra="forbid")

    source: SessionEventSource
    level: SessionEventLevel = "info"
    event: str = Field(min_length=1, max_length=80)
    ts_utc: str | None = Field(default=None, max_length=64)
    run_id: str | None = Field(default=None, max_length=80)
    request_id: str | None = Field(default=None, max_length=80)
    data: dict[str, Any] = Field(default_factory=dict)


class ClientDebugEventBatch(BaseModel):
    """Bounded batch of client-side debug events ingested via ``POST /api/debug/events``."""

    model_config = ConfigDict(extra="forbid")

    events: list[ClientDebugEvent] = Field(min_length=1, max_length=MAX_CLIENT_BATCH_EVENTS)


class LiveReportQuery(BaseModel):
    """Select only records correlated to the requesting Live session's tools."""

    model_config = ConfigDict(extra="forbid")
    request_ids: list[str] = Field(max_length=2000)
    started_at: datetime
    cutoff: datetime

    def validated_ids(self) -> set[str]:
        return {item for item in self.request_ids if 0 < len(item) <= 80}


def _strip_url_query_and_fragment(raw_url: str) -> str:
    """Strip userinfo credentials, query parameters, and URL fragments so secrets never enter logs."""
    try:
        parts = urlsplit(raw_url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return raw_url
        netloc = parts.netloc
        had_userinfo = False
        if "@" in netloc:
            netloc = "[redacted]@" + netloc.rsplit("@", 1)[1]
            had_userinfo = True
        has_secret_tail = bool(parts.query or parts.fragment)
        cleaned = urlunsplit((parts.scheme, netloc, parts.path, "", ""))
        if has_secret_tail:
            return f"{cleaned}?[redacted]"
        return cleaned if had_userinfo else cleaned
    except Exception:
        return "[REDACTED_URL]"


def is_sensitive_key(key: str) -> bool:
    """Return True when a dictionary field name may carry credentials, PII, or raw media bytes."""
    low = key.strip().lower()
    if not low:
        return False
    if low in _SENSITIVE_EXACT_KEYS:
        return True
    return any(sub in low for sub in _SENSITIVE_KEY_SUBSTRINGS)


def scrub_debug_string(
    text: str,
    *,
    key: str = "",
    extra_secrets: tuple[str, ...] = (),
    max_len: int = 400,
    blocked_url_checker: Callable[[str], bool] | None = None,
) -> tuple[str, int]:
    """Sanitize a string for safe export to an external debugging agent.

    Scrubs provider keys, bearer tokens, JWTs, PEM blocks, Luhn-valid payment PANs,
    data URIs, URL query strings/fragments, and optionally `PrivacyShield`-blocked URLs.

    Returns
    -------
    tuple[str, int]
        ``(sanitized_text, redactions_applied)``.
    """
    redactions = 0
    cleaned = str(text)

    if _BASE64_DATA_URI_RE.search(cleaned):
        cleaned = _BASE64_DATA_URI_RE.sub("[REDACTED_DATA_URI]", cleaned)
        redactions += 1

    # Strip query strings/fragments from embedded URLs and mask PrivacyShield-blocked hosts.
    def _url_repl(match: re.Match[str]) -> str:
        nonlocal redactions
        candidate = match.group(0)
        if blocked_url_checker is not None:
            try:
                if blocked_url_checker(candidate):
                    redactions += 1
                    return "[REDACTED_BLOCKED_URL]"
            except Exception:
                pass
        stripped = _strip_url_query_and_fragment(candidate)
        if stripped != candidate:
            redactions += 1
        return stripped

    if key.lower() in _URL_KEY_NAMES and _HTTP_URL_RE.match(cleaned.strip()):
        cleaned = _url_repl(_HTTP_URL_RE.match(cleaned.strip()))  # type: ignore[arg-type]
    elif "http://" in cleaned.lower() or "https://" in cleaned.lower():
        cleaned = _HTTP_URL_RE.sub(_url_repl, cleaned)

    if _KEY_EXTRA_SCRUB_RE.search(cleaned):
        cleaned = _KEY_EXTRA_SCRUB_RE.sub("[REDACTED_SECRET]", cleaned)
        redactions += 1

    if key.lower() not in {"request_id", "run_id", "session_id", "tab_id", "window_id", "confirm_id"} and detect_secret_reason(cleaned) == "payment_card_pan":
        cleaned = re.sub(r"(?<![A-Za-z0-9_])(?:\d[ -]?){13,19}(?![A-Za-z0-9_])", "[REDACTED_PAN]", cleaned)
        redactions += 1
    elif key.lower() not in {"request_id", "run_id", "session_id", "tab_id", "window_id", "confirm_id"} and detect_secret_reason(cleaned) is not None:
        cleaned_after = scrub_sensitive_text(cleaned, extra_secrets=extra_secrets, max_len=max_len)
        if cleaned_after != cleaned or detect_secret_reason(cleaned_after) is not None:
            redactions += 1
        if detect_secret_reason(cleaned_after) is not None:
            return "[REDACTED_SECRET]", redactions
        cleaned = cleaned_after
        return cleaned, redactions

    scrubbed = scrub_sensitive_text(cleaned, extra_secrets=extra_secrets, max_len=max_len)
    if "[REDACTED" in scrubbed and "[REDACTED" not in cleaned:
        redactions += 1
    return scrubbed, redactions


def sanitize_debug_value(
    value: Any,
    *,
    key: str = "",
    depth: int = 0,
    extra_secrets: tuple[str, ...] = (),
    blocked_url_checker: Callable[[str], bool] | None = None,
    max_str_len: int = 400,
) -> tuple[Any, int]:
    """Recursively sanitize, bound depth/cardinality, and redact sensitive fields from debug payloads.

    Parameters
    ----------
    value:
        Arbitrary JSON-like object to sanitize.
    key:
        Field name owning ``value`` (used for key-based redaction and URL stripping).
    depth:
        Current recursion depth; values deeper than 4 are collapsed to ``"[MAX_DEPTH]"``.
    extra_secrets:
        Optional literal secrets to mask explicitly.
    blocked_url_checker:
        Optional predicate returning True if a URL should be masked (e.g. ``PrivacyShield``).
    max_str_len:
        Maximum allowed string length after scrubbing.

    Returns
    -------
    tuple[Any, int]
        ``(sanitized_value, redactions_count)``.
    """
    if key and is_sensitive_key(key):
        return "[REDACTED]", 1

    if value is None or isinstance(value, (bool, int)):
        return value, 0

    if isinstance(value, float):
        return (value if math.isfinite(value) else None), 0

    if isinstance(value, str):
        return scrub_debug_string(
            value,
            key=key,
            extra_secrets=extra_secrets,
            max_len=max_str_len,
            blocked_url_checker=blocked_url_checker,
        )

    if depth >= 4:
        return "[MAX_DEPTH]", 1

    redactions = 0
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        items = list(value.items())
        for idx, (k, v) in enumerate(items):
            if idx >= 24:
                out["_truncated_keys"] = len(items) - 24
                break
            ks = str(k)[:64]
            if is_sensitive_key(ks):
                out[ks] = "[REDACTED]"
                redactions += 1
                continue
            sv, rc = sanitize_debug_value(
                v,
                key=ks,
                depth=depth + 1,
                extra_secrets=extra_secrets,
                blocked_url_checker=blocked_url_checker,
                max_str_len=max_str_len,
            )
            out[ks] = sv
            redactions += rc
        return out, redactions

    if isinstance(value, (list, tuple)):
        out_list: list[Any] = []
        seq = list(value)
        for item in seq[:16]:
            si, rc = sanitize_debug_value(
                item,
                key=key,
                depth=depth + 1,
                extra_secrets=extra_secrets,
                blocked_url_checker=blocked_url_checker,
                max_str_len=max_str_len,
            )
            out_list.append(si)
            redactions += rc
        if len(seq) > 16:
            out_list.append(f"[+{len(seq) - 16} more]")
        return out_list, redactions

    # Fallback for unexpected Python objects (enums, Paths, exceptions, etc.)
    return scrub_debug_string(
        str(value),
        key=key,
        extra_secrets=extra_secrets,
        max_len=max_str_len,
        blocked_url_checker=blocked_url_checker,
    )


class _SessionJsonlSink:
    """Thread-safe rotating JSONL sink (`5 MiB x 4`, 7-day retention, user-only Windows ACL)."""

    def __init__(self, log_file: Path) -> None:
        self._path = log_file
        self._lock = threading.Lock()
        self._acl_applied = False
        self.healthy = True
        self.last_error: str | None = None

    @property
    def path(self) -> Path:
        """Return the underlying JSONL file path."""
        return self._path

    def _apply_user_acl_once(self) -> None:
        if self._acl_applied or os.name != "nt":
            return
        self._acl_applied = True
        user = os.environ.get("USERNAME")
        if not user:
            return
        try:
            subprocess.run(
                [
                    "icacls",
                    str(self._path.parent),
                    "/inheritance:r",
                    "/grant:r",
                    f"{user}:(OI)(CI)F",
                ],
                capture_output=True,
                timeout=3,
                shell=False,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass

    def _prune_old_logs(self) -> None:
        cutoff = time.time() - RETENTION_SECONDS
        stem = self._path.name
        try:
            for item in self._path.parent.glob(f"{stem}*"):
                try:
                    if item.is_file() and item.stat().st_mtime < cutoff:
                        item.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            pass

    def _rotate_if_needed(self) -> None:
        stem = self._path.name
        try:
            if not self._path.exists() or self._path.stat().st_size < MAX_LOG_BYTES:
                return
            for idx in range(MAX_LOG_BACKUPS, 0, -1):
                src = self._path if idx == 1 else self._path.with_name(f"{stem}.{idx - 1}")
                dst = self._path.with_name(f"{stem}.{idx}")
                if src.exists():
                    os.replace(src, dst)
            self._prune_old_logs()
        except OSError as exc:
            self.healthy = False
            self.last_error = scrub_sensitive_text(str(exc), max_len=160)

    def write_record(self, record: dict[str, Any]) -> bool:
        """Append one JSONL record safely without throwing I/O exceptions to callers."""
        line = json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n"
        with self._lock:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                self._apply_user_acl_once()
                self._rotate_if_needed()
                with self._path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                self.healthy = True
                self.last_error = None
                return True
            except OSError as exc:
                self.healthy = False
                self.last_error = scrub_sensitive_text(str(exc), max_len=160)
                return False


def _default_backend_log_path() -> Path:
    """Return the Electron-managed rotating `backend.log` path for the current Windows user."""
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else (Path.home() / "AppData" / "Local")
    return base / "GeminiLiveWindows" / "logs" / "backend.log"


def _read_tail_lines(path: Path, *, max_bytes: int, max_lines: int) -> list[str]:
    """Read trailing UTF-8 lines with bounded O(max_bytes) seek-from-EOF I/O."""
    if not path.exists():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            truncated_head = False
            if size > max_bytes:
                fh.seek(size - max_bytes)
                truncated_head = True
            chunk = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return []
    lines = chunk.splitlines()
    if truncated_head and len(lines) > 1:
        lines = lines[1:]
    return lines[-max(1, int(max_lines)) :]


def _format_compact_kv(data: dict[str, Any]) -> str:
    """Format sanitized event data into concise `key=value` tokens for Markdown timelines."""
    parts: list[str] = []
    for k, v in data.items():
        if v is None or v == "" or v == {} or v == []:
            continue
        if isinstance(v, bool):
            parts.append(f"{k}={'true' if v else 'false'}")
        elif isinstance(v, (int, float)):
            parts.append(f"{k}={v}")
        elif isinstance(v, str):
            safe = v.replace("\n", " ").replace("\r", " ")
            parts.append(f'{k}="{safe[:160]}"' if " " in safe else f"{k}={safe[:160]}")
        else:
            rendered = json.dumps(v, ensure_ascii=True, separators=(",", ":"))
            if len(rendered) > 180:
                rendered = rendered[:177] + "..."
            parts.append(f"{k}={rendered}")
    return " ".join(parts)


def _format_timeline_line(ev: dict[str, Any]) -> str:
    """Render one recorded session event as a single compact diagnostic timeline line."""
    elapsed_s = float(ev.get("elapsed_ms") or 0.0) / 1000.0
    source = str(ev.get("source") or "backend")
    level = str(ev.get("level") or "info").upper()
    name = str(ev.get("event") or "event")
    refs: list[str] = []
    if ev.get("run_id"):
        refs.append(f"run={str(ev['run_id'])[:10]}")
    if ev.get("request_id"):
        refs.append(f"req={str(ev['request_id'])[:10]}")
    kv = _format_compact_kv(ev.get("data") if isinstance(ev.get("data"), dict) else {})
    suffix = " ".join(x for x in (" ".join(refs), kv) if x)
    return f"[+{elapsed_s:7.2f}s] [{source}] [{level}] {name}" + (f" {suffix}" if suffix else "")


class SessionDebugRecorder:
    """Thread-safe unified session flight recorder and agent-ready debug bundle builder.

    Parameters
    ----------
    log_file:
        Optional override path for rotating JSONL persistence (defaults to
        ``backend/logs/session.jsonl``, or ``session_fixture.jsonl`` under pytest).
    cu_log_file:
        Optional override path for reading user-origin Computer Use traces.
    tool_errors_file:
        Optional override path for reading ``tool_errors.jsonl``.
    backend_log_file:
        Optional override path for reading Electron's rotating ``backend.log``.
    maxlen:
        Maximum number of recent events retained in RAM (default 1500).
    blocked_url_checker:
        Optional callback returning True for URLs blocked by ``PrivacyShield``.
    """

    def __init__(
        self,
        *,
        log_file: Path | None = None,
        cu_log_file: Path | None = None,
        tool_errors_file: Path | None = None,
        backend_log_file: Path | None = None,
        maxlen: int = MAX_MEMORY_EVENTS,
        blocked_url_checker: Callable[[str], bool] | None = None,
    ) -> None:
        is_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        chosen_log = log_file or (SESSION_FIXTURE_LOG_FILE if is_pytest else SESSION_LOG_FILE)
        self._sink = _SessionJsonlSink(chosen_log)
        self._cu_log_file = cu_log_file or CU_LOG_FILE
        self._tool_errors_file = tool_errors_file
        self._backend_log_file = backend_log_file or _default_backend_log_path()
        self._blocked_url_checker = blocked_url_checker
        self._lock = threading.Lock()
        self._events: deque[dict[str, Any]] = deque(maxlen=max(50, min(5000, maxlen)))
        self._failed_runs: deque[dict[str, Any]] = deque(maxlen=MAX_FAILED_RUN_DETAILS)
        self._run_ids: dict[str, None] = {}
        self.session_id: str = uuid.uuid4().hex[:12]
        self.started_utc: str = datetime.now(timezone.utc).isoformat()
        self._t0: float = time.monotonic()
        self._seq: int = 0
        self._error_count: int = 0
        self._warn_count: int = 0
        self._redaction_count: int = 0
        self._bundles_built: int = 0

    def debug_snapshot(self) -> dict[str, Any]:
        """Return privacy-safe flight recorder health and counter telemetry."""
        with self._lock:
            return {
                "session_id": self.session_id,
                "event_count": len(self._events),
                "max_events": self._events.maxlen,
                "tracked_runs": len(self._run_ids),
                "failed_run_count": len(self._failed_runs),
                "error_count": self._error_count,
                "warn_count": self._warn_count,
                "redaction_count": self._redaction_count,
                "bundles_built": self._bundles_built,
                "logging_healthy": self._sink.healthy,
            }

    def format_debug_report(self) -> str:
        """Return a compact single-line testing-mode summary."""
        s = self.debug_snapshot()
        return (
            f"SessionDebugRecorder id={s['session_id']} events={s['event_count']}/{s['max_events']} "
            f"err={s['error_count']} warn={s['warn_count']} redactions={s['redaction_count']} "
            f"bundles={s['bundles_built']} healthy={s['logging_healthy']}"
        )

    def set_blocked_url_checker(self, checker: Callable[[str], bool] | None) -> None:
        """Attach or replace the optional ``PrivacyShield`` URL block predicate."""
        self._blocked_url_checker = checker

    @property
    def logging_healthy(self) -> bool:
        """Return False if the rotating JSONL writer encountered a recent I/O error."""
        return self._sink.healthy

    def _record_internal(
        self,
        *,
        source: SessionEventSource,
        event: str,
        level: SessionEventLevel = "info",
        data: dict[str, Any] | None = None,
        run_id: str | None = None,
        request_id: str | None = None,
        ts_utc: str | None = None,
        extra_secrets: tuple[str, ...] = (),
        persist: bool = True,
    ) -> tuple[dict[str, Any], int]:
        safe_event, r_ev = scrub_debug_string(
            str(event or "event")[:80],
            extra_secrets=extra_secrets,
            max_len=80,
            blocked_url_checker=self._blocked_url_checker,
        )
        safe_data, r_data = sanitize_debug_value(
            data or {},
            extra_secrets=extra_secrets,
            blocked_url_checker=self._blocked_url_checker,
        )
        if not isinstance(safe_data, dict):
            safe_data = {"value": safe_data}

        safe_run_id = str(run_id)[:80] if run_id else None
        safe_req_id = str(request_id)[:80] if request_id else None
        safe_ts = ts_utc[:64] if ts_utc else datetime.now(timezone.utc).isoformat()
        total_redactions = r_ev + r_data

        with self._lock:
            self._seq += 1
            elapsed_ms = round((time.monotonic() - self._t0) * 1000.0, 2)
            record: dict[str, Any] = {
                "ts_utc": safe_ts,
                "session_id": self.session_id,
                "seq": self._seq,
                "elapsed_ms": elapsed_ms,
                "source": source,
                "level": level,
                "event": safe_event,
                **({"run_id": safe_run_id} if safe_run_id else {}),
                **({"request_id": safe_req_id} if safe_req_id else {}),
                "data": safe_data,
            }
            self._events.append(record)
            if safe_run_id:
                self._run_ids.pop(safe_run_id, None)
                self._run_ids[safe_run_id] = None
                while len(self._run_ids) > 200:
                    oldest_rid = next(iter(self._run_ids))
                    del self._run_ids[oldest_rid]
            if level == "error":
                self._error_count += 1
            elif level == "warn":
                self._warn_count += 1
            self._redaction_count += total_redactions

        if persist:
            self._sink.write_record(record)
        return record, total_redactions

    def record(
        self,
        *,
        source: SessionEventSource,
        event: str,
        level: SessionEventLevel = "info",
        data: dict[str, Any] | None = None,
        run_id: str | None = None,
        request_id: str | None = None,
        ts_utc: str | None = None,
        extra_secrets: tuple[str, ...] = (),
        persist: bool = True,
    ) -> dict[str, Any]:
        """Sanitize, buffer, and optionally persist one structured session debug event.

        Returns
        -------
        dict[str, Any]
            The sanitized event record stored in memory and written to JSONL.
        """
        record, _ = self._record_internal(
            source=source,
            event=event,
            level=level,
            data=data,
            run_id=run_id,
            request_id=request_id,
            ts_utc=ts_utc,
            extra_secrets=extra_secrets,
            persist=persist,
        )
        return record

    def record_failed_run_detail(self, detail: dict[str, Any]) -> None:
        """Store sanitized expanded diagnostics for a failed, partial, blocked, or timed-out run."""
        safe_detail, rc = sanitize_debug_value(
            detail,
            blocked_url_checker=self._blocked_url_checker,
            max_str_len=480,
        )
        if not isinstance(safe_detail, dict):
            return
        with self._lock:
            self._failed_runs.append(safe_detail)
            self._redaction_count += rc

    def ingest_client_events(self, batch: ClientDebugEventBatch) -> dict[str, Any]:
        """Validate and append a batch of frontend/Live/Electron events into the timeline."""
        accepted = 0
        batch_redactions = 0
        for item in batch.events:
            _, rc = self._record_internal(
                source=item.source,
                level=item.level,
                event=item.event,
                data=item.data,
                run_id=item.run_id,
                request_id=item.request_id,
                ts_utc=item.ts_utc,
            )
            batch_redactions += rc
            accepted += 1
        return {
            "ok": True,
            "accepted": accepted,
            "redactions": batch_redactions,
            "session_id": self.session_id,
        }

    def start_new_session(self, reason: str = "manual") -> dict[str, Any]:
        """Reset the in-memory buffer under a fresh ``session_id`` while preserving rotated JSONL history."""
        with self._lock:
            old_id = self.session_id
            self._events.clear()
            self._failed_runs.clear()
            self._run_ids.clear()
            self.session_id = uuid.uuid4().hex[:12]
            self.started_utc = datetime.now(timezone.utc).isoformat()
            self._t0 = time.monotonic()
            self._seq = 0
            self._error_count = 0
            self._warn_count = 0
            self._redaction_count = 0
        self.record(
            source="backend",
            level="info",
            event="session_started",
            data={"reason": reason, "previous_session_id": old_id},
        )
        return self.status()

    def clear(self) -> dict[str, Any]:
        """Clear in-memory events and counters without deleting persistent JSONL logs."""
        with self._lock:
            self._events.clear()
            self._failed_runs.clear()
            self._run_ids.clear()
            self._error_count = 0
            self._warn_count = 0
            self._redaction_count = 0
            self._seq = 0
        return self.status()

    def status(self) -> dict[str, Any]:
        """Return compact live status counters suitable for ``/api/health``, ``bridge_ready``, and UI badges."""
        with self._lock:
            return {
                "session_id": self.session_id,
                "started_utc": self.started_utc,
                "event_count": len(self._events),
                "error_count": self._error_count,
                "warn_count": self._warn_count,
                "failed_run_count": len(self._failed_runs),
                "redaction_count": self._redaction_count,
                "logging_healthy": self._sink.healthy,
                "log_error": self._sink.last_error,
            }

    def _read_cu_tail(self, *, session_only: bool, max_records: int = 120) -> list[dict[str, Any]]:
        """Read recent user-origin Computer Use records from ``cu.jsonl`` with bounded tail I/O."""
        lines = _read_tail_lines(self._cu_log_file, max_bytes=512 * 1024, max_lines=1500)
        if not lines:
            return []

        with self._lock:
            session_runs = set(self._run_ids.keys())
            started_utc = self.started_utc

        matched: list[dict[str, Any]] = []
        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            # Hard test isolation: never leak fixture/bench telemetry into user debug bundles.
            if str(rec.get("origin") or "user").lower() != "user":
                continue
            if session_only:
                rid = str(rec.get("run_id") or "")
                ts = str(rec.get("ts_utc") or "")
                if rid not in session_runs and (not ts or ts < started_utc):
                    continue
            safe_rec, _ = sanitize_debug_value(
                rec,
                blocked_url_checker=self._blocked_url_checker,
                max_str_len=240,
            )
            if isinstance(safe_rec, dict):
                matched.append(safe_rec)
        return matched[-max_records:]

    def _read_tool_errors_tail(self, *, session_only: bool, max_records: int = 20) -> list[dict[str, Any]]:
        """Read recent sanitized tool failures from ``tool_errors.jsonl`` with bounded tail I/O."""
        path = self._tool_errors_file or (default_appdata_dir() / "tool_errors.jsonl")
        lines = _read_tail_lines(path, max_bytes=128 * 1024, max_lines=200)
        if not lines:
            return []

        with self._lock:
            started_utc = self.started_utc

        out: list[dict[str, Any]] = []
        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            if session_only:
                ts = str(rec.get("ts_utc") or "")
                if ts and ts < started_utc:
                    continue
            safe_rec, _ = sanitize_debug_value(
                rec,
                blocked_url_checker=self._blocked_url_checker,
                max_str_len=240,
            )
            if isinstance(safe_rec, dict):
                out.append(safe_rec)
        return out[-max_records:]

    def _read_backend_log_tail(self, max_lines: int = 80) -> list[str]:
        """Read and scrub the trailing lines of Electron's rotating ``backend.log``."""
        raw_lines = _read_tail_lines(self._backend_log_file, max_bytes=65536, max_lines=min(300, max(1, max_lines)))
        cleaned: list[str] = []
        for line in raw_lines:
            safe_line, _ = scrub_debug_string(
                line,
                max_len=360,
                blocked_url_checker=self._blocked_url_checker,
            )
            if safe_line:
                cleaned.append(safe_line)
        return cleaned

    def read_live_report(self, query: LiveReportQuery) -> dict[str, Any]:
        """Read retained correlated records beyond the diagnostic bundle's ring/byte limits."""
        ids = query.validated_ids()
        records: dict[tuple[str, int, str], dict[str, Any]] = {}
        incomplete = not self._sink.healthy
        earliest: datetime | None = None
        matched_ids: set[str] = set()
        sources = {"backend", "cu", "tool", "privacy", "browser_ext", "teach"}

        def include(record: dict[str, Any]) -> None:
            nonlocal earliest, incomplete
            try:
                stamp = datetime.fromisoformat(str(record["ts_utc"]).replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    return
                if earliest is None or stamp < earliest:
                    earliest = stamp
                if not query.started_at <= stamp <= query.cutoff:
                    return
                if record.get("source") not in sources or record.get("request_id") not in ids:
                    return
                key = (str(record["session_id"]), int(record["seq"]), str(record["ts_utc"]))
                cleaned, _ = sanitize_debug_value(record, blocked_url_checker=self._blocked_url_checker, max_str_len=480)
                if isinstance(cleaned, dict):
                    records[key] = cleaned
                    matched_ids.add(str(record["request_id"]))
            except (KeyError, ValueError, TypeError):
                incomplete = True

        # Copy the recent ring first, then read under the sink lock so a
        # concurrent rotation cannot skip a retained file. Overlap is deduped.
        with self._lock:
            recent = list(self._events)
        with self._sink._lock:
            path = self._sink.path
            paths = [path.with_name(f"{path.name}.{idx}") for idx in range(MAX_LOG_BACKUPS, 0, -1)] + [path]
            for candidate in paths:
                if not candidate.exists():
                    continue
                try:
                    with candidate.open(encoding="utf-8") as reader:
                        for line in reader:
                            try:
                                value = json.loads(line)
                                if isinstance(value, dict):
                                    include(value)
                            except (ValueError, TypeError):
                                incomplete = True
                except OSError:
                    incomplete = True
        for record in recent:
            include(record)
        missing = sorted(ids - matched_ids)
        incomplete = incomplete or bool(missing) or bool(ids and (earliest is None or earliest > query.started_at))
        return {
            "records": sorted(records.values(), key=lambda row: (str(row["ts_utc"]), str(row["session_id"]), int(row["seq"]))),
            "missing_request_ids": missing,
            "incomplete": incomplete,
        }

    def build_bundle(
        self,
        *,
        format: BundleFormat = "markdown",
        include_transcripts: bool = True,
        include_backend_log: bool = True,
        max_events: int = 300,
        session_only: bool = True,
        runtime_snapshot: dict[str, Any] | None = None,
        max_bytes: int = MAX_BUNDLE_BYTES,
    ) -> dict[str, Any]:
        """Assemble a complete, sanitized, paste-ready debug bundle in Markdown or JSON.

        Parameters
        ----------
        format:
            Output serialization: ``"markdown"`` (best for pasting into an AI agent) or ``"json"``.
        include_transcripts:
            When False, omits ``event == "transcript"`` entries and transcript snapshot fields.
        include_backend_log:
            When True, appends a scrubbed tail of ``backend.log``.
        max_events:
            Maximum timeline events included (clamped ``20..1000``).
        session_only:
            When True, filters ``cu.jsonl`` and ``tool_errors.jsonl`` tails to this session.
        runtime_snapshot:
            Optional dictionary describing live app version, monitors, model/route config, and states.
        max_bytes:
            Soft hard-cap on serialized content bytes (default 120 KB).

        Returns
        -------
        dict[str, Any]
            Metadata plus formatted ``content`` string ready for clipboard copy or download.
        """
        clamped_max = max(20, min(1000, int(max_events)))
        safe_max_bytes = max(512, int(max_bytes))
        generated_utc = datetime.now(timezone.utc).isoformat()

        with self._lock:
            all_events = list(self._events)
            failed_runs = list(self._failed_runs)
            session_id = self.session_id
            started_utc = self.started_utc
            err_total = self._error_count
            warn_total = self._warn_count
            redact_total = self._redaction_count
            healthy = self._sink.healthy

        filtered_events = [
            ev
            for ev in all_events
            if include_transcripts or ev.get("event") != "transcript"
        ]
        dropped_by_count = max(0, len(filtered_events) - clamped_max)
        timeline_events = filtered_events[-clamped_max:]

        env_info: dict[str, Any] = {
            "build_id": BUILD_ID,
            "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
            "python": sys.version.split()[0],
            "session_id": session_id,
            "started_utc": started_utc,
            "generated_utc": generated_utc,
            "logging_healthy": healthy,
        }
        if runtime_snapshot:
            safe_snap, _ = sanitize_debug_value(
                runtime_snapshot,
                blocked_url_checker=self._blocked_url_checker,
                max_str_len=240,
            )
            if isinstance(safe_snap, dict):
                if not include_transcripts:
                    safe_snap.pop("transcripts", None)
                env_info.update(safe_snap)

        # Highlights summary
        err_codes: Counter[str] = Counter()
        last_error: str | None = None
        for ev in filtered_events:
            if ev.get("level") == "error":
                data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
                code = str(data.get("error_code") or data.get("stopped_reason") or ev.get("event") or "error")
                err_codes[code] += 1
                msg = data.get("error") or data.get("safe_message") or data.get("message") or data.get("detail") or ev.get("event")
                last_error = f"[{ev.get('source')}] {ev.get('event')}: {msg}"

        highlights = {
            "total_events_recorded": len(all_events),
            "events_included": len(timeline_events),
            "events_truncated": dropped_by_count,
            "error_count": err_total,
            "warn_count": warn_total,
            "failed_run_count": len(failed_runs),
            "redaction_count": redact_total,
            "top_error_codes": [{"code": k, "count": v} for k, v in err_codes.most_common(6)],
            "last_error": last_error,
        }

        cu_tail = self._read_cu_tail(session_only=session_only, max_records=120)
        tool_errors_tail = self._read_tool_errors_tail(session_only=session_only, max_records=20)
        backend_log_tail = self._read_backend_log_tail(max_lines=80) if include_backend_log else []

        truncated = dropped_by_count > 0

        if format == "json":
            payload_obj: dict[str, Any] = {
                "schema": "gemini-live-session-debug/v1",
                "environment": env_info,
                "highlights": highlights,
                "failed_runs": list(failed_runs),
                "timeline": list(timeline_events),
                "cu_jsonl_tail": list(cu_tail),
                "tool_errors_tail": list(tool_errors_tail),
                "backend_log_tail": list(backend_log_tail),
            }
            content = json.dumps(payload_obj, ensure_ascii=True, indent=2)
            # Progressively trim oldest auxiliary & timeline entries to stay within safe_max_bytes
            while len(content.encode("utf-8")) > safe_max_bytes:
                if len(payload_obj["cu_jsonl_tail"]) > 10:
                    payload_obj["cu_jsonl_tail"] = payload_obj["cu_jsonl_tail"][max(1, len(payload_obj["cu_jsonl_tail"]) // 2) :]
                elif len(payload_obj["backend_log_tail"]) > 10:
                    payload_obj["backend_log_tail"] = payload_obj["backend_log_tail"][max(1, len(payload_obj["backend_log_tail"]) // 2) :]
                elif len(payload_obj["timeline"]) > 20:
                    payload_obj["timeline"] = payload_obj["timeline"][max(1, len(payload_obj["timeline"]) // 4) :]
                    payload_obj["highlights"]["events_included"] = len(payload_obj["timeline"])
                    payload_obj["highlights"]["events_truncated"] = len(filtered_events) - len(payload_obj["timeline"])
                elif payload_obj["cu_jsonl_tail"]:
                    payload_obj["cu_jsonl_tail"] = []
                elif payload_obj["backend_log_tail"]:
                    payload_obj["backend_log_tail"] = []
                elif len(payload_obj["failed_runs"]) > 2:
                    payload_obj["failed_runs"] = payload_obj["failed_runs"][-2:]
                else:
                    break
                truncated = True
                content = json.dumps(payload_obj, ensure_ascii=True, indent=2)
        else:
            timeline_slice = list(timeline_events)
            cu_slice = list(cu_tail)
            be_slice = list(backend_log_tail)
            while True:
                content = self._render_markdown(
                    env_info=env_info,
                    highlights={
                        **highlights,
                        "events_included": len(timeline_slice),
                        "events_truncated": len(filtered_events) - len(timeline_slice),
                    },
                    timeline_events=timeline_slice,
                    failed_runs=failed_runs,
                    cu_tail=cu_slice,
                    tool_errors_tail=tool_errors_tail,
                    backend_log_tail=be_slice,
                    include_transcripts=include_transcripts,
                    include_backend_log=include_backend_log,
                    session_only=session_only,
                )
                if len(content.encode("utf-8")) <= safe_max_bytes:
                    break
                truncated = True
                if len(cu_slice) > 20:
                    cu_slice = cu_slice[max(1, len(cu_slice) // 2) :]
                elif len(be_slice) > 20:
                    be_slice = be_slice[max(1, len(be_slice) // 2) :]
                elif len(timeline_slice) > 20:
                    timeline_slice = timeline_slice[max(1, len(timeline_slice) // 3) :]
                else:
                    raw = content.encode("utf-8")[: safe_max_bytes - 64].decode("utf-8", errors="ignore")
                    content = raw + "\n\n[... bundle truncated at byte limit ...]\n"
                    break

        with self._lock:
            self._bundles_built += 1
        byte_size = len(content.encode("utf-8"))
        return {
            "ok": True,
            "format": format,
            "session_id": session_id,
            "started_utc": started_utc,
            "generated_utc": generated_utc,
            "event_count": len(all_events),
            "error_count": err_total,
            "warn_count": warn_total,
            "redaction_count": redact_total,
            "byte_size": byte_size,
            "truncated": truncated,
            "logging_healthy": healthy,
            "content": content,
        }

    def _render_markdown(
        self,
        *,
        env_info: dict[str, Any],
        highlights: dict[str, Any],
        timeline_events: list[dict[str, Any]],
        failed_runs: list[dict[str, Any]],
        cu_tail: list[dict[str, Any]],
        tool_errors_tail: list[dict[str, Any]],
        backend_log_tail: list[str],
        include_transcripts: bool,
        include_backend_log: bool,
        session_only: bool,
    ) -> str:
        """Format all collected session sections into a clean, agent-optimized Markdown report."""
        lines: list[str] = [
            "# Gemini Live Windows Pill — Session Debug Log",
            "",
            "> Sanitized automatically for AI debugging agents (secrets, API keys, tokens, PANs, URL queries, and raw screenshots redacted).",
            "",
            "## Environment Snapshot",
            "```json",
            json.dumps(env_info, ensure_ascii=True, indent=2),
            "```",
            "",
            "## Highlights",
            f"- **Session ID:** `{env_info.get('session_id')}` (scope: `{'current_session' if session_only else 'recent_history'}`, transcripts: `{'included' if include_transcripts else 'excluded'}`)",
            f"- **Events:** {highlights['events_included']} shown / {highlights['total_events_recorded']} recorded"
            + (f" ({highlights['events_truncated']} earlier omitted)" if highlights["events_truncated"] > 0 else ""),
            f"- **Errors / Warnings / Failed Runs:** {highlights['error_count']} errors · {highlights['warn_count']} warnings · {highlights['failed_run_count']} failed/partial runs",
            f"- **Redactions Applied:** {highlights['redaction_count']}",
        ]
        if highlights.get("last_error"):
            lines.append(f"- **Last Error:** {highlights['last_error']}")
        if highlights.get("top_error_codes"):
            top_str = ", ".join(f"`{c['code']}` ({c['count']}x)" for c in highlights["top_error_codes"])
            lines.append(f"- **Top Error Codes:** {top_str}")

        lines.extend(["", "## Chronological Session Timeline"])
        if highlights["events_truncated"] > 0:
            lines.append(f"_... {highlights['events_truncated']} earlier events truncated ..._")
        lines.append("```text")
        if timeline_events:
            for ev in timeline_events:
                lines.append(_format_timeline_line(ev))
        else:
            lines.append("(no session events recorded yet)")
        lines.append("```")

        if failed_runs:
            lines.extend(["", "## Failed & Partial Runs Detail", "```json", json.dumps(failed_runs, ensure_ascii=True, indent=2), "```"])

        lines.extend(["", "## Computer Use Telemetry (`cu.jsonl`, user origin only)"])
        if cu_tail:
            lines.append("```jsonl")
            for rec in cu_tail:
                lines.append(json.dumps(rec, ensure_ascii=True, separators=(",", ":")))
            lines.append("```")
        else:
            lines.append("_No user-origin Computer Use records in selected scope._")

        lines.extend(["", "## Recent Tool Errors (`tool_errors.jsonl`)"])
        if tool_errors_tail:
            lines.append("```jsonl")
            for rec in tool_errors_tail:
                lines.append(json.dumps(rec, ensure_ascii=True, separators=(",", ":")))
            lines.append("```")
        else:
            lines.append("_No tool errors recorded in selected scope._")

        if include_backend_log:
            lines.extend(["", "## Bridge stderr Tail (`backend.log`)"])
            if backend_log_tail:
                lines.append("```text")
                lines.extend(backend_log_tail)
                lines.append("```")
            else:
                lines.append("_`backend.log` empty or not found._")

        return "\n".join(lines) + "\n"
