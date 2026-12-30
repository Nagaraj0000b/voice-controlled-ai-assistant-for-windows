"""Loopback bridge authorization, exact Host/Origin checks, and Windows DPAPI credential vault (Phase 1).

Security Architecture:
- Per-launch 256-bit capability secret passed via `PILL_BRIDGE_CAPABILITY` env var
  (or inherited pipe from Electron main) and verified in constant time via
  `X-Pill-Capability` HTTP/WS header — NEVER accepted in query parameters or URLs.
- Exact Host and RFC 6454 Origin verification bound strictly to the active loopback port.
- Long-lived Gemini AI Studio keys are stored strictly in backend RAM behind opaque
  `credential_id` handles (`cred_...`), with atomic opt-in Windows DPAPI
  (`CryptProtectData`, current-user scope) encrypted persistence in
  `%LOCALAPPDATA%\\voice-controlled-ai-assistant-for-windows\\cred.dpapi`.
"""

from __future__ import annotations

from collections import deque
import ctypes
import hmac
import logging
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlparse

from . import APP_NAME, APP_SLUG

logger = logging.getLogger(__name__)

_FORBIDDEN_QUERY_KEYS: frozenset[str] = frozenset(
    {"capability", "cap", "token", "access_token", "api_key", "key", "auth", "secret", "x-pill-capability"}
)
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_ALLOWED_HOST_NAMES: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1", "testserver"})
_MAX_VAULT_HANDLES = 16


def _is_auth_debug_enabled() -> bool:
    flag = os.environ.get("PILL_DEBUG_AUTH", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def local_profile_dir() -> Path:
    """Share the existing Windows profile with Electron without moving saved data."""
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    current, legacy = base / APP_SLUG, base / "GeminiLiveWindows"
    return legacy if legacy.is_dir() and not current.exists() else current


def default_appdata_dir() -> Path:
    """Return `%LOCALAPPDATA%\\voice-controlled-ai-assistant-for-windows` (or `PILL_DATA_DIR` / writable local fallback)."""
    override = os.environ.get("PILL_DATA_DIR", "").strip()
    if override:
        p = Path(override)
        p.mkdir(parents=True, exist_ok=True)
        return p
    primary = local_profile_dir()
    try:
        primary.mkdir(parents=True, exist_ok=True)
        probe = primary / ".write_probe"
        probe.write_bytes(b"")
        probe.unlink(missing_ok=True)
        return primary
    except OSError:
        fallback = Path(__file__).resolve().parents[1] / "logs" / "state"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


# ---------------------------------------------------------------------------
# Windows DPAPI (`CryptProtectData` / `CryptUnprotectData`) — Current User Only
# ---------------------------------------------------------------------------

if os.name == "nt":
    from ctypes import wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def dpapi_protect(plaintext: bytes) -> bytes:
    """Encrypt bytes using Windows DPAPI bound to the current Windows user account."""
    if os.name != "nt":
        raise RuntimeError("Windows DPAPI is only available on Windows.")
    if not isinstance(plaintext, (bytes, bytearray)) or not plaintext:
        raise ValueError("DPAPI plaintext must be non-empty bytes.")
    raw = bytes(plaintext)
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), wintypes.LPCWSTR, ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]

    buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = _DATA_BLOB(len(raw), buf)
    out_blob = _DATA_BLOB()
    # CRYPTPROTECT_UI_FORBIDDEN = 0x1
    if not crypt32.CryptProtectData(
        ctypes.byref(in_blob), f"{APP_NAME} Key", None, None, None, 0x1, ctypes.byref(out_blob)
    ):
        raise RuntimeError(f"DPAPI CryptProtectData failed (Win32 error {ctypes.get_last_error()}).")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def dpapi_unprotect(ciphertext: bytes) -> bytes:
    """Decrypt bytes previously encrypted with `dpapi_protect` for the current Windows user."""
    if os.name != "nt":
        raise RuntimeError("Windows DPAPI is only available on Windows.")
    if not isinstance(ciphertext, (bytes, bytearray)) or not ciphertext:
        raise ValueError("DPAPI ciphertext must be non-empty bytes.")
    raw = bytes(ciphertext)
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]

    buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = _DATA_BLOB(len(raw), buf)
    out_blob = _DATA_BLOB()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, None, None, None, 0x1, ctypes.byref(out_blob)
    ):
        raise RuntimeError(f"DPAPI CryptUnprotectData failed (Win32 error {ctypes.get_last_error()}).")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


