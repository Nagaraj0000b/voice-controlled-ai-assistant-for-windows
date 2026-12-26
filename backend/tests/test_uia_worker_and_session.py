"""Unit tests for UIAWorkerClient pipe cleanup, timeout watchdog, malformed JSON, and desktop_session."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

from app.desktop_session import attach_thread_to_input_desktop, ensure_dpi_awareness, get_desktop_session_debug_snapshot
from app.uia_worker import UIAWorkerClient


def test_uia_worker_closes_pipes_restarts_dead_child_and_handles_malformed_json() -> None:
    p1 = MagicMock()
    p1.poll.return_value = None
    p1.stdin = MagicMock()
    p1.stdout = MagicMock()
    p1.stdout.readline.return_value = '{"ok": true, "elements": [{"name": "OK"}]}\n'

    p2 = MagicMock()
    p2.poll.return_value = None
    p2.stdin = MagicMock()
    p2.stdout = MagicMock()
    p2.stdout.readline.return_value = "[1, 2, 3]\n"  # non-dict JSON -> rejected cleanly!

    with patch("app.uia_worker.subprocess.Popen", side_effect=[p1, p2]):
        with UIAWorkerClient(read_budget_ms=100, cold_start_budget_s=0.5) as client:
            r1 = client.discover(scope="active_window")
            assert r1["ok"] is True and client._warm is True

            # Simulate p1 crashing between calls -> _ensure_proc must close p1 pipes before spawning p2
            p1.poll.return_value = 1
            r2 = client.discover(scope="active_window")
            assert r2["ok"] is False and "uia_malformed_response" in r2["error"]
            p1.stdin.close.assert_called_once()
            p1.stdout.close.assert_called_once()
            p2.kill.assert_called_once()
            assert "[UIAWorker]" in client.format_debug_report()
            snap = client.debug_snapshot()
            assert snap["stats"]["spawns"] == 2
            assert snap["stats"]["ok"] == 1
            assert snap["stats"]["errors"] == 1


def test_uia_worker_kills_hung_process_on_timeout_and_handles_spawn_error() -> None:
    unblock = threading.Event()
    hung = MagicMock()
    hung.poll.return_value = None
    hung.stdin = MagicMock()
    hung.stdout = MagicMock()
    hung.stdout.readline.side_effect = lambda: (unblock.wait(timeout=1.0), "")[1]
    hung.kill.side_effect = lambda: unblock.set()

    with patch("app.uia_worker.subprocess.Popen", return_value=hung):
        client = UIAWorkerClient(read_budget_ms=50, cold_start_budget_s=0.06)
        t0 = time.perf_counter()
        res = client.discover(timeout_s=0.06)
        elapsed = time.perf_counter() - t0
        assert res["ok"] is False and res["error"] == "uia_read_timeout"
        assert elapsed < 0.5
        hung.kill.assert_called_once()
        assert client.debug_snapshot()["stats"]["timeouts"] == 1

    with patch("app.uia_worker.subprocess.Popen", side_effect=OSError("spawn denied")):
        client2 = UIAWorkerClient()
        res2 = client2.discover()
        assert res2["ok"] is False and res2["error"] == "uia_worker_spawn_failed"


def test_desktop_session_safe_non_windows_and_cached_dpi() -> None:
    ensure_dpi_awareness()
    attach_thread_to_input_desktop()
    snap = get_desktop_session_debug_snapshot()
    assert snap["dpi_attempted"] is True
    assert snap["stats"]["attach_calls"] >= 1
