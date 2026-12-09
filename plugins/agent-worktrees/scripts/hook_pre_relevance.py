"""Conservative, filesystem-free pre-tool relevance using the guards' predicates."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any


_READ_TOOLS = frozenset({"view", "rg", "glob"})
SHELL_READ_HEADS = (
    "Get-Date", "Get-Item", "Get-ChildItem", "Get-Content", "Get-Location", "pwd", "ls", "cat",
)
_SAFE_READ_SHELL = re.compile(
    r"[ \t]*(?:" + "|".join(re.escape(head) for head in SHELL_READ_HEADS)
    + r")(?:[ \t]+[A-Za-z0-9_./:\\?*=-]+)*[ \t]*",
    re.IGNORECASE,
)
_GUARDS = (
    "pr_supersede_guard.py", "statelessness_guard.py",
    "cross_repo_guard.py", "anchor_write_guard.py",
)


def is_irrelevant(payload: dict[str, Any], contextual: bool, load_guard: Callable[[str], Any]) -> bool:
    # Cell admission and uncertain input retain the original policy path.
    if contextual or not isinstance(payload, dict):
        return False
    if "toolCalls" in payload:
        forms = load_guard("tool_call_forms.py")
        if forms is None:
            return False
        try:
            events = forms.tool_events(payload, strict=True)
        except (TypeError, ValueError):
            return False
        return bool(events) and all(
            is_irrelevant(event, contextual, load_guard) for event in events
        )
    tool = str(payload.get("toolName") or payload.get("tool_name") or "")
    if tool not in _READ_TOOLS and tool not in {
        "bash", "sh", "shell", "powershell", "pwsh", "cmd", "run",
        "run_command", "execute", "exec", "terminal",
    }:
        return False
    command = None
    for name in _GUARDS:
        guard = load_guard(name)
        if guard is None or not hasattr(guard, "SHELL_TOOLS"):
            return False
        if tool in getattr(guard, "WRITE_TOOLS", ()):
            return False
        if tool not in guard.SHELL_TOOLS:
            continue
        args = guard._as_args(payload.get("toolArgs") if "toolArgs" in payload
                              else payload.get("tool_input"))
        command = guard._pick(args, guard.CMD_ARG_KEYS)
        # Reject non-read grammar before importing the remaining policy modules.
        if not command or not _SAFE_READ_SHELL.fullmatch(command):
            return False
        write_verbs = getattr(guard, "_WRITE_VERBS", None)
        if write_verbs is not None and write_verbs.search(command):
            return False
        close_attempts = getattr(guard, "_find_close_attempts", None)
        try:
            found = close_attempts(command, tool) if close_attempts is not None else None
        except (TypeError, ValueError):
            return False
        if found[0] if isinstance(found, tuple) else found:
            return False
    # No quoted text, substitutions, separators, redirection, or arbitrary programs.
    return tool in _READ_TOOLS or bool(_SAFE_READ_SHELL.fullmatch(command or ""))