# ---------------------------------------------------------------------------
# Bridge Capability + Host/Origin Authorizer
# ---------------------------------------------------------------------------

class BridgeAuthorizer:
    """Enforces exact loopback Host/Origin checks and constant-time 256-bit capability auth."""

    def __init__(
        self,
        *,
        capability: str | None = None,
        bound_port: int | None = None,
        dev_origins: tuple[str, ...] = ("http://localhost:5173", "http://127.0.0.1:5173"),
        allow_insecure_local: bool = False,
        debug_mode: bool | None = None,
        max_debug_events: int = 128,
    ) -> None:
        env_cap = os.environ.get("PILL_BRIDGE_CAPABILITY", "").strip()
        explicit = (capability if capability is not None else env_cap) or None
        self._allow_insecure_local = bool(allow_insecure_local)
        if explicit is None and not self._allow_insecure_local:
            # Fail closed on standalone launches: mint an ephemeral 256-bit secret
            # rather than accepting unauthenticated requests.
            explicit = secrets.token_urlsafe(32)
        self._capability = explicit
        self._capability_bytes = explicit.encode("utf-8") if explicit is not None else None
        self._bound_port: int | None = None
        if bound_port is not None:
            self.set_bound_port(bound_port)
        self._dev_mode = os.environ.get("PILL_DEV_MODE", "") == "1"
        self._dev_origins = frozenset(o.strip().rstrip("/").lower() for o in dev_origins)
        self._debug_mode = _is_auth_debug_enabled() if debug_mode is None else bool(debug_mode)
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._trace: deque[dict[str, Any]] = deque(maxlen=max(16, int(max_debug_events)))
        self._stats: dict[str, int] = {
            "ws_allowed": 0,
            "ws_rejected_query_secret": 0,
            "ws_rejected_host": 0,
            "ws_rejected_origin": 0,
            "ws_rejected_capability": 0,
            "cap_checks_ok": 0,
            "cap_checks_failed": 0,
        }

    def _record_event(self, stat_key: str, kind: str, **detail: Any) -> None:
        with self._lock:
            self._stats[stat_key] += 1
            if self._debug_mode:
                self._trace.append(
                    {
                        "t_ms": round((time.monotonic() - self._started) * 1000.0, 3),
                        "kind": kind,
                        **({"detail": detail} if detail else {}),
                    }
                )
        if kind != "ws_allowed":
            logger.warning("bridge_auth.%s %s", kind, detail or "")
        elif self._debug_mode and logger.isEnabledFor(logging.DEBUG):
            logger.debug("bridge_auth.%s %s", kind, detail or "")

    @property
    def capability_required(self) -> bool:
        return self._capability is not None or not self._allow_insecure_local

    def set_bound_port(self, port: int) -> None:
        if type(port) is bool or not isinstance(port, int) or not (1 <= port <= 65535):
            raise ValueError(f"bound_port must be an integer in 1..65535, got {port!r}")
        self._bound_port = port

    def check_host(self, host_header: str | None) -> bool:
        """Verify HTTP/WS Host header targets loopback (and exact bound port when configured)."""
        if not isinstance(host_header, str) or not host_header or _has_control_chars(host_header):
            return False
        raw = host_header.strip().lower()
        if not raw or any(ch in raw for ch in (" ", "\t", "/", "\\", "@", "?", "#")):
            return False

        port: int | None = None
        if raw.startswith("["):
            end_bracket = raw.find("]")
            if end_bracket <= 1:
                return False
            host = raw[1:end_bracket]
            rest = raw[end_bracket + 1 :]
            if rest:
                if not rest.startswith(":"):
                    return False
                port_str = rest[1:]
                if not port_str.isdigit():
                    return False
                port = int(port_str)
                if port < 1 or port > 65535 or str(port) != port_str:
                    return False
        elif ":" in raw:
            host, port_str = raw.rsplit(":", 1)
            if not port_str.isdigit():
                return False
            port = int(port_str)
            if port < 1 or port > 65535 or str(port) != port_str:
                return False
        else:
            host = raw

        if host not in _ALLOWED_HOST_NAMES:
            return False
        if self._bound_port is not None and port is not None and port != self._bound_port:
            return False
        return True

    def check_origin(self, origin: str | None, *, require_present: bool = True) -> bool:
        """Verify RFC 6454 Origin matches exact bound loopback origin (rejects malformed/foreign origins)."""
        if not origin:
            return not require_present
        if not isinstance(origin, str) or _has_control_chars(origin):
            return False
        cleaned = origin.strip()
        try:
            parsed = urlparse(cleaned)
            port = parsed.port
        except ValueError:
            return False
        # Strict RFC 6454 origin: no userinfo, path, params, query, or fragment.
        if parsed.username is not None or parsed.password is not None:
            return False
        if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
            return False
        if parsed.path == "/" and cleaned.endswith("//"):
            return False
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "http" or host not in _LOOPBACK_HOSTS:
            return False
        if self._dev_mode and port is not None:
            host_fmt = f"[{host}]" if ":" in host else host
            if f"http://{host_fmt}:{port}" in self._dev_origins:
                return True
        if self._bound_port is not None and port != self._bound_port:
            return False
        return True

    def check_capability(self, provided: str | None) -> bool:
        """Constant-time verification of the 256-bit launch capability secret."""
        if self._capability_bytes is None:
            return self._allow_insecure_local
        if not isinstance(provided, str) or not provided or _has_control_chars(provided):
            with self._lock:
                self._stats["cap_checks_failed"] += 1
            return False
        ok = hmac.compare_digest(self._capability_bytes, provided.strip().encode("utf-8"))
        with self._lock:
            self._stats["cap_checks_ok" if ok else "cap_checks_failed"] += 1
        return ok

    def authorize_ws(
        self,
        *,
        host: str | None,
        origin: str | None,
        capability: str | None,
        query_params: dict[str, str] | None = None,
    ) -> tuple[bool, str]:
        """Authorize a privileged `/ws/control` connection."""
        if query_params and any(str(k).strip().lower() in _FORBIDDEN_QUERY_KEYS for k in query_params):
            self._record_event("ws_rejected_query_secret", "ws_rejected_query_secret")
            return False, "Capabilities must never be passed in URL query strings."
        if not self.check_host(host):
            self._record_event("ws_rejected_host", "ws_rejected_host", host=str(host)[:64])
            return False, "Disallowed Host header."
        if not self.check_origin(origin, require_present=self.capability_required):
            self._record_event("ws_rejected_origin", "ws_rejected_origin", origin=str(origin)[:64])
            return False, "Disallowed Origin header."
        if not self.check_capability(capability):
            self._record_event("ws_rejected_capability", "ws_rejected_capability")
            return False, "Missing or invalid bridge capability."
        self._record_event("ws_allowed", "ws_allowed")
        return True, "ok"

    def debug_snapshot(self) -> dict[str, Any]:
        """Return secret-free authorization counters and recent rejection trace."""
        with self._lock:
            return {
                "debug_mode": self._debug_mode,
                "bound_port": self._bound_port,
                "capability_required": self.capability_required,
                "dev_mode": self._dev_mode,
                "stats": dict(self._stats),
                "recent_trace": list(self._trace),
            }

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"[BridgeAuthorizer] port={snap['bound_port']} cap_req={snap['capability_required']} "
            f"ws_ok={s['ws_allowed']} rej=(query:{s['ws_rejected_query_secret']}, host:{s['ws_rejected_host']}, "
            f"origin:{s['ws_rejected_origin']}, cap:{s['ws_rejected_capability']}) "
            f"cap_checks=(ok:{s['cap_checks_ok']}, fail:{s['cap_checks_failed']})"
        )


