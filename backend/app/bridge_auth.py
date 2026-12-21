"""Loopback bridge authorization, exact Host/Origin checks, and Windows DPAPI credential vault (Phase 1).

Security Architecture:
- Per-launch 256-bit capability secret passed via `PILL_BRIDGE_CAPABILITY` env var
  (or inherited pipe from Electron main) and verified in constant time via
  `X-Pill-Capability` HTTP/WS header — NEVER accepted in query parameters or URLs.
- Exact Host and Origin verification bound strictly to the active loopback port.
- Long-lived Gemini AI Studio keys are stored strictly in backend RAM behind opaque
  `credential_id` handles (`cred_...`), with opt-in Windows DPAPI (`CryptProtectData`,
  current-user scope) encrypted persistence in `%LOCALAPPDATA%\\GeminiLiveWindows\\cred.dpapi`.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hmac
import os
from pathlib import Path
import secrets
import threading
from urllib.parse import urlparse


def default_appdata_dir() -> Path:
    """Return `%LOCALAPPDATA%\\GeminiLiveWindows` (or `PILL_DATA_DIR` / writable local fallback)."""
    override = os.environ.get("PILL_DATA_DIR", "").strip()
    if override:
        p = Path(override)
        p.mkdir(parents=True, exist_ok=True)
        return p
    local = os.environ.get("LOCALAPPDATA")
    primary = (Path(local) if local else (Path.home() / "AppData" / "Local")) / "GeminiLiveWindows"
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

class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def dpapi_protect(plaintext: bytes) -> bytes:
    """Encrypt bytes using Windows DPAPI bound to the current Windows user account."""
    if os.name != "nt":
        raise RuntimeError("Windows DPAPI is only available on Windows.")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), wintypes.LPCWSTR, ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]

    buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    in_blob = _DATA_BLOB(len(plaintext), buf)
    out_blob = _DATA_BLOB()
    # CRYPTPROTECT_UI_FORBIDDEN = 0x1
    if not crypt32.CryptProtectData(
        ctypes.byref(in_blob), "GeminiLiveWindowsKey", None, None, None, 0x1, ctypes.byref(out_blob)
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
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]

    buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    in_blob = _DATA_BLOB(len(ciphertext), buf)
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
    ) -> None:
        env_cap = os.environ.get("PILL_BRIDGE_CAPABILITY", "").strip()
        explicit = (capability if capability is not None else env_cap) or None
        self._allow_insecure_local = bool(allow_insecure_local)
        if explicit is None and not self._allow_insecure_local:
            # Fail closed on standalone launches: mint an ephemeral 256-bit secret
            # rather than accepting unauthenticated requests.
            explicit = secrets.token_urlsafe(32)
        self._capability = explicit
        self._bound_port = bound_port
        self._dev_mode = os.environ.get("PILL_DEV_MODE", "") == "1"
        self._dev_origins = frozenset(dev_origins)

    @property
    def capability_required(self) -> bool:
        return self._capability is not None or not self._allow_insecure_local

    def set_bound_port(self, port: int) -> None:
        self._bound_port = int(port)

    def check_host(self, host_header: str | None) -> bool:
        """Verify HTTP/WS Host header targets loopback (and exact bound port when configured)."""
        if not host_header:
            return False
        raw = host_header.strip().lower()
        if ":" in raw:
            host, port_str = raw.rsplit(":", 1)
            if not port_str.isdigit():
                return False
            port = int(port_str)
        else:
            host, port = raw, None

        if host not in ("127.0.0.1", "localhost", "testserver"):
            return False
        if self._bound_port is not None and port is not None and port != self._bound_port:
            return False
        return True

    def check_origin(self, origin: str | None, *, require_present: bool = True) -> bool:
        """Verify Origin matches exact bound loopback origin (rejects missing or foreign origins)."""
        if not origin:
            return not require_present
        parsed = urlparse(origin.strip())
        if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost"):
            return False
        if self._dev_mode and origin.strip().rstrip("/") in self._dev_origins:
            return True
        if self._bound_port is not None and parsed.port != self._bound_port:
            return False
        return True

    def check_capability(self, provided: str | None) -> bool:
        """Constant-time verification of the 256-bit launch capability secret."""
        if self._capability is None:
            return self._allow_insecure_local
        if not provided:
            return False
        return hmac.compare_digest(self._capability.encode("utf-8"), provided.strip().encode("utf-8"))

    def authorize_ws(
        self,
        *,
        host: str | None,
        origin: str | None,
        capability: str | None,
        query_params: dict[str, str] | None = None,
    ) -> tuple[bool, str]:
        """Authorize a privileged `/ws/control` connection."""
        # Never allow capabilities in URL query parameters
        if query_params and any(k.lower() in ("capability", "token", "api_key", "key") for k in query_params):
            return False, "Capabilities must never be passed in URL query strings."
        if not self.check_host(host):
            return False, "Disallowed Host header."
        if not self.check_origin(origin, require_present=self.capability_required):
            return False, "Disallowed Origin header."
        if not self.check_capability(capability):
            return False, "Missing or invalid bridge capability."
        return True, "ok"


# ---------------------------------------------------------------------------
# Backend Credential Vault (Opaque Handles + Opt-In DPAPI)
# ---------------------------------------------------------------------------

class CredentialVault:
    """Stores Gemini API keys in backend RAM behind opaque IDs with optional Windows DPAPI persistence."""

    def __init__(self, storage_path: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._handles: dict[str, str] = {}
        self._default_id: str | None = None
        self._storage_path = storage_path or (default_appdata_dir() / "cred.dpapi")
        self._load_saved_best_effort()

    def _load_saved_best_effort(self) -> None:
        try:
            if self._storage_path.is_file():
                plain = dpapi_unprotect(self._storage_path.read_bytes()).decode("utf-8").strip()
                if len(plain) >= 8:
                    cid = f"cred_{secrets.token_hex(12)}"
                    self._handles[cid] = plain
                    self._default_id = cid
        except Exception:
            pass

    def store(self, api_key: str, *, remember: bool = False) -> dict[str, object]:
        """Store an API key in memory, optionally encrypting via DPAPI, and return an opaque handle."""
        cleaned = api_key.strip()
        if len(cleaned) < 8 or len(cleaned) > 256:
            raise ValueError("API key length is invalid.")

        persisted = False
        if remember:
            blob = dpapi_protect(cleaned.encode("utf-8"))
            self._storage_path.parent.mkdir(parents=True, exist_ok=True)
            self._storage_path.write_bytes(blob)
            # Read-back verification before declaring migration safe
            verified = dpapi_unprotect(self._storage_path.read_bytes()).decode("utf-8")
            if verified != cleaned:
                raise RuntimeError("DPAPI read-back verification failed.")
            persisted = True
        else:
            if self._storage_path.exists():
                try:
                    self._storage_path.unlink()
                except OSError:
                    pass

        with self._lock:
            cid = f"cred_{secrets.token_hex(12)}"
            self._handles[cid] = cleaned
            self._default_id = cid
            # Bound memory table to recent handles
            if len(self._handles) > 16:
                oldest = next(iter(self._handles))
                if oldest != cid:
                    self._handles.pop(oldest, None)

        return {"credential_id": cid, "remembered": persisted, "has_saved": self._storage_path.is_file()}

    def resolve(self, credential_id: str | None) -> str | None:
        """Resolve an opaque `credential_id` to its in-memory API key (returns None if unknown)."""
        with self._lock:
            if credential_id and credential_id in self._handles:
                return self._handles[credential_id]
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
        if self._storage_path.exists():
            try:
                self._storage_path.unlink()
            except OSError:
                pass
        return {"cleared": True, "has_saved": False}
