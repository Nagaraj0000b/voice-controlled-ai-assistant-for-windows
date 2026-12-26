"""Phase 1 tests: bridge capability auth, exact Host/Origin enforcement, and Windows DPAPI vault."""

from __future__ import annotations

import os
from pathlib import Path

from app.bridge_auth import BridgeAuthorizer, CredentialVault, dpapi_protect, dpapi_unprotect


def test_bridge_authorizer_host_origin_capability_and_no_query_secret() -> None:
    auth = BridgeAuthorizer(capability="cap_secret_256bit_token_value", bound_port=8765)

    # Rejects capability in query params even if headers are valid
    ok_q, msg_q = auth.authorize_ws(
        host="127.0.0.1:8765",
        origin="http://127.0.0.1:8765",
        capability="cap_secret_256bit_token_value",
        query_params={"token": "leaked"},
    )
    assert ok_q is False and "query" in msg_q.lower()

    # Rejects missing Origin, wrong port, or evil Origin
    assert auth.authorize_ws(host="127.0.0.1:8765", origin=None, capability="cap_secret_256bit_token_value")[0] is False
    assert auth.authorize_ws(host="127.0.0.1:8765", origin="http://127.0.0.1:9999", capability="cap_secret_256bit_token_value")[0] is False
    assert auth.authorize_ws(host="127.0.0.1:8765", origin="https://evil.example", capability="cap_secret_256bit_token_value")[0] is False

    # Rejects wrong capability
    assert auth.authorize_ws(host="127.0.0.1:8765", origin="http://127.0.0.1:8765", capability="wrong")[0] is False

    # Accepts exact Host + exact Origin + exact capability
    ok_good, _ = auth.authorize_ws(
        host="127.0.0.1:8765",
        origin="http://127.0.0.1:8765",
        capability="cap_secret_256bit_token_value",
    )
    assert ok_good is True


def test_bridge_authorizer_fails_closed_when_env_unset(monkeypatch) -> None:
    """Standalone backend without PILL_BRIDGE_CAPABILITY must fail closed."""
    monkeypatch.delenv("PILL_BRIDGE_CAPABILITY", raising=False)
    auth = BridgeAuthorizer(bound_port=8765)
    assert auth.capability_required is True
    assert auth.check_capability(None) is False
    assert auth.check_capability("") is False
    assert auth.check_capability("wrong_secret") is False
    assert auth.authorize_ws(host="127.0.0.1:8765", origin=None, capability=None)[0] is False


def test_dpapi_credential_vault_roundtrip_and_forget(tmp_path: Path) -> None:
    if os.name == "nt":
        ct = dpapi_protect(b"AIzaSyTestDpapiSecret123456")
        assert b"AIzaSyTestDpapiSecret" not in ct
        assert dpapi_unprotect(ct) == b"AIzaSyTestDpapiSecret123456"

    vault_file = tmp_path / "cred.dpapi"
    vault = CredentialVault(storage_path=vault_file)
    info = vault.store("AIzaSyTestVaultKey987654321", remember=(os.name == "nt"))
    cid = str(info["credential_id"])
    assert cid.startswith("cred_")
    assert vault.resolve(cid) == "AIzaSyTestVaultKey987654321"
    assert vault.resolve("cred_nonexistent") is None

    if os.name == "nt":
        assert vault_file.is_file()
        assert b"AIzaSyTestVaultKey" not in vault_file.read_bytes()
        # Reload from disk into a fresh vault instance
        vault2 = CredentialVault(storage_path=vault_file)
        st = vault2.status()
        assert st["has_credential"] is True and st["has_saved"] is True
        assert vault2.resolve(str(st["credential_id"])) == "AIzaSyTestVaultKey987654321"

    vault.forget()
    assert vault.resolve(cid) is None
    assert not vault_file.exists()


def test_bridge_authorizer_rejects_malformed_host_origin_ipv6_and_redacts_telemetry() -> None:
    secret_cap = "cap_super_secret_256bit_never_log_this"
    auth = BridgeAuthorizer(capability=secret_cap, bound_port=8765, debug_mode=True)

    # Malformed Origin ports (out of range / non-numeric) MUST return False, NOT raise ValueError!
    for bad_origin in (
        "http://127.0.0.1:99999",
        "http://127.0.0.1:abc",
        "http://user:pass@127.0.0.1:8765",
        "http://127.0.0.1:8765/evil",
        "http://127.0.0.1:8765?q=1",
        "http://127.0.0.1:8765#frag",
        "http://127.0.0.1:8765\r\nX-Injected: 1",
    ):
        assert auth.check_origin(bad_origin) is False, bad_origin

    # Malformed Host headers rejected; valid IPv6 loopback accepted
    for bad_host in ("127.0.0.1:99999", "127.0.0.1:08765", "127.0.0.1:8765\r\n", "evil@127.0.0.1:8765", "[::1]:9999"):
        assert auth.check_host(bad_host) is False, bad_host
    assert auth.check_host("[::1]:8765") is True
    assert auth.check_origin("http://[::1]:8765") is True

    # Non-string capability or extended query secret names rejected cleanly
    assert auth.check_capability(12345) is False  # type: ignore[arg-type]
    for qk in ("access_token", "x-pill-capability", "auth", "secret"):
        ok, _ = auth.authorize_ws(
            host="127.0.0.1:8765",
            origin="http://127.0.0.1:8765",
            capability=secret_cap,
            query_params={qk: "leaked"},
        )
        assert ok is False, qk

    # Valid IPv6 WS handshake succeeds
    assert auth.authorize_ws(host="[::1]:8765", origin="http://[::1]:8765", capability=secret_cap) == (True, "ok")

    snap = auth.debug_snapshot()
    report = auth.format_debug_report()
    assert snap["stats"]["ws_allowed"] == 1
    assert snap["stats"]["ws_rejected_query_secret"] == 4
    assert "[BridgeAuthorizer]" in report
    # Secret invariant: capability must NEVER appear in debug telemetry or report
    assert secret_cap not in str(snap)
    assert secret_cap not in report


def test_credential_vault_validation_eviction_and_secret_free_telemetry(tmp_path: Path) -> None:
    vault = CredentialVault(storage_path=tmp_path / "cred.dpapi")

    # Rejects control chars, embedded whitespace, non-strings, and invalid lengths
    for bad_key in ("short", "key with spaces 1234", "AIzaSyValidKey\r\nEvil", 123456789):
        try:
            vault.store(bad_key)  # type: ignore[arg-type]
            assert False, f"Expected ValueError for {bad_key!r}"
        except ValueError:
            pass

    # Bounded handle eviction (> 16 handles)
    cids = [str(vault.store(f"AIzaSyVaultTestKey_{i:02d}_abcdef")["credential_id"]) for i in range(20)]
    assert vault.resolve(cids[0]) is None  # oldest evicted
    assert vault.resolve(cids[-1]) == "AIzaSyVaultTestKey_19_abcdef"
    assert vault.resolve(123) is None  # type: ignore[arg-type]

    snap = vault.debug_snapshot()
    report = vault.format_debug_report()
    assert snap["active_handles"] == 16
    assert snap["stats"]["evicted"] == 4
    assert "[CredentialVault]" in report
    # Secret invariant: NO key material anywhere in telemetry!
    assert "AIzaSyVaultTestKey" not in str(snap)
    assert "AIzaSyVaultTestKey" not in report