# ---------------------------------------------------------------------------
# Backend Credential Vault (Opaque Handles + Atomic Opt-In DPAPI)
# ---------------------------------------------------------------------------

class CredentialVault:
    """Stores Gemini API keys in backend RAM behind opaque IDs with atomic optional DPAPI persistence."""

    def __init__(self, storage_path: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._handles: dict[str, str] = {}
        self._default_id: str | None = None
        self._storage_path = storage_path or (default_appdata_dir() / "cred.dpapi")
        self._stats: dict[str, int] = {
            "stored": 0,
            "resolved_hits": 0,
            "resolved_misses": 0,
            "forgotten": 0,
            "evicted": 0,
            "dpapi_loads": 0,
            "dpapi_errors": 0,
        }
        self._load_saved_best_effort()

    def _load_saved_best_effort(self) -> None:
        try:
            if self._storage_path.is_file():
                plain = dpapi_unprotect(self._storage_path.read_bytes()).decode("utf-8").strip()
                if 8 <= len(plain) <= 256 and not _has_control_chars(plain):
                    cid = f"cred_{secrets.token_hex(12)}"
                    with self._lock:
                        self._handles[cid] = plain
                        self._default_id = cid
                        self._stats["dpapi_loads"] += 1
        except Exception:
            with self._lock:
                self._stats["dpapi_errors"] += 1
            logger.warning("credential_vault.load_failed path=%s", self._storage_path.name)

    def _write_dpapi_atomic_locked(self, cleaned_key: str) -> None:
        blob = dpapi_protect(cleaned_key.encode("utf-8"))
        self._storage_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._storage_path.with_name(f"{self._storage_path.name}.{secrets.token_hex(6)}.tmp")
        try:
            tmp_path.write_bytes(blob)
            verified = dpapi_unprotect(tmp_path.read_bytes()).decode("utf-8")
            if verified != cleaned_key:
                raise RuntimeError("DPAPI read-back verification failed.")
            os.replace(tmp_path, self._storage_path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._stats["dpapi_errors"] += 1
            raise

    def store(self, api_key: str, *, remember: bool = False) -> dict[str, object]:
        """Store an API key in memory, optionally persisting atomically via DPAPI, returning an opaque handle."""
        if not isinstance(api_key, str) or _has_control_chars(api_key):
            raise ValueError("API key must be a printable string without control characters.")
        cleaned = api_key.strip()
        if len(cleaned) < 8 or len(cleaned) > 256 or any(ch.isspace() for ch in cleaned):
            raise ValueError("API key length or format is invalid.")

        with self._lock:
            persisted = False
            if remember:
                self._write_dpapi_atomic_locked(cleaned)
                persisted = True
            else:
                if self._storage_path.exists():
                    try:
                        self._storage_path.unlink()
                    except OSError:
                        pass

            cid = f"cred_{secrets.token_hex(12)}"
            self._handles[cid] = cleaned
            self._default_id = cid
            self._stats["stored"] += 1
            while len(self._handles) > _MAX_VAULT_HANDLES:
                oldest = next(iter(self._handles))
                if oldest == cid:
                    break
                self._handles.pop(oldest, None)
                self._stats["evicted"] += 1

            has_saved = self._storage_path.is_file()

        return {"credential_id": cid, "remembered": persisted, "has_saved": has_saved}

    def resolve(self, credential_id: str | None) -> str | None:
        """Resolve an opaque `credential_id` to its in-memory API key (returns None if unknown)."""
        if not isinstance(credential_id, str) or not credential_id:
            with self._lock:
                self._stats["resolved_misses"] += 1
            return None
        with self._lock:
            val = self._handles.get(credential_id)
            if val is not None:
                self._stats["resolved_hits"] += 1
                return val
            self._stats["resolved_misses"] += 1
            return None

    def status(self) -> dict[str, object]:
        with self._lock:
            return {
                "has_credential": self._default_id is not None,
                "credential_id": self._default_id,
                "has_saved": self._storage_path.is_file(),
            }

    def forget(self) -> dict[str, object]:
        with self._lock:
            self._handles.clear()
            self._default_id = None
            self._stats["forgotten"] += 1
            if self._storage_path.exists():
                try:
                    self._storage_path.unlink()
                except OSError:
                    pass
            has_saved = self._storage_path.is_file()
        return {"cleared": True, "has_saved": has_saved}

    def debug_snapshot(self) -> dict[str, Any]:
        """Return strictly secret-free vault telemetry (never contains key material)."""
        with self._lock:
            return {
                "active_handles": len(self._handles),
                "has_default": self._default_id is not None,
                "has_saved_file": self._storage_path.is_file(),
                "stats": dict(self._stats),
            }

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"[CredentialVault] handles={snap['active_handles']}/{_MAX_VAULT_HANDLES} "
            f"saved={snap['has_saved_file']} stored={s['stored']} "
            f"resolve=(hit:{s['resolved_hits']}, miss:{s['resolved_misses']}) "
            f"forgotten={s['forgotten']} evicted={s['evicted']} dpapi_err={s['dpapi_errors']}"
        )
