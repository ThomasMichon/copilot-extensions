"""Windows exec tool-event context shared by admission, policy and transport."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

Payload = dict[str, object]

_SHELL_TOOLS = frozenset({
    "bash", "sh", "shell", "powershell", "pwsh", "cmd", "run", "run_command",
    "execute", "exec", "terminal",
})
_READ_TOOLS = frozenset({"view", "rg", "glob"})
_SHELL_READ_HEADS = frozenset({
    "get-date", "get-item", "get-childitem", "get-content", "get-location", "pwd", "ls", "cat",
})
_CMD_ARG_KEYS = ("command", "cmd", "script", "commandLine", "commandline", "input")
_LINE_CONTINUATION = re.compile(r"[\\`^]\r?\n")


def _extract_shell_command(payload: Payload) -> str | None:
    tool = payload.get("toolName") or payload.get("tool_name")
    if not isinstance(tool, str) or tool not in _SHELL_TOOLS:
        return None
    raw_args = payload.get("toolArgs") if "toolArgs" in payload else payload.get("tool_input")
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            args: Any = parsed if isinstance(parsed, dict) else {"command": raw_args}
        except (ValueError, TypeError):
            args = {"command": raw_args}
    elif isinstance(raw_args, dict):
        args = raw_args
    else:
        return None
    for key in _CMD_ARG_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def may_need_pr_observations(payload: Payload) -> bool:
    """Strict superset of pr_supersede_guard.needs_observations before loading guards."""
    if "toolCalls" in payload:
        return True
    cmd = _extract_shell_command(payload)
    return cmd is not None and "close" in _LINE_CONTINUATION.sub("", cmd).lower()


def may_be_irrelevant_pre(payload: Payload) -> bool:
    """Strict superset of hook_pre_relevance.is_irrelevant before loading guards."""
    if "toolCalls" in payload:
        return True
    tool = payload.get("toolName") or payload.get("tool_name")
    if not isinstance(tool, str):
        return False
    if tool in _READ_TOOLS:
        return True
    cmd = _extract_shell_command(payload)
    if not cmd:
        return False
    parts = cmd.lstrip(" \t").split(None, 1)
    return bool(parts) and parts[0].lower() in _SHELL_READ_HEADS

# Forward the caller's switches rather than using the resident's environment.
POLICY_ENV_KEYS = (
    "AGENT_WORKTREES_NUDGE", "AGENT_WORKTREES_AGENDA_NUDGE",
    "AGENT_WORKTREES_NUDGE_CALLS", "AGENT_WORKTREES_NUDGE_MINUTES",
    "AGENT_WORKTREES_STATELESS_GUARD", "CROSS_REPO_GUARD", "CROSS_REPO_GUARD_MODE",
    "ANCHOR_WRITE_GUARD", "ANCHOR_WRITE_GUARD_MODE", "PR_SUPERSEDE_GUARD", "PR_SUPERSEDE_GUARD_MODE",
)


def caller_elevated() -> bool:
    """Observe the client process's elevation, not the resident's token."""
    try:
        import ctypes

        return bool(getattr(ctypes, "windll").shell32.IsUserAnAdmin())
    except Exception:
        return False


def normalize_event(payload: Payload) -> Payload:
    """Apply the replaced native hook's defaults without overriding event fields."""
    event = dict(payload)
    if "sessionId" not in event:
        event["sessionId"] = os.environ.get("COPILOT_AGENT_SESSION_ID")
    if "cwd" not in event:
        event["cwd"] = (
            event["workingDirectory"] if "workingDirectory" in event
            else os.environ.get("COPILOT_PROJECT_DIR")
        )
    return event


def normalize_entry(payload: Payload, *, deferred: bool) -> Payload:
    """Normalize before admission, without moving profile-owned session state."""
    override = os.environ.get("AGENT_HOME", "").strip()
    if override:
        os.environ["AGENT_HOME"] = str(Path.home() / override)
    if deferred:
        event = payload.get("event")
        return {**payload, "event": normalize_event(event)} if isinstance(event, dict) else payload
    return normalize_event(payload)


def policy_payload(kind: str, payload: Payload, *, elevated: bool) -> Payload:
    """Build the resident's native-policy request from the caller's context."""
    native = normalize_event(payload)
    if kind == "postToolUse":
        # Accounting and target invalidation consume the invocation, never its output.
        native.pop("toolResult", None)
        native.pop("tool_result", None)
    metadata: Payload = {
        "nativePolicy": 1,
        "environment": {key: os.environ.get(key) for key in POLICY_ENV_KEYS},
    }
    if kind == "preToolUse":
        metadata["callerElevated"] = elevated
    native["_agentWorktrees"] = metadata
    return native
