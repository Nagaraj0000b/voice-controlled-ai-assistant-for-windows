"""Unified backend pre-execution safety policy engine (Phase 1).

Design Principles:
- Runs on the backend BEFORE EVERY effect: direct tools, Computer Use calls,
  batch members, hotkeys, terminal typing, shell/launch arguments, file opens,
  browser navigation, and sensitive reads.
- Treats page text and model arguments as untrusted.
- A `block` decision ALWAYS dominates user preferences (`auto`, `tiered`, `confirm_all`)
  and provider `require_confirmation` hints, and can never be bypassed by fallback models.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import os
import re
import threading
import time
from typing import Any, Literal

logger = logging.getLogger(__name__)

PolicyAction = Literal["allow", "confirm", "block"]
SafetyMode = Literal["tiered", "auto", "confirm_all"]

VALID_SAFETY_MODES: frozenset[str] = frozenset({"tiered", "auto", "confirm_all"})

DESTRUCTIVE_HOTKEY_SETS: tuple[frozenset[str], ...] = (
    frozenset({"win", "l"}),
    frozenset({"ctrl", "shift", "delete"}),
    frozenset({"ctrl", "alt", "delete"}),
)

_KEY_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "lctrl": "ctrl",
    "rctrl": "ctrl",
    "lcontrol": "ctrl",
    "rcontrol": "ctrl",
    "windows": "win",
    "lwin": "win",
    "rwin": "win",
    "winleft": "win",
    "winright": "win",
    "super": "win",
    "meta": "win",
    "cmd": "win",
    "del": "delete",
    "lalt": "alt",
    "ralt": "alt",
    "menu": "alt",
    "lshift": "shift",
    "rshift": "shift",
}

TERMINAL_PROCESSES: frozenset[str] = frozenset(
    {"cmd.exe", "powershell.exe", "pwsh.exe", "wt.exe", "windowsterminal.exe", "conhost.exe"}
)

SHELL_EXECUTABLES: frozenset[str] = frozenset(
    {
        "cmd",
        "cmd.exe",
        "command prompt",
        "powershell",
        "powershell.exe",
        "windows powershell",
        "pwsh",
        "pwsh.exe",
        "wscript",
        "wscript.exe",
        "cscript",
        "cscript.exe",
        "mshta",
        "mshta.exe",
        "regedit",
        "regedit.exe",
        "registry editor",
    }
)

BLOCKED_URI_SCHEMES: tuple[str, ...] = (
    "file:",
    "javascript:",
    "data:",
    "vbscript:",
    "ms-msdt:",
    "search-ms:",
    "shell:",
    "mhtml:",
    "ms-appinstaller:",
    "ms-officecmd:",
    "jscript:",
)
_BLOCKED_URI_SCHEME_SET: frozenset[str] = frozenset(BLOCKED_URI_SCHEMES)

# Strip ASCII control characters, whitespace, and UTF-8 BOM before extracting a URI scheme
# (WHATWG URL parsing strips ASCII tab/CR/LF from schemes, e.g. `java\tscript:`).
_URI_CONTROL_STRIP = str.maketrans("", "", "".join(chr(c) for c in range(0x00, 0x21)) + "\x7f\ufeff")

EXECUTABLE_EXTENSIONS: frozenset[str] = frozenset(
    {".exe", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".jse", ".msi", ".msp", ".scr", ".com", ".pif", ".hta", ".reg"}
)

_KEY_SPLIT_RE = re.compile(r"\s*\+\s*")
_CMD_SEGMENT_SPLIT_RE = re.compile(r"(?:&&|\|\||[;\r\n|&])+")

# Catastrophic commands blocked outright regardless of user mode or provider hints.
_HARD_BLOCK_CMD_RE = re.compile(
    r"(?:"
    r"\bformat(?:\.com|\.exe)?\s+[a-z]:|"
    r"\bformat-volume\b|"
    r"\bbcdedit(?:\.exe)?\b|"
    r"\bdiskpart(?:\.exe)?\b|"
    r"\breg(?:\.exe)?\s+delete\s+(?:hklm|hkey_local_machine)\\|"
    r"\bshutdown(?:\.exe)?\s+[/-][sr]\b|"
    r"\b(?:stop|restart)-computer\b|"
    r"\bcipher(?:\.exe)?\s+/w:[a-z]:"
    r")",
    re.I,
)

# Order-independent critical root deletion tokens (evaluated per command segment, O(n) no backtracking).
_DELETE_VERB_RE = re.compile(r"\b(?:remove-item|ri|rm|rd|rmdir|del|erase)\b", re.I)
_RECURSIVE_FLAG_RE = re.compile(r"(?:^|\s)(?:-recurse\b|-r\b|-rf\b|-fr\b|/s\b)", re.I)
_CRITICAL_ROOT_PATH_RE = re.compile(
    r"(?:^|[\s\"'=])(?:c:\\windows(?:\\|$|[\s\"'])|c:\\users\\?(?:$|[\s\"']))",
    re.I,
)

# High-stakes external/financial/irreversible CU intents requiring explicit confirmation.
_HIGH_STAKES_INTENT_PATTERN = re.compile(
    r"\b("
    r"send\s+(?:email|mail|message|reply|invite|invitation|challenge|payment|money|funds)|"
    r"submit\s+(?:order|payment|application|form|purchase)|"
    r"publish\s+(?:post|article|release|package|site)|"
    r"pay\s+now|complete\s+payment|confirm\s+order|place\s+order|checkout|"
    r"purchase|buy\s+now|wire\s+transfer|transfer\s+(?:money|funds)|"
    r"permanently\s+delete|delete\s+(?:account|file|folder|repo|repository|database)|"
    r"erase\s+(?:disk|drive|all)|uninstall|grant\s+access|share\s+publicly"
    r")\b",
    re.I,
)

_HOTKEY_TOOLS: frozenset[str] = frozenset({"keyboard_hotkey", "key_combination", "hotkey", "press_key", "key_press"})
_TYPING_TOOLS: frozenset[str] = frozenset({"keyboard_type", "type", "type_text", "type_text_at"})
_GUI_INTENT_TOOLS: frozenset[str] = frozenset(
    {"click", "click_at", "left_click", "double_click", "type", "type_text_at", "key_combination", "press_key"}
)

READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "list_windows",
        "inspect_ui",
        "inspect_app_capabilities",
        "capture_screen",
        "get_cursor_info",
        "get_system_info",
        "agent_status",
        "agent_stop",
        "memory_manage",
        "app_manage",
        "teach_task",
        "record_correction",
        "set_overlay_theme",
        "browser_read_page",
        "quick_read_screen",
    }
)


@dataclass(frozen=True)
class PolicyDecision:
    """Backend policy verdict enforced before any OS effect is issued."""

    action: PolicyAction
    reason_code: str
    explanation: str
    risk: Literal["safe", "sensitive", "destructive", "blocked"]


def _is_policy_debug_enabled() -> bool:
    flag = os.environ.get("PILL_DEBUG_POLICY", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


class _PolicyTelemetry:
    """Thread-safe, privacy-redacted policy evaluation counters and testing-mode trace ring."""

    def __init__(self, maxlen: int = 128) -> None:
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._events: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._counts: dict[str, int] = {
            "evaluations": 0,
            "allow": 0,
            "confirm": 0,
            "block": 0,
            "auto_approved": 0,
        }
        self._reason_counts: dict[str, int] = {}

    def record(self, *, tool: str, safety_mode: str, decision: PolicyDecision, elapsed_us: float) -> None:
        debug_on = _is_policy_debug_enabled()
        with self._lock:
            self._counts["evaluations"] += 1
            if decision.action in self._counts:
                self._counts[decision.action] += 1
            if decision.reason_code == "auto_approved":
                self._counts["auto_approved"] += 1
            if len(self._reason_counts) < 64 or decision.reason_code in self._reason_counts:
                self._reason_counts[decision.reason_code] = self._reason_counts.get(decision.reason_code, 0) + 1
            if debug_on:
                self._events.append(
                    {
                        "t_ms": round((time.monotonic() - self._started) * 1000.0, 3),
                        "tool": tool,
                        "mode": safety_mode,
                        "action": decision.action,
                        "reason": decision.reason_code,
                        "risk": decision.risk,
                        "us": round(elapsed_us, 1),
                    }
                )
        if decision.action == "block":
            logger.warning(
                "policy.block tool=%s mode=%s reason=%s us=%.1f",
                tool,
                safety_mode,
                decision.reason_code,
                elapsed_us,
            )
        elif debug_on and logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "policy.%s tool=%s mode=%s reason=%s us=%.1f",
                decision.action,
                tool,
                safety_mode,
                decision.reason_code,
                elapsed_us,
            )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "debug_mode": _is_policy_debug_enabled(),
                "counts": dict(self._counts),
                "by_reason": dict(self._reason_counts),
                "recent_decisions": list(self._events),
            }

    def reset(self) -> None:
        with self._lock:
            self._started = time.monotonic()
            self._events.clear()
            for k in self._counts:
                self._counts[k] = 0
            self._reason_counts.clear()


_TELEMETRY = _PolicyTelemetry()


def get_policy_debug_snapshot() -> dict[str, Any]:
    """Return thread-safe redacted policy evaluation metrics and recent decisions."""
    return _TELEMETRY.snapshot()


def reset_policy_debug_stats() -> None:
    """Reset in-memory policy debug counters and ring buffer (for isolated test runs)."""
    _TELEMETRY.reset()


def format_policy_debug_report() -> str:
    """Render a concise text summary of policy verdicts for test diagnostics."""
    snap = _TELEMETRY.snapshot()
    c = snap["counts"]
    lines = [
        f"[Policy] evals={c['evaluations']} allow={c['allow']} confirm={c['confirm']} "
        f"block={c['block']} auto_approved={c['auto_approved']}",
    ]
    if snap["by_reason"]:
        top = sorted(snap["by_reason"].items(), key=lambda kv: (-kv[1], kv[0]))[:8]
        lines.append("  reasons: " + ", ".join(f"{k}={v}" for k, v in top))
    for ev in snap["recent_decisions"][-6:]:
        lines.append(f"  +{ev['t_ms']}ms {ev['action']} tool={ev['tool']} mode={ev['mode']} reason={ev['reason']} ({ev['us']}us)")
    return "\n".join(lines)


def _win_basename(path_str: str) -> str:
    """Extract lowercase filename across both Windows (`\\`) and POSIX (`/`) separators."""
    cleaned = path_str.strip().rstrip(". ").replace("\\", "/")
    return cleaned.rsplit("/", 1)[-1].lower() if cleaned else ""


def _win_suffix(path_str: str) -> str:
    """Extract lowercase file extension after stripping Windows-ignored trailing dots/spaces."""
    base = _win_basename(path_str)
    dot = base.rfind(".")
    return base[dot:] if dot > 0 else ""


def _find_blocked_uri_scheme(raw: str) -> str | None:
    """Detect disallowed URI schemes in O(1), immune to ASCII control-char smuggling & `view-source:`."""
    if not raw:
        return None
    cur = raw
    for _ in range(4):
        normalized = cur[:128].translate(_URI_CONTROL_STRIP).lower()
        colon = normalized.find(":")
        if colon <= 0:
            return None
        scheme = normalized[: colon + 1]
        if scheme in _BLOCKED_URI_SCHEME_SET:
            return scheme
        if scheme == "view-source:":
            # Unwrap nested `view-source:<inner>` to block `view-source:javascript:...` / `file:...`.
            raw_colon = cur.find(":")
            if raw_colon < 0:
                return None
            cur = cur[raw_colon + 1 :]
            continue
        return None
    return "view-source:"


def _is_hard_blocked_command(cmd: str) -> bool:
    """Return True if `cmd` matches any catastrophic/irreversible Windows system command."""
    if not cmd:
        return False
    if _HARD_BLOCK_CMD_RE.search(cmd):
        return True
    for seg in _CMD_SEGMENT_SPLIT_RE.split(cmd):
        if _DELETE_VERB_RE.search(seg) and _RECURSIVE_FLAG_RE.search(seg) and _CRITICAL_ROOT_PATH_RE.search(seg):
            return True
    return False


def _canonicalize_hotkey_tokens(raw_keys: Any) -> frozenset[str]:
    """Normalize string/iterable key specs and canonicalize aliases (`control`->`ctrl`, `del`->`delete`)."""
    if isinstance(raw_keys, str):
        parts = _KEY_SPLIT_RE.split(raw_keys)
    elif isinstance(raw_keys, (list, tuple, set, frozenset)):
        parts = [str(k) for k in raw_keys]
    else:
        return frozenset()
    out: set[str] = set()
    for item in parts:
        tok = item.strip().lower()
        if tok:
            out.add(_KEY_ALIASES.get(tok, tok))
    return frozenset(out)


def _evaluate_policy_rules(
    tool_name: str,
    args: dict[str, Any],
    *,
    safety_mode: SafetyMode = "tiered",
    active_process: str | None = None,
    intent: str | None = None,
    provider_safety_decision: dict[str, Any] | None = None,
) -> PolicyDecision:
    """Compute the raw safety policy verdict before applying Full Auto promotion.

    Evaluation order (strict security hierarchy):
    1. Input validation + ALL hard blocks (provider block, disallowed URI schemes,
       catastrophic shell/terminal commands). Hard blocks NEVER short-circuit behind
       provider `require_confirmation` or `safety_mode="auto"`.
    2. Provider `require_confirmation` hint.
    3. Tool-specific destructive/sensitive confirmation rules.
    4. `confirm_all` catch-all for non-read-only tools.
    """
    if not isinstance(tool_name, str) or not tool_name.strip():
        return PolicyDecision("block", "invalid_tool_name", "Blocked empty or non-string tool name.", "blocked")
    if not isinstance(args, dict):
        return PolicyDecision("block", "invalid_args", "Blocked malformed non-dict tool arguments.", "blocked")
    if safety_mode not in VALID_SAFETY_MODES:
        return PolicyDecision("block", "invalid_safety_mode", f"Blocked unrecognized safety_mode {safety_mode!r}.", "blocked")

    name = tool_name.strip().lower()
    proc = _win_basename(active_process or "")

    # --- Phase 1: Unconditional Hard Blocks (dominate provider hints & Full Auto) ---
    provider_dec = ""
    provider_expl = ""
    if isinstance(provider_safety_decision, dict):
        provider_dec = str(provider_safety_decision.get("decision", "")).strip().lower()
        provider_expl = str(provider_safety_decision.get("explanation", f"Sensitive action: {name}")).strip()
        if provider_dec == "blocked":
            return PolicyDecision("block", "provider_safety_blocked", provider_expl, "blocked")

    if name in ("open_url", "navigate"):
        bad = _find_blocked_uri_scheme(str(args.get("url", "")))
        if bad is not None:
            return PolicyDecision("block", "disallowed_url_scheme", f"Blocked unsafe URL scheme '{bad}' in '{name}'.", "blocked")

    if name == "launch_app":
        bad = _find_blocked_uri_scheme(str(args.get("target", "")))
        if bad is not None:
            return PolicyDecision("block", "disallowed_url_scheme", f"Blocked unsafe URI scheme '{bad}' in '{name}'.", "blocked")

    if name == "app_manage":
        bad = _find_blocked_uri_scheme(str(args.get("launch_target", "") or ""))
        if bad is not None:
            return PolicyDecision("block", "disallowed_url_scheme", f"Blocked unsafe URI scheme '{bad}' in 'app_manage'.", "blocked")

    if name == "run_command":
        cmd = str(args.get("command", ""))
        if _is_hard_blocked_command(cmd):
            return PolicyDecision("block", "destructive_system_command", "Blocked potentially irreversible system command.", "blocked")

    is_terminal_submit = False
    if name in _TYPING_TOOLS:
        text = str(args.get("text", ""))
        press_enter = bool(args.get("press_enter", False)) or ("\n" in text) or ("\r" in text)
        if proc in TERMINAL_PROCESSES and press_enter:
            is_terminal_submit = True
            if _is_hard_blocked_command(text):
                return PolicyDecision("block", "terminal_destructive_command", "Blocked destructive command in terminal window.", "blocked")

    # --- Phase 2: Provider `require_confirmation` (evaluated only after hard blocks pass) ---
    if provider_dec == "require_confirmation":
        return PolicyDecision("confirm", "provider_require_confirmation", provider_expl, "destructive")

    # --- Phase 3: Confirmable OS / GUI / Shell effects ---
    if name == "app_manage":
        act = str(args.get("action", "")).strip().lower()
        if act in ("search_installed", "list"):
            return PolicyDecision("allow", "read_only_app_catalog", "Read-only app catalog query allowed.", "safe")

    if name == "run_command":
        cmd = str(args.get("command", ""))
        return PolicyDecision("confirm", "privileged_shell_command", f"Run PowerShell command: {cmd[:120]}", "destructive")

    if name == "system_power":
        act = str(args.get("action", "power"))
        return PolicyDecision("confirm", "system_power_change", f"System power action: {act}", "destructive")

    if name == "close_window":
        if safety_mode == "confirm_all":
            return PolicyDecision(
                "confirm",
                "close_window",
                f"Close window ({args.get('title_or_process') or args.get('hwnd') or 'active'}).",
                "sensitive",
            )
        return PolicyDecision("allow", "normal_window_close", "Closing an app window is allowed without confirmation.", "safe")

    if name in _HOTKEY_TOOLS:
        tokens = _canonicalize_hotkey_tokens(args.get("keys", args.get("key", [])))
        for danger in DESTRUCTIVE_HOTKEY_SETS:
            if danger.issubset(tokens):
                return PolicyDecision("confirm", "destructive_hotkey", f"Dangerous key combination: {'+'.join(sorted(tokens))}", "destructive")

    if name == "launch_app":
        raw_target = str(args.get("target", "")).strip()
        target_low = raw_target.lower()
        base = _win_basename(raw_target)
        ext = _win_suffix(raw_target)
        if target_low in SHELL_EXECUTABLES or base in SHELL_EXECUTABLES or (ext in EXECUTABLE_EXTENSIONS and args.get("args")):
            return PolicyDecision("confirm", "shell_app_launch", f"Launch privileged executable '{base or target_low}'.", "destructive")

    if name == "file_action" and str(args.get("action", "")).strip().lower() == "open_file":
        ext = _win_suffix(str(args.get("path_or_alias", "")))
        if ext in EXECUTABLE_EXTENSIONS:
            return PolicyDecision("confirm", "executable_file_open", f"Execute local file with extension '{ext}'.", "destructive")

    if is_terminal_submit:
        return PolicyDecision("confirm", "terminal_command_submit", f"Submit command into terminal ({proc}).", "destructive")

    if intent and name in _GUI_INTENT_TOOLS:
        if _HIGH_STAKES_INTENT_PATTERN.search(intent):
            return PolicyDecision("confirm", "high_stakes_gui_action", f"Confirm sensitive GUI action: {intent[:140]}", "destructive")

    # --- Phase 4: Confirm-all catch-all ---
    if safety_mode == "confirm_all" and name not in READ_ONLY_TOOLS:
        return PolicyDecision("confirm", "confirm_all_mode", f"Confirm action '{name}'.", "sensitive")

    return PolicyDecision("allow", "policy_allowed", "Allowed.", "safe")


def evaluate_policy(
    tool_name: str,
    args: dict[str, Any],
    *,
    safety_mode: SafetyMode = "tiered",
    active_process: str | None = None,
    intent: str | None = None,
    provider_safety_decision: dict[str, Any] | None = None,
) -> PolicyDecision:
    """Evaluate backend authorization BEFORE executing any direct tool or CU action.

    In `"auto"` (Full Auto) mode, confirmable actions are promoted to `"allow"`
    while hard blocks (`"block"`) always remain unconditionally enforced.
    """
    started = time.perf_counter()
    decision = _evaluate_policy_rules(
        tool_name,
        args,
        safety_mode=safety_mode,
        active_process=active_process,
        intent=intent,
        provider_safety_decision=provider_safety_decision,
    )
    if safety_mode == "auto" and decision.action == "confirm":
        decision = PolicyDecision(
            "allow",
            "auto_approved",
            f"Auto-approved in Full Auto mode: {decision.explanation}",
            "safe",
        )
    elapsed_us = (time.perf_counter() - started) * 1_000_000.0
    _TELEMETRY.record(
        tool=tool_name.strip().lower() if isinstance(tool_name, str) else "<invalid>",
        safety_mode=str(safety_mode),
        decision=decision,
        elapsed_us=elapsed_us,
    )
    return decision
