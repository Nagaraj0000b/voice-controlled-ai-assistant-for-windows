"""Allowlisted, rotating structured JSONL telemetry for Computer Use runs (Phase 0B).

Security & Reliability:
- Emits ONLY an explicit allowlist of operational telemetry fields — never writes
  API keys, headers, base64 frames, thought signatures, raw prompts, window titles,
  URLs with queries, DOM/UIA text, clipboard contents, typed text, or transcripts.
- Rotates each sink independently (`<name>.1` .. `<name>.4`) at 5 MiB x 4 backups
  and prunes rotated backups older than 7 days without cross-clobbering fixture/user logs.
- Applies current-user-only ACL on Windows best-effort without blocking execution.
- Uses a bounded non-throwing writer with a visible `logging_healthy` status flag so
  disk-full or permission failures are surfaced cleanly without crashing runs.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import subprocess
import threading
import time
from typing import Any
import uuid

from .outcomes import scrub_sensitive_text

logger = logging.getLogger(__name__)

LOG_DIR = Path(__file__).resolve().parents[1] / "logs"
LOG_FILE = LOG_DIR / "cu.jsonl"
FIXTURE_LOG_FILE = LOG_DIR / "cu_fixture.jsonl"
BUILD_ID = "1.14.0"
MAX_BYTES = 5 * 1024 * 1024  # 5 MiB
MAX_BACKUPS = 4
RETENTION_SECONDS = 7 * 24 * 3600  # 7 days
MAX_MEMORY_EVENTS = 256

ALLOWED_EVENT_FIELDS: frozenset[str] = frozenset(
    {
        "ts_utc",
        "run_id",
        "build_id",
        "origin",
        "seq",
        "turn",
        "call_index",
        "action_id",
        "attempt",
        "phase",
        "elapsed_ms",
        "duration_ms",
        "model",
        "mode",
        "sdk",
        "api_version",
        "image_width",
        "image_height",
        "jpeg_bytes",
        "request_bytes",
        "input_tokens",
        "cached_tokens",
        "output_tokens",
        "thinking_tokens",
        "thinking_level",
        "inference_ms",
        "capture_ms",
        "inject_ms",
        "http_status",
        "provider_status",
        "request_id_from_provider",
        "retry_after_ms",
        "error_code",
        "field_path",
        "quota_bucket",
        "effect",
        "action",
        "action_status",
        "state",
        "stopped_reason",
        "safe_message",
    }
)


class _JsonlLogSink:
    """Thread-safe rotating JSONL file sink with per-sink `<name>.1..N` rotation & 7-day retention."""

    def __init__(
        self,
        log_file: Path = LOG_FILE,
        *,
        max_bytes: int = MAX_BYTES,
        max_backups: int = MAX_BACKUPS,
    ) -> None:
        self._path = log_file
        self._max_bytes = max(1024, int(max_bytes))
        self._max_backups = max(1, int(max_backups))
        self._lock = threading.Lock()
        self._acl_applied = False
        self._dir_ready = False
        self._known_size: int | None = None
        self.healthy = True
        self.last_error: str | None = None
        self._stats: dict[str, int] = {"written": 0, "errors": 0, "rotations": 0, "pruned": 0}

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
        base = self._path.name
        try:
            # Only prune rotated backups belonging to THIS sink (never clobber sibling sinks or active file).
            for item in self._path.parent.glob(f"{base}.*"):
                try:
                    if item.is_file() and item != self._path and item.stat().st_mtime < cutoff:
                        item.unlink(missing_ok=True)
                        self._stats["pruned"] += 1
                except OSError:
                    pass
        except OSError:
            pass

    def _rotate_if_needed(self, pending_bytes: int) -> None:
        try:
            if self._known_size is None:
                self._known_size = self._path.stat().st_size if self._path.exists() else 0
            if self._known_size + pending_bytes < self._max_bytes:
                return
            # Re-verify actual size on disk before rotating in case another instance truncated/rotated.
            if not self._path.exists():
                self._known_size = 0
                return
            actual_size = self._path.stat().st_size
            if actual_size < self._max_bytes and (actual_size + pending_bytes) < self._max_bytes:
                self._known_size = actual_size
                return

            base = self._path.name
            for idx in range(self._max_backups, 0, -1):
                src = self._path if idx == 1 else self._path.with_name(f"{base}.{idx - 1}")
                dst = self._path.with_name(f"{base}.{idx}")
                if src.exists():
                    os.replace(src, dst)
            self._known_size = 0
            self._stats["rotations"] += 1
            self._prune_old_logs()
        except OSError as exc:
            self.healthy = False
            self._known_size = None
            self.last_error = scrub_sensitive_text(str(exc), max_len=160)
            self._stats["errors"] += 1

    def write_record(self, record: dict[str, Any]) -> bool:
        line = json.dumps(record, ensure_ascii=True, separators=(",", ":"), default=str) + "\n"
        encoded_len = len(line.encode("utf-8"))
        with self._lock:
            try:
                if not self._dir_ready:
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    self._apply_user_acl_once()
                    self._dir_ready = True
                self._rotate_if_needed(encoded_len)
                with self._path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                self._known_size = (self._known_size or 0) + encoded_len
                self._stats["written"] += 1
                self.healthy = True
                self.last_error = None
                return True
            except OSError as exc:
                self.healthy = False
                self._dir_ready = False
                self._known_size = None
                self.last_error = scrub_sensitive_text(str(exc), max_len=160)
                self._stats["errors"] += 1
                logger.warning("trace.sink_write_failed file=%s error=%s", self._path.name, self.last_error)
                return False

    def debug_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "path": str(self._path),
                "healthy": self.healthy,
                "last_error": self.last_error,
                "known_size": self._known_size,
                "max_bytes": self._max_bytes,
                "stats": dict(self._stats),
            }


_DEFAULT_SINK = _JsonlLogSink(LOG_FILE)
_FIXTURE_SINK = _JsonlLogSink(FIXTURE_LOG_FILE)


def _detect_origin() -> str:
    if os.environ.get("PILL_RUN_ORIGIN"):
        val = os.environ["PILL_RUN_ORIGIN"].strip().lower()
        if val in ("fixture", "bench", "user"):
            return val
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return "fixture"
    return "user"


class RunTrace:
    """Per-run monotonic timeline & allowlisted structured telemetry recorder."""

    def __init__(
        self,
        *,
        run_id: str | None = None,
        model: str = "",
        mode: str = "",
        sdk: str = "",
        api_version: str = "v1",
        origin: str | None = None,
        sink: _JsonlLogSink | None = None,
        extra_secrets: tuple[str, ...] = (),
    ) -> None:
        self.run_id = run_id or uuid.uuid4().hex
        self.started_utc = datetime.now(timezone.utc).isoformat()
        self.origin = origin or _detect_origin()
        self._t0 = time.monotonic()
        self._seq = 0
        self._lock = threading.Lock()
        self._model = model
        self._mode = mode
        self._sdk = sdk
        self._api_version = api_version
        self._sink = sink or (_FIXTURE_SINK if self.origin == "fixture" else _DEFAULT_SINK)
        self._extra_secrets = extra_secrets
        self.phase_totals_ms: dict[str, float] = {}
        self._events_ring: deque[dict[str, Any]] = deque(maxlen=MAX_MEMORY_EVENTS)
        self._dropped_field_count = 0

    @property
    def events(self) -> list[dict[str, Any]]:
        """Return a snapshot list of the most recent 256 allowlisted events."""
        with self._lock:
            return [dict(ev) for ev in self._events_ring]

    @property
    def elapsed_ms(self) -> float:
        return round((time.monotonic() - self._t0) * 1000.0, 2)

    @property
    def logging_healthy(self) -> bool:
        return self._sink.healthy

    def set_route(self, *, model: str | None = None, mode: str | None = None, api_version: str | None = None) -> None:
        with self._lock:
            if model is not None:
                self._model = model
            if mode is not None:
                self._mode = mode
            if api_version is not None:
                self._api_version = api_version

    def emit(self, phase: str, **fields: Any) -> dict[str, Any]:
        """Record one allowlisted event to bounded memory ring and rotating JSONL sink."""
        with self._lock:
            self._seq += 1
            seq = self._seq
            elapsed = self.elapsed_ms

            raw: dict[str, Any] = {
                "ts_utc": datetime.now(timezone.utc).isoformat(),
                "run_id": self.run_id,
                "build_id": BUILD_ID,
                "origin": self.origin,
                "seq": seq,
                "phase": phase,
                "elapsed_ms": elapsed,
                "model": self._model or None,
                "mode": self._mode or None,
                "sdk": self._sdk or None,
                "api_version": self._api_version or None,
            }
            for k, v in fields.items():
                if k not in ALLOWED_EVENT_FIELDS:
                    self._dropped_field_count += 1
                    continue
                if isinstance(v, str):
                    raw[k] = scrub_sensitive_text(v, extra_secrets=self._extra_secrets, max_len=240)
                else:
                    raw[k] = v

            dur = raw.get("duration_ms")
            if type(dur) in (int, float) and math.isfinite(dur) and dur >= 0:
                self.phase_totals_ms[phase] = round(self.phase_totals_ms.get(phase, 0.0) + float(dur), 2)

            self._events_ring.append(raw)

        self._sink.write_record(raw)
        return dict(raw)

    def debug_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "run_id": self.run_id,
                "origin": self.origin,
                "seq": self._seq,
                "buffered_events": len(self._events_ring),
                "dropped_disallowed_fields": self._dropped_field_count,
                "elapsed_ms": self.elapsed_ms,
                "phase_totals_ms": dict(self.phase_totals_ms),
                "sink": self._sink.debug_snapshot(),
            }

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        sk = snap["sink"]
        return (
            f"[RunTrace] run={snap['run_id'][:8]} origin={snap['origin']} seq={snap['seq']} "
            f"buf={snap['buffered_events']}/{MAX_MEMORY_EVENTS} dropped_fields={snap['dropped_disallowed_fields']} "
            f"elapsed={snap['elapsed_ms']}ms sink_healthy={sk['healthy']} "
            f"written={sk['stats']['written']} rot={sk['stats']['rotations']}"
        )
