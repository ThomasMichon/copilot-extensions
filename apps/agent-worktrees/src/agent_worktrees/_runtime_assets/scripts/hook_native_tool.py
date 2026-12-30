"""Windows exec tool-event context shared by admission, policy and transport."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

Payload = dict[str, object]

_SHELL = frozenset("bash sh shell powershell pwsh cmd run run_command execute exec terminal".split())
_READ = frozenset("get-date get-item get-childitem get-content get-location pwd ls cat".split())
_KEYS = ("command", "cmd", "script", "commandLine", "commandline", "input")
_CONT = re.compile(r"[\\`^]\r?\n")


def _shell_cmd(payload: Payload) -> str | None:
    if (payload.get("toolName") or payload.get("tool_name")) not in _SHELL:
        return None
    raw = payload.get("toolArgs") if "toolArgs" in payload else payload.get("tool_input")
    if isinstance(raw, str):
        try:
            args: Any = json.loads(raw)
        except (ValueError, TypeError):
            args = None
        args = args if isinstance(args, dict) else {"command": raw}
    elif isinstance(raw, dict):
        args = raw
    else:
        return None
    return next((v for k in _KEYS if isinstance(v := args.get(k), str) and v), None)


def may_need_pr_observations(payload: Payload) -> bool:
    if "toolCalls" in payload:
        return True
    cmd = _shell_cmd(payload)
    return cmd is not None and "close" in _CONT.sub("", cmd).lower()


def may_be_irrelevant_pre(payload: Payload) -> bool:
    if "toolCalls" in payload or (payload.get("toolName") or payload.get("tool_name")) in ("view", "rg", "glob"):
        return True
    cmd = _shell_cmd(payload)
    return cmd is not None and (parts := cmd.lstrip(" \t").split(None, 1)) != [] and parts[0].lower() in _READ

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
