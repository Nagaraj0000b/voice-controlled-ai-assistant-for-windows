"""Isolated COM UIA discovery worker with bounded read budget and restart watchdog (Phase 3).

Separates UIA discovery cleanly from invocation:
- Runs COM `UIAutomationCore.dll` reads in a dedicated child process (`python -m app.uia_worker`)
  so hanging third-party accessibility trees can NEVER deadlock the FastAPI/bridge process.
- Enforces a strict read timeout (default 150 ms; configurable) and restarts hung workers cleanly.
- Never falls back to blind clicking on an ambiguous Invoke failure.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from typing import Any


class UIAWorkerClient:
    """Bounded-budget client communicating with an isolated UIA discovery subprocess."""

    def __init__(self, *, read_budget_ms: int = 150, cold_start_budget_s: float = 2.5) -> None:
        self._budget_s = max(0.05, read_budget_ms / 1000.0)
        self._cold_start_budget_s = max(self._budget_s, cold_start_budget_s)
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._warm: bool = False

    def _ensure_proc(self) -> tuple[subprocess.Popen[str], bool]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc, False
        self._warm = False
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "app.uia_worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            shell=False,
        )
        return self._proc, True

    def _kill_proc(self) -> None:
        proc = self._proc
        self._proc = None
        self._warm = False
        if proc is not None:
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

    def discover(
        self,
        *,
        scope: str = "active_window",
        filter_query: str | None = None,
        max_elements: int = 35,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Run bounded read-only UIA discovery in the isolated COM worker."""
        budget = timeout_s if timeout_s is not None else self._budget_s
        req = {
            "op": "discover",
            "scope": scope,
            "filter_query": filter_query,
            "max_elements": max_elements,
        }
        with self._lock:
            proc, freshly_spawned = self._ensure_proc()
            effective_budget = max(budget, self._cold_start_budget_s) if (freshly_spawned or not self._warm) else budget
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(json.dumps(req) + "\n")
                proc.stdin.flush()
            except Exception:
                self._kill_proc()
                return {"ok": False, "error": "uia_worker_write_failed", "elements": []}

            result_box: dict[str, Any] = {}

            def _reader() -> None:
                try:
                    line = proc.stdout.readline()  # type: ignore[union-attr]
                    if line:
                        result_box["data"] = json.loads(line)
                except Exception as exc:
                    result_box["error"] = str(exc)

            t = threading.Thread(target=_reader, daemon=True)
            t.start()
            t.join(timeout=effective_budget)
            if t.is_alive():
                # Watchdog kills hung COM worker cleanly without ever replaying a mutation!
                self._kill_proc()
                return {"ok": False, "error": "uia_read_timeout", "elements": []}
            if "data" in result_box:
                self._warm = True
                return result_box["data"]
            self._kill_proc()
            return {"ok": False, "error": result_box.get("error", "uia_empty_response"), "elements": []}

    def close(self) -> None:
        with self._lock:
            self._kill_proc()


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
            if req.get("op") == "discover":
                data = ctrl.inspect_ui(
                    InspectUiArgs(
                        scope=req.get("scope", "active_window"),
                        filter_query=req.get("filter_query"),
                        max_elements=int(req.get("max_elements", 35)),
                    )
                )
                out = {"ok": True, "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2), **data}
            else:
                out = {"ok": False, "error": f"Unknown op: {req.get('op')}", "elements": []}
        except Exception as exc:
            out = {"ok": False, "error": str(exc), "elements": []}
        sys.stdout.write(json.dumps(out, ensure_ascii=True) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    _worker_main()
