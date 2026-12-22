"""Unified backend pre-execution safety policy engine (Phase 1).

Design Principles:
- Runs on the backend BEFORE EVERY effect: direct tools, Computer Use calls,
  batch members, hotkeys, terminal typing, shell/launch arguments, file opens,
  browser navigation, and sensitive reads.
- Treats page text and model arguments as untrusted.
- A `block` decision ALWAYS dominates user preferences (`auto`, `tiered`, `confirm_all`)
  and can never be bypassed by falling back to a generic vision model.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Literal

PolicyAction = Literal["allow", "confirm", "block"]
SafetyMode = Literal["tiered", "auto", "confirm_all"]

DESTRUCTIVE_HOTKEY_SETS: tuple[frozenset[str], ...] = (
    frozenset({"win", "l"}),
    frozenset({"ctrl", "shift", "delete"}),
    frozenset({"ctrl", "alt", "delete"}),
)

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

EXECUTABLE_EXTENSIONS: frozenset[str] = frozenset(
    {".exe", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".jse", ".msi", ".msp", ".scr", ".com", ".pif", ".hta", ".reg"}
)

# Catastrophic commands blocked outright regardless of user mode
_HARD_BLOCK_CMD_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bformat\s+[a-z]:", re.I),
    re.compile(r"\bbcdedit\b", re.I),
    re.compile(r"\bdiskpart\b", re.I),
    re.compile(r"\breg\s+delete\s+hklm\\", re.I),
    re.compile(r"\bremove-item\b.*-recurse.*-force.*(?:c:\\windows|c:\\users\\?$)", re.I),
    re.compile(r"\bshutdown\s+/[sr]\b", re.I),
)

# High-stakes external/financial/irreversible CU intents requiring explicit confirmation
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


def _evaluate_policy_rules(
    tool_name: str,
    args: dict[str, Any],
    *,
    safety_mode: SafetyMode = "tiered",
    active_process: str | None = None,
    intent: str | None = None,
    provider_safety_decision: dict[str, Any] | None = None,
) -> PolicyDecision:
    """Compute the raw safety policy decision before applying Full Auto promotion.

    Hard blocks (provider blocks, disallowed URI schemes, catastrophic system
    commands) are evaluated before any confirmation rule so they can never be
    downgraded by user safety mode preferences.

    Parameters
    ----------
    tool_name:
        Direct tool or Computer Use action name being authorized.
    args:
        Sanitized action arguments dictionary.
    safety_mode:
        Requested authorization mode (`"tiered"`, `"auto"`, or `"confirm_all"`).
    active_process:
        Foreground Windows process name when known (used for terminal protection).
    intent:
        Human-readable action intent from Computer Use / Browser / Routine planners.
    provider_safety_decision:
        Optional Gemini Computer Use safety verdict dict.

    Returns
    -------
    PolicyDecision
        Raw verdict (`"allow"`, `"confirm"`, or `"block"`).
    """
    name = tool_name.strip().lower()
    proc = (active_process or "").strip().lower()

    # 1. Provider safety block is absolute
    if isinstance(provider_safety_decision, dict):
        dec = str(provider_safety_decision.get("decision", "")).lower()
        expl = str(provider_safety_decision.get("explanation", f"Sensitive action: {name}")).strip()
        if dec == "blocked":
            return PolicyDecision("block", "provider_safety_blocked", expl, "blocked")
        if dec == "require_confirmation":
            return PolicyDecision("confirm", "provider_require_confirmation", expl, "destructive")

    # 2. Hard blocks (always dominate safety_mode)
    if name in ("open_url", "navigate"):
        url = str(args.get("url", "")).strip().lower()
        if any(url.startswith(bad) for bad in BLOCKED_URI_SCHEMES):
            return PolicyDecision("block", "disallowed_url_scheme", f"Blocked unsafe URL scheme in '{name}'.", "blocked")

    if name == "launch_app":
        raw_target = str(args.get("target", "")).strip().lower()
        if any(raw_target.startswith(bad) for bad in BLOCKED_URI_SCHEMES):
            return PolicyDecision("block", "disallowed_url_scheme", f"Blocked unsafe URI scheme in '{name}'.", "blocked")

    if name == "app_manage":
        act = str(args.get("action", "")).strip().lower()
        raw_lt = str(args.get("launch_target", "") or "").strip().lower()
        if raw_lt and any(raw_lt.startswith(bad) for bad in BLOCKED_URI_SCHEMES):
            return PolicyDecision("block", "disallowed_url_scheme", "Blocked unsafe URI scheme in 'app_manage'.", "blocked")
        if act in ("search_installed", "list"):
            return PolicyDecision("allow", "read_only_app_catalog", "Read-only app catalog query allowed.", "safe")

    if name == "run_command":
        cmd = str(args.get("command", ""))
        for pat in _HARD_BLOCK_CMD_PATTERNS:
            if pat.search(cmd):
                return PolicyDecision("block", "destructive_system_command", "Blocked potentially irreversible system command.", "blocked")
        return PolicyDecision("confirm", "privileged_shell_command", f"Run PowerShell command: {cmd[:120]}", "destructive")

    if name == "system_power":
        act = str(args.get("action", "power"))
        return PolicyDecision("confirm", "system_power_change", f"System power action: {act}", "destructive")

    # 3. Direct & equivalent OS destructive actions (normal window closes allowed in tiered/auto)
    if name == "close_window":
        if safety_mode == "confirm_all":
            return PolicyDecision(
                "confirm",
                "close_window",
                f"Close window ({args.get('title_or_process') or args.get('hwnd') or 'active'}).",
                "sensitive",
            )
        return PolicyDecision("allow", "normal_window_close", "Closing an app window is allowed without confirmation.", "safe")

    if name in ("keyboard_hotkey", "key_combination", "hotkey", "press_key", "key_press"):
        raw_keys = args.get("keys", args.get("key", []))
        if isinstance(raw_keys, str):
            tokens = frozenset(k.strip().lower() for k in re.split(r"\s*\+\s*", raw_keys) if k.strip())
        elif isinstance(raw_keys, list):
            tokens = frozenset(str(k).strip().lower() for k in raw_keys)
        else:
            tokens = frozenset()
        for danger in DESTRUCTIVE_HOTKEY_SETS:
            if danger.issubset(tokens):
                return PolicyDecision("confirm", "destructive_hotkey", f"Dangerous key combination: {'+'.join(sorted(tokens))}", "destructive")

    if name == "launch_app":
        target = str(args.get("target", "")).strip().lower()
        base = Path(target).name if target else ""
        if target in SHELL_EXECUTABLES or base in SHELL_EXECUTABLES or (Path(target).suffix in EXECUTABLE_EXTENSIONS and args.get("args")):
            return PolicyDecision("confirm", "shell_app_launch", f"Launch privileged executable '{base or target}'.", "destructive")

    if name == "file_action" and args.get("action") == "open_file":
        ext = Path(str(args.get("path_or_alias", ""))).suffix.lower()
        if ext in EXECUTABLE_EXTENSIONS:
            return PolicyDecision("confirm", "executable_file_open", f"Execute local file with extension '{ext}'.", "destructive")

    # 4. Terminal typing protection (prevents sneaking shell commands through keyboard_type!)
    if name in ("keyboard_type", "type", "type_text", "type_text_at"):
        text = str(args.get("text", ""))
        press_enter = bool(args.get("press_enter", False)) or ("\n" in text)
        if proc in TERMINAL_PROCESSES and press_enter:
            for pat in _HARD_BLOCK_CMD_PATTERNS:
                if pat.search(text):
                    return PolicyDecision("block", "terminal_destructive_command", "Blocked destructive command in terminal window.", "blocked")
            return PolicyDecision("confirm", "terminal_command_submit", f"Submit command into terminal ({proc}).", "destructive")

    # 5. Sensitive Computer Use intents (sending messages/invites, purchases, deletes)
    if intent and name in ("click", "click_at", "left_click", "double_click", "type", "type_text_at", "key_combination", "press_key"):
        if _HIGH_STAKES_INTENT_PATTERN.search(intent):
            return PolicyDecision("confirm", "high_stakes_gui_action", f"Confirm sensitive GUI action: {intent[:140]}", "destructive")

    # 6. Confirm-all mode catches remaining non-read-only tools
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

    In `"auto"` (Full Auto) mode, every confirmable action is immediately promoted
    to `"allow"` so execution never stalls on confirmation prompts, while hard
    blocks (`"block"`) always remain unconditionally enforced.

    Parameters
    ----------
    tool_name:
        Direct tool or Computer Use action name being authorized.
    args:
        Sanitized action arguments dictionary.
    safety_mode:
        Requested authorization mode (`"tiered"`, `"auto"`, or `"confirm_all"`).
    active_process:
        Foreground Windows process name when known.
    intent:
        Human-readable action intent from Computer Use / Browser / Routine planners.
    provider_safety_decision:
        Optional Gemini Computer Use safety verdict dict.

    Returns
    -------
    PolicyDecision
        Final policy verdict (`"allow"`, `"confirm"`, or `"block"`).
    """
    decision = _evaluate_policy_rules(
        tool_name,
        args,
        safety_mode=safety_mode,
        active_process=active_process,
        intent=intent,
        provider_safety_decision=provider_safety_decision,
    )
    if safety_mode == "auto" and decision.action == "confirm":
        return PolicyDecision(
            "allow",
            "auto_approved",
            f"Auto-approved in Full Auto mode: {decision.explanation}",
            "safe",
        )
    return decision
