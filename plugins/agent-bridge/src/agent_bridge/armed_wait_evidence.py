"""Qualify public waiter claims separately from conservative teardown markers."""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any

Waiter = tuple[str, str, str]
_TASK_RECEIPT = re.compile(r"^Agent started in background with agent_id: ([A-Za-z0-9][\w-]*)(?=\.|\s|$)")
_SHELLS = frozenset({"bash", "powershell", "pwsh", "shell", "run_in_terminal"})
_TERMINAL = frozenset({"completed", "failed", "stopped", "cancelled", "idle", "exited", "terminated"})


def _schedule_id(value: Any) -> str | None:
    if type(value) is int and value >= 0:
        return str(value)
    return value if isinstance(value, str) and value.isdecimal() else None


def _schedule_ids(values: Any) -> set[str] | None:
    if not isinstance(values, list):
        return None
    ids: set[str] = set()
    for item in values:
        sid = _schedule_id(item.get("id")) if isinstance(item, Mapping) else _schedule_id(item)
        if sid is None:
            return None
        ids.add(sid)
    return ids


def attributable_launches(
    tool: str, call_id: str, *, args: Any, result: Any, text: str,
) -> set[Waiter]:
    """Use an actual waiter tool's own settled receipt, not prose from another tool."""
    if not isinstance(args, Mapping):
        return set()
    if tool == "task" and type(args.get("timeout")) is int and args["timeout"] == 0:
        match = _TASK_RECEIPT.match(text.lstrip())
        return {("task", match[1], call_id)} if match else set()
    if tool in _SHELLS and args.get("detach") is not True and isinstance(result, Mapping):
        shell_id = result.get("shellId")
        if isinstance(shell_id, str) and shell_id and result.get("status") in ("running", "started"):
            return {("shell", shell_id, call_id)}
    if tool == "manage_schedule" and isinstance(result, Mapping):
        action = args.get("action")
        if action in ("create", "wakeup"):
            schedule_id = _schedule_id(result.get("id"))
            if schedule_id is not None and (action == "create" or schedule_id == _schedule_id(args.get("id"))):
                return {("schedule", schedule_id, call_id)}
        if action == "list" and (ids := _schedule_ids(result.get("schedules"))) is not None:
            return {("schedule", sid, call_id) for sid in ids}
    return set()


def could_arm_waiter(tool: str, args: Any) -> bool:
    if not isinstance(args, Mapping):
        return False
    return bool(
        tool == "task" and "timeout" in args
        or args.get("mode") == "async" and args.get("detach") is not True and isinstance(args.get("command"), str)
        or tool == "manage_schedule" and args.get("action") in ("create", "wakeup")
    )


def attributable_settlement(waiter: Waiter, tool: str, *, args: Any, result: Any) -> bool:
    if not isinstance(args, Mapping) or not isinstance(result, Mapping):
        return False
    kind, identity, _ = waiter
    if kind == "schedule" and tool == "manage_schedule":
        if args.get("action") == "list" and (ids := _schedule_ids(result.get("schedules"))) is not None:
            return identity not in ids
        return (
            args.get("action") == "stop" and _schedule_id(args.get("id")) == identity
            and _schedule_id(result.get("id")) == identity and result.get("status") == "stopped"
        )
    status = result.get("status")
    if not isinstance(status, str) or status not in _TERMINAL:
        return False
    if kind == "task" and tool in ("read_agent", "stop_agent"):
        return args.get("agent_id") == result.get("agent_id") == identity
    if kind == "shell" and tool in ("read_bash", "stop_bash", "read_powershell", "stop_powershell"):
        return args.get("shellId") == result.get("shellId") == identity
    return False
