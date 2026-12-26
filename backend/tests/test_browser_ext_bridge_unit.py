"""Offline unit tests for BrowserExtensionBridge concurrency, send serialization, deadlock guard, and telemetry."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.browser_ext_bridge import BrowserExtensionBridge


def test_bridge_serializes_concurrent_send_json_and_resolves_all_rpcs(tmp_path: Path) -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        bridge = BrowserExtensionBridge(token_path=tmp_path / "ext_token.dpapi")
        active_sends = 0
        max_concurrent_sends = 0

        class _FakeWs:
            async def send_json(self, payload: dict) -> None:
                nonlocal active_sends, max_concurrent_sends
                active_sends += 1
                max_concurrent_sends = max(max_concurrent_sends, active_sends)
                await asyncio.sleep(0.005)
                active_sends -= 1
                bridge.resolve_rpc({"id": payload["id"], "ok": True, "op": payload["op"]})

            async def close(self, code: int = 1000) -> None:
                pass

        bridge.attach(_FakeWs(), loop, browser="chrome", tab_count=1)  # type: ignore[arg-type]
        results = await asyncio.gather(*(bridge.call_rpc(f"op_{i}") for i in range(6)))
        assert max_concurrent_sends == 1
        assert all(r["ok"] is True for r in results)

        # Calling call_rpc_sync on the SAME event loop thread fails fast instead of deadlocking!
        with pytest.raises(RuntimeError, match="event loop thread"):
            bridge.call_rpc_sync("list_tabs")

        snap = bridge.debug_snapshot()
        assert snap["stats"]["rpc_sent"] == 6
        assert snap["stats"]["rpc_ok"] == 6
        assert snap["pending_rpcs"] == 0
        assert bridge.get_pairing_token() not in str(snap)
        assert "[BrowserExtBridge]" in bridge.format_debug_report()

    asyncio.run(_run())


def test_bridge_supersede_detach_rotate_and_timeout_clean_pending_futures(tmp_path: Path) -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        bridge = BrowserExtensionBridge(token_path=tmp_path / "ext_token.dpapi")

        class _SilentWs:
            async def send_json(self, _payload: dict) -> None:
                pass

            async def close(self, code: int = 1000) -> None:
                pass

        ws1, ws2 = _SilentWs(), _SilentWs()
        bridge.attach(ws1, loop, browser="chrome", tab_count=2)  # type: ignore[arg-type]

        # Timeout cleans _pending cleanly
        with pytest.raises(asyncio.TimeoutError):
            await bridge.call_rpc("hang_op", timeout_s=0.05)
        assert bridge.debug_snapshot()["pending_rpcs"] == 0
        assert bridge.debug_snapshot()["stats"]["rpc_timeouts"] == 1

        # Superseding ws1 fails in-flight future with "reconnected"
        f1 = loop.create_future()
        bridge._pending["r1"] = f1
        bridge.attach(ws2, loop, browser="edge", tab_count=3)  # type: ignore[arg-type]
        assert f1.done()
        with pytest.raises(RuntimeError, match="reconnected"):
            f1.result()

        # Rotating token fails in-flight future with "rotated" and invalidates old token
        old_tok = bridge.get_pairing_token()
        f2 = loop.create_future()
        bridge._pending["r2"] = f2
        new_tok = bridge.rotate_token()
        assert new_tok != old_tok and bridge.verify_token(old_tok) is False and bridge.verify_token(new_tok) is True
        with pytest.raises(RuntimeError, match="rotated"):
            f2.result()

    asyncio.run(_run())


def test_bridge_dom_act_privacy_precheck_blocks_before_mutation(tmp_path: Path) -> None:
    class _FakeShield:
        def is_url_blocked(self, url: str):
            return ("bitwarden.com" in url, "blocked_domain" if "bitwarden.com" in url else None)

    bridge = BrowserExtensionBridge(privacy_shield=_FakeShield(), token_path=tmp_path / "ext_token.dpapi")  # type: ignore[arg-type]
    sent_ops: list[str] = []

    def _fake_rpc(op: str, params=None, *, timeout_s: float = 4.0):
        sent_ops.append(op)
        return {"ok": True, "url": "https://vault.bitwarden.com/#/vault"}

    bridge.call_rpc_sync = _fake_rpc  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="Privacy Shield"):
        bridge.dom_act_sync("dom_type", tab_id=1, ref="e1", text="secret")
    assert sent_ops == ["get_tab_info"]
    assert bridge.debug_snapshot()["stats"]["privacy_blocks"] == 1
