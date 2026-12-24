"""Allowlisted, rotating structured JSONL telemetry for Computer Use runs (Phase 0B).

Security & Reliability:
- Emits ONLY an explicit allowlist of operational telemetry fields — never writes
  API keys, headers, base64 frames, thought signatures, raw prompts, window titles,
  URLs with queries, DOM/UIA text, clipboard contents, typed text, or transcripts.
- Rotates `backend/logs/cu.jsonl` at 5 MiB x 4 backups and prunes files older than
  7 days on startup/rotation.
- Applies current-user-only ACL on Windows best-effort without blocking execution.
- Uses a bounded non-throwing writer with a visible `logging_healthy` status flag so
  disk-full or permission failures are surfaced cleanly without crashing runs.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from typing import Any
import uuid

from .outcomes import scrub_sensitive_text

LOG_DIR = Path(__file__).resolve().parents[1] / "logs"
LOG_FILE = LOG_DIR / "cu.jsonl"
FIXTURE_LOG_FILE = LOG_DIR / "cu_fixture.jsonl"
BUILD_ID = "1.14.0"
MAX_BYTES = 5 * 1024 * 1024  # 5 MiB
MAX_BACKUPS = 4
RETENTION_SECONDS = 7 * 24 * 3600  # 7 days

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
    """Thread-safe rotating JSONL file sink with 5 MiB x 4 rotation & 7-day retention."""

    def __init__(self, log_file: Path = LOG_FILE) -> None:
        self._path = log_file
        self._lock = threading.Lock()
        self._acl_applied = False
        self.healthy = True
        self.last_error: str | None = None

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
        try:
            for item in self._path.parent.glob("cu.jsonl*"):
                try:
                    if item.is_file() and item.stat().st_mtime < cutoff:
                        item.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            pass

    def _rotate_if_needed(self) -> None:
        try:
            if not self._path.exists() or self._path.stat().st_size < MAX_BYTES:
                return
            for idx in range(MAX_BACKUPS, 0, -1):
                src = self._path if idx == 1 else self._path.with_name(f"cu.jsonl.{idx - 1}")
                dst = self._path.with_name(f"cu.jsonl.{idx}")
                if src.exists():
                    if dst.exists():
                        dst.unlink(missing_ok=True)
                    src.rename(dst)
            self._prune_old_logs()
        except OSError as exc:
            self.healthy = False
            self.last_error = scrub_sensitive_text(str(exc), max_len=160)

    def write_record(self, record: dict[str, Any]) -> bool:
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
        self.events: list[dict[str, Any]] = []

    @property
    def elapsed_ms(self) -> float:
        return round((time.monotonic() - self._t0) * 1000.0, 2)

    @property
    def logging_healthy(self) -> bool:
        return self._sink.healthy

    def set_route(self, *, model: str | None = None, mode: str | None = None, api_version: str | None = None) -> None:
        if model is not None:
            self._model = model
        if mode is not None:
            self._mode = mode
        if api_version is not None:
            self._api_version = api_version

    def emit(self, phase: str, **fields: Any) -> dict[str, Any]:
        """Record one allowlisted event to memory (bounded) and rotating `cu.jsonl`."""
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
                    continue
                if isinstance(v, str):
                    raw[k] = scrub_sensitive_text(v, extra_secrets=self._extra_secrets, max_len=240)
                else:
                    raw[k] = v

            dur = raw.get("duration_ms")
            if isinstance(dur, (int, float)) and dur >= 0:
                self.phase_totals_ms[phase] = round(self.phase_totals_ms.get(phase, 0.0) + float(dur), 2)

            if len(self.events) < 256:
                self.events.append(raw)

        self._sink.write_record(raw)
        return raw
