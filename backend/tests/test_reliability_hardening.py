"""Automated regression tests for v1.12.4 reliability, security, and coordination hardening."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.browser_ext_bridge import BrowserExtensionBridge
from app.main import runtime
from app.memory_store import MemoryStore
from app.privacy_shield import PrivacyShield
from app.run_manager import ActionLedger, RunManager
from app.schemas import CloseWindowArgs, WindowInfo
from app.uia_worker import UIAWorkerClient


def test_dom_act_sync_prechecks_privacy_shield_before_mutating_dom(tmp_path: Path) -> None:
    """P0-1: `dom_act_sync` must check `get_tab_info` against PrivacyShield BEFORE sending `dom_click`/`dom_type`."""
    shield = PrivacyShield(storage_path=tmp_path / "privacy.json")
    bridge = BrowserExtensionBridge(privacy_shield=shield, token_path=tmp_path / "ext_token.dpapi")

    rpc_calls: list[str] = []

    def _fake_rpc(op: str, params=None, *, timeout_s: float = 4.0):
        rpc_calls.append(op)
        if op == "get_tab_info":
            return {"ok": True, "tab_id": 7, "url": "https://vault.bitwarden.com/#/vault", "title": "Bitwarden"}
        return {"ok": True, "url": "https://vault.bitwarden.com/#/vault"}

    with patch.object(bridge, "call_rpc_sync", side_effect=_fake_rpc):
        with pytest.raises(ValueError, match="Blocked by Privacy Shield"):
            bridge.dom_act_sync("dom_type", tab_id=7, ref="e1", text="secret")

    # Mutating `dom_type` must NEVER have been sent!
    assert rpc_calls == ["get_tab_info"]


def test_sqlite_connections_close_deterministically_on_context_exit(tmp_path: Path) -> None:
    """P0-2: Both `ActionLedger._connect()` and `MemoryStore._connect()` close their SQLite handles on exit."""
    ledger = ActionLedger(db_path=tmp_path / "runs.sqlite3")
    with ledger._connect() as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")

    mem = MemoryStore(db_path=tmp_path / "memory.sqlite3")
    with mem._connect() as mconn:
        assert mconn.execute("SELECT 1").fetchone() == (1,)
    with pytest.raises(sqlite3.ProgrammingError):
        mconn.execute("SELECT 1")


def test_close_window_verifies_dismissal_and_detects_modal_block() -> None:
    """P0-3: `close_window` verifies whether the target actually closed or was blocked by a modal dialog."""
    target = WindowInfo(
        hwnd=9001,
        title="NetMirror - Google Chrome",
        process_name="chrome.exe",
        pid=4242,
        is_active=True,
        is_minimized=False,
        is_maximized=False,
        left=0,
        top=0,
        width=1280,
        height=800,
    )

    # Case 1: Window closes cleanly on second poll
    with (
        patch.object(runtime.controller, "_resolve_window", return_value=target),
        patch("app.win32_controller.user32.PostMessageW", return_value=1),
        patch("app.win32_controller.user32.IsWindow", side_effect=[1, 0]),
        patch("app.win32_controller.user32.IsWindowVisible", return_value=1),
        patch("app.win32_controller.time.sleep", return_value=None),
    ):
        ok_res = runtime.controller.close_window(CloseWindowArgs(title_or_process="chrome.exe"))
    assert ok_res["closed"] is True
    assert ok_res["still_open"] is False
    assert ok_res["blocked_by_dialog"] is False

    # Case 2: Window remains open behind a 'Leave site?' confirmation dialog
    ticks = iter([0.0, 0.2, 1.5])
    with (
        patch.object(runtime.controller, "_resolve_window", return_value=target),
        patch("app.win32_controller.user32.PostMessageW", return_value=1),
        patch("app.win32_controller.user32.IsWindow", return_value=1),
        patch("app.win32_controller.user32.IsWindowVisible", return_value=1),
        patch.object(runtime.controller, "_get_active_hwnd", return_value=9999),
        patch.object(runtime.controller, "_get_window_title", return_value="Leave site?"),
        patch("app.win32_controller.time.monotonic", side_effect=lambda: next(ticks, 2.0)),
        patch("app.win32_controller.time.sleep", return_value=None),
    ):
        blocked_res = runtime.controller.close_window(CloseWindowArgs(title_or_process="chrome.exe"))
    assert blocked_res["closed"] is False
    assert blocked_res["still_open"] is True
    assert blocked_res["blocked_by_dialog"] is True
    assert "still open" in blocked_res["warning"]


def test_browser_ext_bridge_supersede_and_rotate_fail_inflight_rpcs(tmp_path: Path) -> None:
    """P1-1: Reconnecting via `attach()` or calling `rotate_token()` fails orphaned pending RPC futures immediately."""

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        bridge = BrowserExtensionBridge(token_path=tmp_path / "ext_token.dpapi")
        ws1 = MagicMock()
        ws1.close = MagicMock(return_value=asyncio.sleep(0))
        ws2 = MagicMock()
        ws2.close = MagicMock(return_value=asyncio.sleep(0))

        bridge.attach(ws1, loop, browser="chrome", tab_count=2)
        fut1: asyncio.Future[dict] = loop.create_future()
        bridge._pending["req_1"] = fut1

        # Supersede ws1 with ws2 -> fut1 must fail immediately
        bridge.attach(ws2, loop, browser="chrome", tab_count=3)
        assert fut1.done()
        with pytest.raises(RuntimeError, match="reconnected"):
            fut1.result()

        # Rotate token -> fut2 must fail immediately
        fut2: asyncio.Future[dict] = loop.create_future()
        bridge._pending["req_2"] = fut2
        bridge.rotate_token()
        assert fut2.done()
        with pytest.raises(RuntimeError, match="rotated"):
            fut2.result()

    asyncio.run(_run())


def test_send_ws_json_serializes_concurrent_sends() -> None:
    """P1-2: `runtime.send_ws_json` prevents overlapping ASGI `send_json` calls on the same socket."""

    async def _run() -> None:
        active = 0
        max_concurrent = 0
        received: list[int] = []

        class _FakeWs:
            async def send_json(self, payload: dict) -> None:
                nonlocal active, max_concurrent
                active += 1
                max_concurrent = max(max_concurrent, active)
                await asyncio.sleep(0.01)
                received.append(payload["i"])
                active -= 1

        ws = _FakeWs()
        results = await asyncio.gather(*(runtime.send_ws_json(ws, {"i": i}) for i in range(6)))  # type: ignore[arg-type]
        runtime._ws_send_locks.pop(ws, None)  # type: ignore[arg-type]
        assert all(results)
        assert max_concurrent == 1
        assert sorted(received) == [0, 1, 2, 3, 4, 5]

    asyncio.run(_run())


def test_run_manager_bounds_finalized_runs_and_tombstones(tmp_path: Path) -> None:
    """P2-1: `RunManager` evicts old finalized runs and tombstones to prevent unbounded memory growth."""
    rm = RunManager(ledger=ActionLedger(db_path=tmp_path / "runs.sqlite3"))
    rm.MAX_TRACKED_RUNS = 5
    rm.MAX_TOMBSTONES = 4

    for i in range(8):
        lease, err, _ = rm.reserve_mutation(
            owner_id="ws_1",
            request_id=f"req_{i}",
            tool_name="focus_window",
            args_payload={"title_or_process": f"win_{i}"},
        )
        assert err is None and lease is not None
        rm.finalize_lease(lease.run_id, status="succeeded", terminal_result={"ok": True})

    assert len(rm._runs_by_id) <= 5
    assert len(rm._runs_by_request) <= 5

    for i in range(7):
        ok, reason = rm.cancel_run("ws_1", request_id=f"pre_{i}")
        assert ok is True and reason == "tombstone_recorded"
    assert len(rm._cancelled_tombstones) <= 4


def test_uia_worker_closes_pipes_on_kill_and_uses_cold_start_budget() -> None:
    """P2-2: `UIAWorkerClient` closes stdin/stdout pipes on teardown and marks worker warm after first response."""
    client = UIAWorkerClient(read_budget_ms=100, cold_start_budget_s=2.0)
    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    fake_proc.stdin = MagicMock()
    fake_proc.stdout = MagicMock()
    fake_proc.stdout.readline.return_value = '{"ok": true, "elements": []}\n'

    with patch("app.uia_worker.subprocess.Popen", return_value=fake_proc):
        res = client.discover(scope="active_window")
    assert res["ok"] is True
    assert client._warm is True

    client.close()
    assert client._warm is False
    fake_proc.stdin.close.assert_called_once()
    fake_proc.stdout.close.assert_called_once()
    fake_proc.kill.assert_called_once()
