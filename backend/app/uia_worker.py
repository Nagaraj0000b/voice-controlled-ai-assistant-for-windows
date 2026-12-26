"""Isolated COM UIA discovery worker with bounded read budget and restart watchdog (Phase 3).

Separates UIA discovery cleanly from invocation:
- Runs COM `UIAutomationCore.dll` reads in a dedicated child process (`python -m app.uia_worker`)
  with `CREATE_NO_WINDOW` so hanging third-party accessibility trees never deadlock the bridge.
- Enforces a strict read timeout (default 150 ms; configurable) and restarts hung/dead workers
  cleanly while closing all stdin/stdout pipes to prevent handle leaks.
- Never falls back to blind clicking on an ambiguous Invoke failure.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)


class UIAWorkerClient:
    """Bounded-budget client communicating with an isolated UIA discovery subprocess."""

    def __init__(self, *, read_budget_ms: int = 150, cold_start_budget_s: float = 2.5) -> None:
        self._budget_s = max(0.05, float(read_budget_ms) / 1000.0)
        self._cold_start_budget_s = max(self._budget_s, float(cold_start_budget_s))
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._warm: bool = False
        self._stats: dict[str, int | float] = {
            "calls": 0,
            "ok": 0,
            "timeouts": 0,
            "spawns": 0,
            "kills": 0,
            "errors": 0,
            "total_ms": 0.0,
            "max_ms": 0.0,
        }

    def __enter__(self) -> "UIAWorkerClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _ensure_proc(self) -> tuple[subprocess.Popen[str], bool]:
        if self._proc is not None:
            if self._proc.poll() is None:
                return self._proc, False
            # Clean up dead child pipes before spawning replacement (prevents handle leaks).
            self._kill_proc()
        self._warm = False
        kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "text": True,
            "bufsize": 1,
            "shell": False,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen([sys.executable, "-m", "app.uia_worker"], **kwargs)
        self._stats["spawns"] += 1
        return self._proc, True

    def _kill_proc(self) -> None:
        proc = self._proc
        self._proc = None
        self._warm = False
        if proc is not None:
            self._stats["kills"] += 1
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except Exception:
                pass

    def _record_latency_locked(self, started: float) -> None:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        self._stats["total_ms"] += elapsed_ms
        if elapsed_ms > self._stats["max_ms"]:
            self._stats["max_ms"] = elapsed_ms

    def discover(
        self,
        *,
        scope: str = "active_window",
        filter_query: str | None = None,
        max_elements: int = 35,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Run bounded read-only UIA discovery in the isolated COM worker."""
        started = time.perf_counter()
        budget = max(0.05, float(timeout_s)) if timeout_s is not None else self._budget_s
        req = {
            "op": "discover",
            "scope": scope,
            "filter_query": filter_query,
            "max_elements": max(1, int(max_elements)),
        }
        with self._lock:
            self._stats["calls"] += 1
            try:
                proc, freshly_spawned = self._ensure_proc()
            except Exception as exc:
                self._stats["errors"] += 1
                self._record_latency_locked(started)
                logger.warning("uia_worker.spawn_failed error=%s", exc)
                return {"ok": False, "error": "uia_worker_spawn_failed", "elements": []}

            effective_budget = max(budget, self._cold_start_budget_s) if (freshly_spawned or not self._warm) else budget
            if proc.stdin is None or proc.stdout is None:
                self._kill_proc()
                self._stats["errors"] += 1
                self._record_latency_locked(started)
                return {"ok": False, "error": "uia_worker_pipes_missing", "elements": []}

            try:
                proc.stdin.write(json.dumps(req, ensure_ascii=True) + "\n")
                proc.stdin.flush()
            except Exception:
                self._kill_proc()
                self._stats["errors"] += 1
                self._record_latency_locked(started)
                return {"ok": False, "error": "uia_worker_write_failed", "elements": []}

            result_box: dict[str, Any] = {}
            stdout = proc.stdout

            def _reader() -> None:
                try:
                    line = stdout.readline()
                    if line:
                        parsed = json.loads(line)
                        if isinstance(parsed, dict):
                            result_box["data"] = parsed
                        else:
                            result_box["error"] = f"uia_malformed_response:{type(parsed).__name__}"
                except Exception as exc:
                    result_box["error"] = str(exc)

            t = threading.Thread(target=_reader, name="uia-worker-read", daemon=True)
            t.start()
            t.join(timeout=effective_budget)
            if t.is_alive():
                # Watchdog kills hung COM worker cleanly without ever replaying a mutation!
                self._kill_proc()
                t.join(timeout=0.05)
                self._stats["timeouts"] += 1
                self._record_latency_locked(started)
                logger.warning("uia_worker.read_timeout budget_s=%.2f", effective_budget)
                return {"ok": False, "error": "uia_read_timeout", "elements": []}

            if "data" in result_box:
                self._warm = True
                self._stats["ok"] += 1
                self._record_latency_locked(started)
                return result_box["data"]

            self._kill_proc()
            self._stats["errors"] += 1
            self._record_latency_locked(started)
            return {"ok": False, "error": result_box.get("error", "uia_empty_response"), "elements": []}

    def close(self) -> None:
        with self._lock:
            self._kill_proc()

    def debug_snapshot(self) -> dict[str, Any]:
        with self._lock:
            calls = int(self._stats["calls"])
            total_ms = float(self._stats["total_ms"])
            return {
                "alive": bool(self._proc is not None and self._proc.poll() is None),
                "warm": self._warm,
                "budget_ms": round(self._budget_s * 1000.0, 1),
                "cold_start_budget_s": self._cold_start_budget_s,
                "avg_ms": round(total_ms / calls, 2) if calls else 0.0,
                "stats": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in self._stats.items()},
            }

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"[UIAWorker] alive={snap['alive']} warm={snap['warm']} calls={s['calls']} ok={s['ok']} "
            f"timeouts={s['timeouts']} errors={s['errors']} spawns={s['spawns']} kills={s['kills']} "
            f"avg={snap['avg_ms']}ms max={s['max_ms']}ms"
        )


def _worker_main() -> None:
    """Subprocess entrypoint serving read-only UIA discovery requests over stdin/stdout JSONL."""
    from .desktop_session import attach_thread_to_input_desktop, ensure_dpi_awareness
    from .schemas import InspectUiArgs
    from .win32_controller import Win32Controller

    ensure_dpi_awareness()
    attach_thread_to_input_desktop()
    ctrl = Win32Controller()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        t0 = time.perf_counter()
        try:
            req = json.loads(line)
            if isinstance(req, dict) and req.get("op") == "discover":
                data = ctrl.inspect_ui(
                    InspectUiArgs(
                        scope=req.get("scope", "active_window"),
                        filter_query=req.get("filter_query"),
                        max_elements=int(req.get("max_elements", 35)),
                    )
                )
                out = {"ok": True, "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2), **data}
            else:
                out = {"ok": False, "error": f"Unknown op: {req.get('op') if isinstance(req, dict) else type(req).__name__}", "elements": []}
        except Exception as exc:
            out = {"ok": False, "error": str(exc), "elements": []}
        sys.stdout.write(json.dumps(out, ensure_ascii=True, default=str) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    _worker_main()
