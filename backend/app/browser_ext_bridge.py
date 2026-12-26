"""Authenticated loopback WebSocket bridge for the MV3 Browser Companion Extension (v1.1.0).

Security & Reliability:
- Uses a random 256-bit pairing token stored atomically via Windows DPAPI (`ext_token.dpapi`),
  compared with `hmac.compare_digest` on the `/ws/browser-ext` handshake.
- Refuses DOM inspection/interaction on any URL blocked by `PrivacyShield` (password
  managers, internal browser pages, custom blocked domains) via pre-check + post-check.
- Serializes concurrent `ws.send_json(...)` frames per socket via an `asyncio.Lock` and
  eliminates attach/detach races before pending future registration.
- Detects same-loop deadlock calls in `call_rpc_sync` and fails fast with a clear error.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
from pathlib import Path
import secrets
import threading
import time
from typing import TYPE_CHECKING, Any
import uuid

from .bridge_auth import default_appdata_dir, dpapi_protect, dpapi_unprotect

if TYPE_CHECKING:
    from fastapi import WebSocket
    from .privacy_shield import PrivacyShield

logger = logging.getLogger(__name__)


class BrowserExtensionBridge:
    """Manages the authenticated local MV3 browser extension connection and RPC futures."""

    def __init__(
        self,
        *,
        privacy_shield: PrivacyShield | None = None,
        token_path: Path | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._privacy_shield = privacy_shield
        self._token_path = token_path or (default_appdata_dir() / "ext_token.dpapi")
        self._token = self._load_or_create_token()
        self._ws: WebSocket | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws_send_lock: asyncio.Lock | None = None
        self._browser: str = ""
        self._tab_count: int = 0
        self._ext_version: str = ""
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._stats: dict[str, int | float] = {
            "attaches": 0,
            "detaches": 0,
            "token_rotations": 0,
            "rpc_sent": 0,
            "rpc_ok": 0,
            "rpc_timeouts": 0,
            "rpc_errors": 0,
            "privacy_blocks": 0,
            "total_rpc_ms": 0.0,
            "max_rpc_ms": 0.0,
        }

    def _load_or_create_token(self) -> str:
        try:
            if self._token_path.is_file():
                plain = dpapi_unprotect(self._token_path.read_bytes()).decode("utf-8").strip()
                if len(plain) >= 24:
                    return plain
        except Exception:
            pass
        return self._generate_and_persist_token()

    def _generate_and_persist_token(self) -> str:
        tok = secrets.token_urlsafe(32)
        try:
            blob = dpapi_protect(tok.encode("utf-8"))
            self._token_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._token_path.with_name(f"{self._token_path.name}.{secrets.token_hex(6)}.tmp")
            try:
                tmp_path.write_bytes(blob)
                os.replace(tmp_path, self._token_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
        except Exception:
            pass
        return tok

    def get_pairing_token(self) -> str:
        """Return the active loopback pairing token (only exposed on authenticated localhost endpoints)."""
        with self._lock:
            return self._token

    @staticmethod
    def _fail_futures(
        futures: list[asyncio.Future[dict[str, Any]]],
        loop: asyncio.AbstractEventLoop | None,
        message: str,
    ) -> None:
        """Fail in-flight RPC futures thread-safely on their owning event loop."""
        if not futures:
            return

        def _apply() -> None:
            for fut in futures:
                if not fut.done():
                    fut.set_exception(RuntimeError(message))

        if loop is not None and not loop.is_closed():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                _apply()
            else:
                try:
                    loop.call_soon_threadsafe(_apply)
                except RuntimeError:
                    _apply()
        else:
            _apply()

    @staticmethod
    def _schedule_ws_close(ws: Any, loop: asyncio.AbstractEventLoop | None, code: int) -> None:
        if ws is None or loop is None or loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(ws.close(code=code), loop)
        except Exception:
            pass

    def rotate_token(self) -> str:
        """Rotate the pairing token, drop any existing extension socket, and fail in-flight RPCs."""
        with self._lock:
            self._token = self._generate_and_persist_token()
            tok = self._token
            ws = self._ws
            loop = self._loop
            self._ws = None
            self._loop = None
            self._ws_send_lock = None
            self._browser = ""
            self._tab_count = 0
            self._ext_version = ""
            pending = list(self._pending.values())
            self._pending.clear()
            self._stats["token_rotations"] += 1
        self._fail_futures(pending, loop, "Browser Companion Extension token rotated.")
        self._schedule_ws_close(ws, loop, code=4401)
        return tok

    def verify_token(self, candidate: str) -> bool:
        """Constant-time validation of the extension pairing token."""
        if not candidate or not isinstance(candidate, str):
            return False
        with self._lock:
            expected = self._token
        return hmac.compare_digest(candidate.strip(), expected)

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._ws is not None and self._loop is not None and not self._loop.is_closed()

    def status(self, *, include_token: bool = False) -> dict[str, Any]:
        """Return live connection telemetry for `/api/browser-ext/status` and Pill UI."""
        with self._lock:
            connected = self._ws is not None and self._loop is not None and not self._loop.is_closed()
            browser = self._browser
            tab_count = self._tab_count
            ext_version = self._ext_version
            token = self._token
        out: dict[str, Any] = {
            "connected": connected,
            "browser": browser or None,
            "tab_count": tab_count,
            "ext_version": ext_version or None,
            "extension_dir": str(Path(__file__).resolve().parents[2] / "extension"),
        }
        if include_token:
            out["pairing_token"] = token
        return out

    def attach(
        self,
        ws: WebSocket,
        loop: asyncio.AbstractEventLoop,
        *,
        browser: str,
        tab_count: int = 0,
        ext_version: str = "",
    ) -> None:
        """Register an authenticated extension WebSocket connection, superseding any stale socket."""
        old_ws: WebSocket | None = None
        old_loop: asyncio.AbstractEventLoop | None = None
        orphaned: list[asyncio.Future[dict[str, Any]]] = []
        new_send_lock = asyncio.Lock()
        with self._lock:
            if self._ws is not None and self._ws is not ws:
                old_ws = self._ws
                old_loop = self._loop
                orphaned = list(self._pending.values())
                self._pending.clear()
            self._ws = ws
            self._loop = loop
            self._ws_send_lock = new_send_lock
            self._browser = str(browser or "chromium")[:32]
            self._tab_count = max(0, int(tab_count or 0))
            self._ext_version = str(ext_version or "").strip()[:24]
            self._stats["attaches"] += 1
        if orphaned:
            self._fail_futures(orphaned, old_loop, "Browser Companion Extension reconnected.")
        self._schedule_ws_close(old_ws, old_loop, code=4000)

    def detach(self, ws: WebSocket) -> None:
        """Detach socket and fail any in-flight RPC futures cleanly and thread-safely."""
        with self._lock:
            if self._ws is not ws:
                return
            loop = self._loop
            self._ws = None
            self._loop = None
            self._ws_send_lock = None
            self._browser = ""
            self._tab_count = 0
            self._ext_version = ""
            pending = list(self._pending.values())
            self._pending.clear()
            self._stats["detaches"] += 1
        self._fail_futures(pending, loop, "Browser Companion Extension disconnected.")

    def resolve_rpc(self, msg: dict[str, Any]) -> None:
        """Complete an awaited RPC future from an incoming `rpc_result` message."""
        if not isinstance(msg, dict):
            return
        req_id = str(msg.get("id") or "")
        if not req_id:
            return
        with self._lock:
            fut = self._pending.pop(req_id, None)
        if fut is not None and not fut.done():
            fut_loop = fut.get_loop()
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is fut_loop:
                fut.set_result(msg)
            elif not fut_loop.is_closed():
                fut_loop.call_soon_threadsafe(lambda: fut.set_result(msg) if not fut.done() else None)

    async def call_rpc(self, op: str, params: dict[str, Any] | None = None, *, timeout_s: float = 4.0) -> dict[str, Any]:
        """Dispatch an RPC request to the connected MV3 extension and await its reply."""
        started = time.perf_counter()
        running_loop = asyncio.get_running_loop()
        req_id = f"ext_{uuid.uuid4().hex[:12]}"
        fut: asyncio.Future[dict[str, Any]] = running_loop.create_future()

        # Atomically verify connection & register pending future so detach/rotate cannot miss it.
        with self._lock:
            ws = self._ws
            loop = self._loop
            send_lock = self._ws_send_lock
            if ws is None or loop is None or loop.is_closed():
                self._stats["rpc_errors"] += 1
                raise RuntimeError("Browser Companion Extension is not connected.")
            self._pending[req_id] = fut
            self._stats["rpc_sent"] += 1

        try:
            payload = {"type": "rpc", "id": req_id, "op": op, "params": params or {}}
            if send_lock is not None:
                async with send_lock:
                    await ws.send_json(payload)
            else:
                await ws.send_json(payload)
            reply = await asyncio.wait_for(fut, timeout=max(0.05, float(timeout_s)))
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            with self._lock:
                self._stats["rpc_ok"] += 1
                self._stats["total_rpc_ms"] += elapsed_ms
                if elapsed_ms > self._stats["max_rpc_ms"]:
                    self._stats["max_rpc_ms"] = elapsed_ms
                if op == "list_tabs" and isinstance(reply, dict) and isinstance(reply.get("tabs"), list):
                    self._tab_count = len(reply["tabs"])
            return reply
        except asyncio.TimeoutError:
            with self._lock:
                self._pending.pop(req_id, None)
                self._stats["rpc_timeouts"] += 1
            logger.warning("browser_ext.rpc_timeout op=%s timeout_s=%.1f", op, timeout_s)
            raise
        except Exception:
            with self._lock:
                self._pending.pop(req_id, None)
                self._stats["rpc_errors"] += 1
            raise

    def call_rpc_sync(self, op: str, params: dict[str, Any] | None = None, *, timeout_s: float = 4.0) -> dict[str, Any]:
        """Thread-safe synchronous RPC wrapper usable from worker threads."""
        with self._lock:
            loop = self._loop
            ws = self._ws
        if ws is None or loop is None or loop.is_closed():
            raise RuntimeError("Browser Companion Extension is not connected.")
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            raise RuntimeError("call_rpc_sync cannot be called from the bridge event loop thread; await call_rpc instead.")
        future = asyncio.run_coroutine_threadsafe(self.call_rpc(op, params, timeout_s=timeout_s), loop)
        return future.result(timeout=max(0.05, float(timeout_s)) + 0.5)

    def _assert_url_allowed(self, url: str) -> None:
        if self._privacy_shield is None or not url:
            return
        blocked, reason = self._privacy_shield.is_url_blocked(url)
        if blocked:
            with self._lock:
                self._stats["privacy_blocks"] += 1
            raise ValueError(f"Blocked by Privacy Shield ({reason}).")

    def list_tabs_sync(self) -> dict[str, Any]:
        res = self.call_rpc_sync("list_tabs")
        if res.get("ok") and isinstance(res.get("tabs"), list):
            cleaned = []
            for t in res["tabs"]:
                if not isinstance(t, dict):
                    continue
                url = str(t.get("url") or "")
                blocked, _ = self._privacy_shield.is_url_blocked(url) if self._privacy_shield else (False, None)
                cleaned.append({**t, "blocked": blocked, **({"url": "[BLOCKED]"} if blocked else {})})
            return {"ok": True, "tabs": cleaned, "count": len(cleaned), "via": "extension"}
        return res

    def switch_tab_sync(
        self,
        *,
        tab_id: int | None = None,
        query: str | None = None,
        adopt_new_window: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"tab_id": tab_id, "query": query}
        if adopt_new_window:
            params["adopt_new_window"] = True
        return {**self.call_rpc_sync("switch_tab", params), "via": "extension"}

    def close_tab_sync(self, *, tab_id: int | None = None, query: str | None = None) -> dict[str, Any]:
        return {**self.call_rpc_sync("close_tab", {"tab_id": tab_id, "query": query}), "via": "extension"}

    def navigate_tab_sync(
        self,
        url: str,
        *,
        same_tab: bool = True,
        tab_id: int | None = None,
        force_new_window: bool = False,
        preferred_window_title: str | None = None,
    ) -> dict[str, Any]:
        self._assert_url_allowed(url)
        params: dict[str, Any] = {"url": url, "same_tab": same_tab, "tab_id": tab_id}
        if force_new_window:
            params["force_new_window"] = True
        if preferred_window_title:
            params["preferred_window_title"] = preferred_window_title
        return {
            **self.call_rpc_sync("navigate_tab", params, timeout_s=5.0),
            "via": "extension",
        }

    def read_dom_sync(self, *, tab_id: int | None = None, max_elements: int = 60) -> dict[str, Any]:
        res = self.call_rpc_sync("read_dom", {"tab_id": tab_id, "max_elements": max_elements})
        if res.get("url"):
            self._assert_url_allowed(str(res["url"]))
        return {**res, "via": "extension"}

    def dom_act_sync(
        self,
        op: str,
        *,
        tab_id: int | None = None,
        ref: str | None = None,
        target: str | None = None,
        selector: str | None = None,
        text: str | None = None,
        press_enter: bool = False,
        clear_first: bool = True,
    ) -> dict[str, Any]:
        # Pre-check Privacy Shield BEFORE executing any mutating DOM click/type so blocked
        # domains (password managers, banking, auth) never receive injected input.
        if self._privacy_shield is not None:
            pre_info = self.call_rpc_sync("get_tab_info", {"tab_id": tab_id}, timeout_s=2.0)
            if isinstance(pre_info, dict) and pre_info.get("url"):
                self._assert_url_allowed(str(pre_info["url"]))
        params: dict[str, Any] = {
            "tab_id": tab_id,
            "ref": ref,
            "target": target,
            "selector": selector,
        }
        if op == "dom_type":
            params["text"] = text or ""
            params["press_enter"] = press_enter
            params["clear_first"] = clear_first
        res = self.call_rpc_sync(op, params)
        if res.get("url"):
            self._assert_url_allowed(str(res["url"]))
        return {**res, "via": "extension"}

    def debug_snapshot(self) -> dict[str, Any]:
        """Return strictly secret-free connection and RPC latency telemetry."""
        with self._lock:
            ok_count = int(self._stats["rpc_ok"])
            total_ms = float(self._stats["total_rpc_ms"])
            return {
                "connected": self._ws is not None and self._loop is not None and not self._loop.is_closed(),
                "browser": self._browser or None,
                "tab_count": self._tab_count,
                "pending_rpcs": len(self._pending),
                "avg_rpc_ms": round(total_ms / ok_count, 2) if ok_count else 0.0,
                "stats": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in self._stats.items()},
            }

    def format_debug_report(self) -> str:
        snap = self.debug_snapshot()
        s = snap["stats"]
        return (
            f"[BrowserExtBridge] conn={snap['connected']} browser={snap['browser']} tabs={snap['tab_count']} "
            f"pending={snap['pending_rpcs']} rpc=(sent:{s['rpc_sent']}, ok:{s['rpc_ok']}, "
            f"timeout:{s['rpc_timeouts']}, err:{s['rpc_errors']}) privacy_blocks={s['privacy_blocks']} "
            f"avg={snap['avg_rpc_ms']}ms max={s['max_rpc_ms']}ms"
        )
