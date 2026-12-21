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
