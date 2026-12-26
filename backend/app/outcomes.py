"""Canonical outcome contract, action statuses, secret scrubbing, and provider diagnostics.

Phase 0A/0B foundation:
- Guarantees `ok == completed == (state == "succeeded")` across backend, WS, Pill UI, and Live.
- Separates action-level effects (`none | issued | verified | unknown`) from goal completion.
- Extracts structured, sanitized diagnostics from both `google.genai.errors.APIError`
  (GenerateContent) and Interactions SDK errors without assuming identical exception shapes.
- Never leaks API keys, bearer tokens, long secrets, query strings, or raw validation inputs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import re
from typing import Any, Literal

TerminalState = Literal[
    "succeeded",
    "needs_user",
    "blocked",
    "denied",
    "cancelled",
    "timed_out",
    "partial",
    "failed",
]

EffectStatus = Literal["none", "issued", "verified", "unknown"]

ActionStatus = Literal[
    "verified",
    "issued",
    "already_satisfied",
    "unverified",
    "partial_input",
    "unknown_action",
    "ignored",
    "skipped_stale",
    "denied",
    "blocked",
    "error",
]

_MAX_RETRY_AFTER_MS = 86_400_000  # Cap parsed Retry-After at 24h to guard against absurd/overflow values.
_WS_COLLAPSE_RE = re.compile(r"\s+")

# Broad secret/token scrubbers (well beyond just `AIza`)
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AIza[0-9A-Za-z\-_]{16,}"), "[REDACTED_KEY]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9\-._~+/]+=*"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(?i)(x-goog-api-key|authorization|api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;\"'&]+"), r"\1=[REDACTED]"),
    (re.compile(r"(?i)([?&](?:key|api_key|token|auth|sig|signature|access_token)=)[^&\s]+"), r"\1[REDACTED]"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{8,}"), "[REDACTED_JWT]"),
    (re.compile(r"(?<![A-Za-z0-9_/.-])[A-Za-z0-9+/_=-]{48,}(?![A-Za-z0-9_/.-])"), "[REDACTED_BLOB]"),
)

_NEEDS_USER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(captcha|verify you are human|two-factor|2fa|sign in|log in|login|password|passcode|otp)\b", re.I),
    re.compile(r"\b(which\s+(?:friend|account|option|profile|one|file|window|tab)|please\s+(?:choose|select|confirm|specify|provide|enter))\b", re.I),
    re.compile(r"\b(permission\s+required|grant\s+permission|need(?:s)?\s+your\s+(?:choice|input|approval|confirmation))\b", re.I),
    re.compile(r"\?\s*$"),
)


def scrub_sensitive_text(text: str | None, *, extra_secrets: tuple[str, ...] = (), max_len: int = 400) -> str:
    """Scrub API keys, tokens, URL query secrets, and long opaque blobs from text."""
    if not text:
        return ""
    limit = max(1, int(max_len))
    cleaned = str(text)
    for sec in extra_secrets:
        if isinstance(sec, str) and len(sec) >= 6:
            cleaned = cleaned.replace(sec, "[REDACTED]")
    for pat, repl in _SECRET_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    cleaned = _WS_COLLAPSE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > limit:
        return cleaned[: limit - 1] + "…"
    return cleaned


@dataclass
class ProviderDiagnostic:
    """Structured, sanitized failure diagnostic suitable for logs, WS, and UI display."""

    stage: str  # "serialize" | "predict" | "decode" | "execute" | "verify" | "policy" | "validate"
    error_code: str
    safe_message: str
    http_status: int | None = None
    provider_status: str | None = None
    field_path: str | None = None
    quota_bucket: str | None = None
    retry_after_ms: int | None = None
    request_id_from_provider: str | None = None
    retryable: bool = False
    sdk_error_type: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "error_code": self.error_code,
            "safe_message": self.safe_message,
            "http_status": self.http_status,
            "provider_status": self.provider_status,
            "field_path": self.field_path,
            "quota_bucket": self.quota_bucket,
            "retry_after_ms": self.retry_after_ms,
            "request_id_from_provider": self.request_id_from_provider,
            "retryable": self.retryable,
            "sdk_error_type": self.sdk_error_type,
        }


def _get_header_ci(headers: Any, *names: str) -> Any:
    """Case-insensitive header lookup supporting both httpx Headers and plain Python dicts."""
    if headers is None:
        return None
    if hasattr(headers, "get"):
        for name in names:
            val = headers.get(name)
            if val is not None:
                return val
    if hasattr(headers, "items"):
        targets = {n.lower() for n in names}
        try:
            for k, v in headers.items():
                if isinstance(k, str) and k.lower() in targets and v is not None:
                    return v
        except Exception:
            pass
    return None


def _seconds_to_bounded_ms(seconds: float) -> int | None:
    if not math.isfinite(seconds):
        return None
    if seconds <= 0.0:
        return 0
    return min(_MAX_RETRY_AFTER_MS, int(seconds * 1000.0))


def _parse_retry_after_ms(headers: Any, details: Any) -> int | None:
    """Extract Retry-After (numeric seconds or RFC 7231 HTTP-date) or Google RPC RetryInfo delay in ms."""
    ra = _get_header_ci(headers, "retry-after")
    if ra is not None:
        raw_ra = str(ra).strip()
        if raw_ra:
            try:
                parsed_ms = _seconds_to_bounded_ms(float(raw_ra))
                if parsed_ms is not None:
                    return parsed_ms
            except ValueError:
                try:
                    dt = parsedate_to_datetime(raw_ra)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    delta_s = (dt - datetime.now(timezone.utc)).total_seconds()
                    parsed_ms = _seconds_to_bounded_ms(delta_s)
                    if parsed_ms is not None:
                        return parsed_ms
                except (TypeError, ValueError, OverflowError):
                    pass

    if isinstance(details, dict):
        details_list = details.get("error", {}).get("details") if isinstance(details.get("error"), dict) else details.get("details")
    elif isinstance(details, list):
        details_list = details
    else:
        details_list = None

    if isinstance(details_list, list):
        for item in details_list:
            if not isinstance(item, dict):
                continue
            retry_delay = item.get("retryDelay")
            if isinstance(retry_delay, str) and retry_delay.endswith("s"):
                try:
                    parsed_ms = _seconds_to_bounded_ms(float(retry_delay[:-1]))
                    if parsed_ms is not None:
                        return parsed_ms
                except ValueError:
                    pass
    return None


def _extract_details_metadata(details: Any) -> tuple[str | None, str | None]:
    """Extract sanitized `(field_path, quota_bucket)` from Google error details if present."""
    field_path: str | None = None
    quota_bucket: str | None = None
    if isinstance(details, dict):
        err_obj = details.get("error") if isinstance(details.get("error"), dict) else details
        items = err_obj.get("details") if isinstance(err_obj, dict) else None
    elif isinstance(details, list):
        items = details
    else:
        items = None

    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            violations = item.get("fieldViolations") or item.get("violations")
            if isinstance(violations, list) and violations:
                first = violations[0]
                if isinstance(first, dict):
                    if not field_path and first.get("field"):
                        field_path = scrub_sensitive_text(str(first["field"]), max_len=120)
                    if not quota_bucket and (first.get("quotaMetric") or first.get("quotaId") or first.get("subject")):
                        quota_bucket = scrub_sensitive_text(
                            str(first.get("quotaMetric") or first.get("quotaId") or first.get("subject")),
                            max_len=120,
                        )
    return field_path, quota_bucket


def _extract_request_id(headers: Any) -> str | None:
    val = _get_header_ci(headers, "x-request-id", "x-goog-request-id", "x-cloud-trace-context", "request-id")
    return scrub_sensitive_text(str(val), max_len=96) if val else None


def extract_provider_diagnostic(
    exc: BaseException,
    *,
    stage: str = "predict",
    extra_secrets: tuple[str, ...] = (),
) -> ProviderDiagnostic:
    """Safely classify any SDK, HTTP, Interactions, validation, timeout, or local exception."""
    err_type = type(exc).__name__
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)

    # HTTP status across google.genai.errors.APIError (`code`), Interactions (`status_code`), httpx (`response.status_code`)
    http_status: int | None = None
    for candidate in (
        getattr(response, "status_code", None),
        getattr(exc, "status_code", None),
        getattr(exc, "code", None),
    ):
        if type(candidate) is int and 100 <= candidate <= 599:
            http_status = candidate
            break

    provider_status = getattr(exc, "status", None)
    if not isinstance(provider_status, str):
        provider_status = None

    details = getattr(exc, "details", None) or getattr(exc, "body", None)
    field_path, quota_bucket = _extract_details_metadata(details)
    retry_after_ms = _parse_retry_after_ms(headers, details)
    req_id = _extract_request_id(headers)

    raw_msg = getattr(exc, "message", None)
    if not raw_msg:
        raw_msg = str(exc)
    safe_raw = scrub_sensitive_text(str(raw_msg), extra_secrets=extra_secrets, max_len=360)
    low = safe_raw.lower()

    # Classify into deterministic error codes and actionable safe messages
    if http_status == 408 or isinstance(exc, TimeoutError) or "timeout" in err_type.lower() or "timed out" in low:
        return ProviderDiagnostic(
            stage=stage,
            error_code="timeout",
            safe_message="Provider request timed out before returning a complete step.",
            http_status=http_status,
            provider_status=provider_status,
            retry_after_ms=retry_after_ms,
            request_id_from_provider=req_id,
            retryable=True,
            sdk_error_type=err_type,
        )

    if isinstance(exc, ConnectionError) or "connect" in err_type.lower() or "network" in low:
        return ProviderDiagnostic(
            stage=stage,
            error_code="connection_error",
            safe_message="Could not reach the Gemini API endpoint (network or TLS connection failed).",
            http_status=http_status,
            provider_status=provider_status,
            retry_after_ms=retry_after_ms,
            request_id_from_provider=req_id,
            retryable=True,
            sdk_error_type=err_type,
        )

    if http_status == 429 or (provider_status and "RESOURCE_EXHAUSTED" in provider_status) or "quota" in low or "rate limit" in low:
        is_daily = "day" in low or "daily" in low or (quota_bucket and "day" in quota_bucket.lower())
        code = "quota_exhausted" if is_daily else "rate_limited"
        hint = "Daily quota exhausted on this model/project." if is_daily else "Request was rate-limited by the Gemini API."
        if retry_after_ms:
            hint += f" Retry after ~{max(1, round(retry_after_ms / 1000))}s."
        return ProviderDiagnostic(
            stage=stage,
            error_code=code,
            safe_message=f"{hint} ({safe_raw})" if safe_raw else hint,
            http_status=http_status or 429,
            provider_status=provider_status or "RESOURCE_EXHAUSTED",
            field_path=field_path,
            quota_bucket=quota_bucket,
            retry_after_ms=retry_after_ms,
            request_id_from_provider=req_id,
            retryable=not is_daily,
            sdk_error_type=err_type,
        )

    if http_status in (401, 403) or "api_key_invalid" in low or "permission_denied" in low:
        return ProviderDiagnostic(
            stage=stage,
            error_code="auth_error",
            safe_message=f"Authentication or project permission rejected ({http_status or 'auth'}): {safe_raw}",
            http_status=http_status,
            provider_status=provider_status,
            field_path=field_path,
            request_id_from_provider=req_id,
            retryable=False,
            sdk_error_type=err_type,
        )

    if http_status == 404 or (provider_status and "NOT_FOUND" in provider_status) or "not found" in low:
        return ProviderDiagnostic(
            stage=stage,
            error_code="model_unavailable",
            safe_message=f"Selected model or tool route is unavailable on this project ({http_status or 404}): {safe_raw}",
            http_status=http_status or 404,
            provider_status=provider_status or "NOT_FOUND",
            field_path=field_path,
            request_id_from_provider=req_id,
            retryable=False,
            sdk_error_type=err_type,
        )

    if http_status in (400, 422) or (provider_status and "INVALID_ARGUMENT" in provider_status):
        detail = f"Invalid request rejected by Gemini API ({http_status or 400})"
        if field_path:
            detail += f" at {field_path}"
        detail += f": {safe_raw}"
        return ProviderDiagnostic(
            stage=stage,
            error_code="invalid_request",
            safe_message=detail,
            http_status=http_status or 400,
            provider_status=provider_status or "INVALID_ARGUMENT",
            field_path=field_path,
            request_id_from_provider=req_id,
            retryable=False,
            sdk_error_type=err_type,
        )

    if http_status is not None and 500 <= http_status <= 599:
        return ProviderDiagnostic(
            stage=stage,
            error_code="provider_5xx",
            safe_message=f"Gemini API temporary server error ({http_status}): {safe_raw}",
            http_status=http_status,
            provider_status=provider_status,
            retry_after_ms=retry_after_ms,
            request_id_from_provider=req_id,
            retryable=True,
            sdk_error_type=err_type,
        )

    # Local SDK serialization/decoding/executor fault (no HTTP status)
    code = "local_fault" if http_status is None else "provider_error"
    return ProviderDiagnostic(
        stage=stage,
        error_code=code,
        safe_message=safe_raw or f"Unhandled {err_type} during {stage}.",
        http_status=http_status,
        provider_status=provider_status,
        field_path=field_path,
        quota_bucket=quota_bucket,
        retry_after_ms=retry_after_ms,
        request_id_from_provider=req_id,
        retryable=False,
        sdk_error_type=err_type,
    )


def evaluate_no_call_outcome(
    *,
    public_text: str,
    verified_actions: int,
    issued_mutations: int,
    finish_reason: str | None,
    has_independent_evidence: bool = False,
) -> tuple[TerminalState, str | None, str]:
    """Evaluate a turn with zero tool calls without blindly accepting model assertions as success.

    Returns `(state, stopped_reason, summary)`.
    """
    cleaned = scrub_sensitive_text(public_text, max_len=500)
    fr_upper = (finish_reason or "").upper()

    if fr_upper and fr_upper not in ("STOP", "FINISH_REASON_UNSPECIFIED", "COMPLETED"):
        if "MAX_TOKENS" in fr_upper:
            return (
                "partial" if issued_mutations > 0 else "failed",
                "truncated_output",
                cleaned or "Model output was truncated before finishing the task.",
            )
        return (
            "blocked" if "SAFETY" in fr_upper or "RECITATION" in fr_upper else "failed",
            f"finish_{fr_upper.lower()}",
            cleaned or f"Model stopped abnormally ({finish_reason}).",
        )

    if not cleaned:
        return (
            "partial" if issued_mutations > 0 else "failed",
            "empty_model_output",
            "Model returned no actions and no explanation.",
        )

    if any(pat.search(cleaned) for pat in _NEEDS_USER_PATTERNS):
        return ("needs_user", "user_input_required", cleaned)

    # Require independent verified evidence (at least one verified action OR explicit read-only oracle)
    if has_independent_evidence:
        return ("succeeded", None, cleaned)

    if issued_mutations > 0:
        return (
            "partial",
            "unverified_effect",
            f"{issued_mutations} action(s) issued. The final goal could not be independently verified.",
        )

    return (
        "needs_user",
        "no_verified_action",
        cleaned,
    )


@dataclass
class ActionRecord:
    """Canonical record for one executed or attempted action inside a run."""

    turn: int
    call_index: int
    action_id: str
    action: str
    intent: str
    status: ActionStatus
    effect: EffectStatus
    detail: str = ""
    evidence: str | None = None
    duration_ms: float = 0.0
    args_summary: dict[str, Any] = field(default_factory=dict)
    target_name: str | None = None
    app_process: str = ""
    window_title: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn": self.turn,
            "call_index": self.call_index,
            "action_id": self.action_id,
            "action": self.action,
            "intent": scrub_sensitive_text(self.intent, max_len=120),
            "status": self.status,
            "effect": self.effect,
            "detail": scrub_sensitive_text(self.detail, max_len=180),
            "evidence": self.evidence,
            "duration_ms": round(self.duration_ms, 2),
            **({"target_name": scrub_sensitive_text(self.target_name, max_len=120)} if self.target_name else {}),
            **({"app_process": self.app_process} if self.app_process else {}),
            **({"window_title": scrub_sensitive_text(self.window_title, max_len=120)} if self.window_title else {}),
            **({"args_summary": self.args_summary} if self.args_summary else {}),
        }


@dataclass
class ComputerUseOutcome:
    """Canonical terminal outcome shared across backend, WS, Pill UI, and Gemini Live.

    Contract:
    - `ok` and `completed` are strictly derived: `state == "succeeded"`.
    - Only `succeeded` may carry `error = None` and `stopped_reason = None`.
    - Tracks turns, proposed calls, issued mutations, verified actions, and model attempts separately.
    """

    run_id: str
    state: TerminalState
    summary: str
    model: str
    mode: str
    turns: int
    proposed_calls: int
    issued_mutations: int
    verified_actions: int
    model_attempts: int
    effect: EffectStatus = "none"
    last_verified: str | None = None
    pending_action: str | None = None
    stopped_reason: str | None = None
    diagnostic: ProviderDiagnostic | None = None
    actions: list[ActionRecord] = field(default_factory=list)
    phase_timings_ms: dict[str, float] = field(default_factory=dict)
    task_id: str | None = None
    final_screenshot_base64: str | None = None
    logging_healthy: bool = True
    verification_evidence: str | None = None
    missing_steps: list[str] = field(default_factory=list)
    recovery_attempts: int = 0

    @property
    def ok(self) -> bool:
        return self.state == "succeeded"

    @property
    def completed(self) -> bool:
        return self.state == "succeeded"

    @property
    def safe_error(self) -> str | None:
        if self.ok:
            return None
        if self.diagnostic and self.diagnostic.safe_message:
            return self.diagnostic.safe_message
        return scrub_sensitive_text(self.summary, max_len=360) or (self.stopped_reason or self.state)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "task_id": self.task_id,
            "state": self.state,
            "ok": self.ok,
            "completed": self.completed,
            "verified": self.ok,
            "claim_done_allowed": self.ok,
            "stopped_reason": None if self.ok else (self.stopped_reason or self.state),
            "summary": scrub_sensitive_text(self.summary, max_len=480),
            "model": self.model,
            "mode": self.mode,
            "turns": self.turns,
            "proposed_calls": self.proposed_calls,
            "steps_taken": self.issued_mutations,
            "issued_mutations": self.issued_mutations,
            "verified_actions": self.verified_actions,
            "model_attempts": self.model_attempts,
            "effect": self.effect,
            "last_verified": scrub_sensitive_text(self.last_verified, max_len=240) if self.last_verified else None,
            "pending_action": self.pending_action,
            "diagnostic": self.diagnostic.to_dict() if self.diagnostic else None,
            "phase_timings_ms": {k: round(v, 1) for k, v in self.phase_timings_ms.items()},
            "actions": [a.to_dict() for a in self.actions[-16:]],
            "logging_healthy": self.logging_healthy,
            "verification_evidence": scrub_sensitive_text(self.verification_evidence, max_len=280) if self.verification_evidence else None,
            "missing_steps": [scrub_sensitive_text(s, max_len=140) for s in self.missing_steps[:5]],
            "recovery_attempts": self.recovery_attempts,
            "truth_gate": {
                "verified": self.ok,
                "claim_done_allowed": self.ok,
                "state": self.state,
                "observed_evidence": scrub_sensitive_text(self.verification_evidence or self.summary, max_len=240),
                "missing_steps": [scrub_sensitive_text(s, max_len=140) for s in self.missing_steps[:5]],
                "stopped_reason": None if self.ok else (self.stopped_reason or self.state),
            },
        }
