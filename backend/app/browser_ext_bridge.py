"""Authenticated loopback WebSocket bridge for the MV3 Browser Companion Extension (v1.1.0).

Security & Reliability:
- Uses a random 256-bit pairing token stored via Windows DPAPI (`ext_token.dpapi`),
  compared with `hmac.compare_digest` on the `/ws/browser-ext` handshake.
- Refuses DOM inspection/interaction on any URL blocked by `PrivacyShield` (password
  managers, internal browser pages, custom blocked domains).
- Provides thread-safe synchronous wrappers (`list_tabs_sync`, `navigate_tab_sync`, etc.)
  with a strict 4-second timeout so `Win32Controller` and `main.py` tools can invoke
  `<100 ms` browser actions seamlessly from worker threads and fall back cleanly when
  the extension is disconnected.
"""

from __future__ import annotations

import asyncio
import hmac
from pathlib import Path
import secrets
import threading
from typing import Any
import uuid

from fastapi import WebSocket

from .bridge_auth import default_appdata_dir, dpapi_protect, dpapi_unprotect
from .privacy_shield import PrivacyShield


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
        self._browser: str = ""
        self._tab_count: int = 0
        self._ext_version: str = ""
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}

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
            self._token_path.parent.mkdir(parents=True, exist_ok=True)
            self._token_path.write_bytes(dpapi_protect(tok.encode("utf-8")))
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

    def rotate_token(self) -> str:
        """Rotate the pairing token, drop any existing extension socket, and fail in-flight RPCs."""
        with self._lock:
            self._token = self._generate_and_persist_token()
            tok = self._token
            ws = self._ws
            loop = self._loop
            self._ws = None
            self._browser = ""
            self._tab_count = 0
            self._ext_version = ""
            pending = list(self._pending.values())
            self._pending.clear()
        self._fail_futures(pending, loop, "Browser Companion Extension token rotated.")
        if ws is not None and loop is not None and not loop.is_closed():
            asyncio.run_coroutine_threadsafe(ws.close(code=4401), loop)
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
            connected = self._ws is not None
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
        with self._lock:
            if self._ws is not None and self._ws is not ws:
                old_ws = self._ws
                old_loop = self._loop
                orphaned = list(self._pending.values())
                self._pending.clear()
            self._ws = ws
            self._loop = loop
            self._browser = str(browser or "chromium")[:32]
            self._tab_count = max(0, int(tab_count or 0))
            self._ext_version = str(ext_version or "").strip()[:24]
        if orphaned:
            self._fail_futures(orphaned, old_loop, "Browser Companion Extension reconnected.")
        if old_ws is not None and old_loop is not None and not old_loop.is_closed():
            try:
                asyncio.run_coroutine_threadsafe(old_ws.close(code=4000), old_loop)
            except Exception:
                pass

    def detach(self, ws: WebSocket) -> None:
        """Detach socket and fail any in-flight RPC futures cleanly and thread-safely."""
        with self._lock:
            if self._ws is not ws:
                return
            loop = self._loop
            self._ws = None
            self._browser = ""
            self._tab_count = 0
            self._ext_version = ""
            pending = list(self._pending.values())
            self._pending.clear()
        self._fail_futures(pending, loop, "Browser Companion Extension disconnected.")

    def resolve_rpc(self, msg: dict[str, Any]) -> None:
        """Complete an awaited RPC future from an incoming `rpc_result` message."""
        req_id = str(msg.get("id") or "")
        if not req_id:
            return
        with self._lock:
            fut = self._pending.pop(req_id, None)
        if fut is not None and not fut.done():
            fut.set_result(msg)

    async def call_rpc(self, op: str, params: dict[str, Any] | None = None, *, timeout_s: float = 4.0) -> dict[str, Any]:
        """Dispatch an RPC request to the connected MV3 extension and await its reply."""
        with self._lock:
            ws = self._ws
            loop = self._loop
        if ws is None or loop is None:
            raise RuntimeError("Browser Companion Extension is not connected.")

        req_id = f"ext_{uuid.uuid4().hex[:12]}"
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        with self._lock:
            self._pending[req_id] = fut

        try:
            await ws.send_json({"type": "rpc", "id": req_id, "op": op, "params": params or {}})
            reply = await asyncio.wait_for(fut, timeout=timeout_s)
            if op == "list_tabs" and isinstance(reply.get("tabs"), list):
                with self._lock:
                    self._tab_count = len(reply["tabs"])
            return reply
        except Exception:
            with self._lock:
                self._pending.pop(req_id, None)
            raise

    def call_rpc_sync(self, op: str, params: dict[str, Any] | None = None, *, timeout_s: float = 4.0) -> dict[str, Any]:
        """Thread-safe synchronous RPC wrapper usable from worker threads."""
        with self._lock:
            loop = self._loop
            ws = self._ws
        if ws is None or loop is None or loop.is_closed():
            raise RuntimeError("Browser Companion Extension is not connected.")
        future = asyncio.run_coroutine_threadsafe(self.call_rpc(op, params, timeout_s=timeout_s), loop)
        return future.result(timeout=timeout_s + 0.5)

    def _assert_url_allowed(self, url: str) -> None:
        if self._privacy_shield is None or not url:
            return
        blocked, reason = self._privacy_shield.is_url_blocked(url)
        if blocked:
            raise ValueError(f"Blocked by Privacy Shield ({reason}).")

    def list_tabs_sync(self) -> dict[str, Any]:
        res = self.call_rpc_sync("list_tabs")
        if res.get("ok") and isinstance(res.get("tabs"), list):
            # Hide blocked domain URLs minimally while preserving title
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
