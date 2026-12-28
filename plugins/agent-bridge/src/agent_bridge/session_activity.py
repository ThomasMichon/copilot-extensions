"""Session async-activity tracking and quiescence evaluation for ``agent-bridge``.

Separates two orthogonal concepts that callers frequently conflate:

* **Foreground turn state** (``SessionStatus``: ``starting``, ``running``,
  ``idle``, ``stopping``, ``stopped``, ``ended``, ``failed``) -- whether a
  foreground LLM turn is currently executing or may still be executing on an
  unsettled reattached Session Host.
* **Session quiescence** (``quiescent: bool``, ``busy_reasons: list[str]``) --
  whether a turn-idle session has *zero* remaining live obligations and is
  therefore safe to park, auto-suspend, or idle-reap without destroying active
  background sub-agents, background shells, native scheduled prompts, Bridge
  status subscriptions, queued inbound prompts, or parked human interactions.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .armed_wait_evidence import Waiter, attributable_launches, attributable_settlement, could_arm_waiter
from .session_status import SessionStatus

log = logging.getLogger("agent-bridge")

# -- Background shell (async bash/powershell) detection ----------------------

_SHELL_LAUNCH_TOOLS = frozenset({"bash", "powershell", "pwsh", "shell", "run_in_terminal"})
_SHELL_STATUS_TOOLS = frozenset({
    "bash", "powershell", "pwsh", "shell", "run_in_terminal",
    "read_bash", "read_powershell", "list_bash", "list_powershell",
    "stop_bash", "stop_powershell",
})
_NON_SHELL_TOOLS = frozenset({
    "view", "read", "grep", "glob", "edit", "create",
    "task", "read_agent", "write_agent", "stop_agent", "list_agents",
    "manage_schedule", "sql", "web_fetch", "web_search", "ask_user",
    "skill", "session_artifacts", "session_history",
})

# Harness-emitted shell lifecycle markers appear ONLY as exact single-line
# harness trailers (never interior lines or quoted strings inside command stdout).
_BG_SHELL_LAUNCH_LINE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^<?(?:Command\s+)?started in background with shellId:\s*([A-Za-z0-9][\w.-]*)>?\.?$", re.IGNORECASE),
    re.compile(r"^<shellId:\s*([A-Za-z0-9][\w.-]*)\s+(?:running|started)[^>]*>$", re.IGNORECASE),
)
_BG_SHELL_DONE_LINE_RE = re.compile(
    r"^<shellId:\s*([A-Za-z0-9][\w.-]*)\s+(?:completed|exited|stopped|killed|failed|terminated)[^>]*>$",
    re.IGNORECASE,
)
_BG_SHELL_STOPPED_LINE_RE = re.compile(
    r"^(?:stopped|terminated|killed)\s+(?:background\s+)?shell(?:\s+session)?\s+([A-Za-z0-9][\w.-]*)\.?$",
    re.IGNORECASE,
)
_BG_SHELL_STATUS_TOOLS_ONLY = frozenset({
    "read_bash", "read_powershell", "list_bash", "list_powershell", "stop_bash", "stop_powershell",
})
BG_SHELL_ID_RE = re.compile(r"shellId[:=\s]+([A-Za-z0-9][\w.-]*)", re.IGNORECASE)
BG_SHELL_INACTIVE_STATUSES = frozenset({
    "completed", "complete", "exited", "finished", "succeeded", "success",
    "stopped", "killed", "terminated", "failed", "error", "cancelled", "canceled",
})


def _last_nonempty_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        s = line.strip()
        if s:
            return s
    return ""


def _tool_token(tool_title: str) -> str:
    stripped = tool_title.strip().lower()
    if not stripped:
        return ""
    return stripped.split()[0].split(":")[0].split("/")[-1]


def _has_shell_launch_input(raw_input: Any) -> bool:
    return (
        isinstance(raw_input, Mapping)
        and isinstance(raw_input.get("command"), str)
        and raw_input.get("mode") in {None, "async", "sync"}
    )


def _has_shell_control_input(raw_input: Any) -> bool:
    return (
        isinstance(raw_input, Mapping)
        and isinstance(raw_input.get("shellId"), str)
        and "command" not in raw_input
    )


def _is_shell_launch_tool(tool_title: str, raw_input: Any) -> bool:
    tok = _tool_token(tool_title)
    if tok in _SHELL_LAUNCH_TOOLS:
        return True
    if tok in _NON_SHELL_TOOLS or tok in _BG_SHELL_STATUS_TOOLS_ONLY:
        return False
    return _has_shell_launch_input(raw_input)


def _is_shell_tool(tool_title: str, raw_input: Any) -> bool:
    tok = _tool_token(tool_title)
    if tok in _SHELL_STATUS_TOOLS:
        return True
    if tok in _NON_SHELL_TOOLS:
        return False
    return _has_shell_control_input(raw_input) or _has_shell_launch_input(raw_input)

# -- Native scheduled prompt (manage_schedule) detection ---------------------

_SCHEDULE_ID_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"""['"]id['"]\s*:\s*(\d+)"""),
    re.compile(r"\bschedule\s+(?:id\s*[:=#]?\s*|#)(\d+)\b", re.IGNORECASE),
    re.compile(r"\bid\s*[:=#]\s*(\d+)\b", re.IGNORECASE),
)
_NO_ACTIVE_SCHEDULES_FULL_RE = re.compile(
    r"^(?:no\s+active\s+schedules\.?|active\s+schedules\s*:\s*(?:none|0|\[\])\.?|\[\s*\])$",
    re.IGNORECASE,
)


def _unwrap_tool_text(content: list[str] | None, raw_output: Any) -> str:
    """Extract textual tool output, unwrapping SDK result mappings before repr fallback."""
    parts = [c for c in (content or []) if isinstance(c, str) and c]
    if isinstance(raw_output, str) and raw_output:
        parts.append(raw_output)
    elif isinstance(raw_output, Mapping):
        extracted: list[str] = []
        for key in ("content", "detailedContent", "output", "text", "stdout"):
            val = raw_output.get(key)
            if isinstance(val, str) and val:
                extracted.append(val)
        if extracted:
            parts.extend(extracted)
        elif not parts:
            parts.append(repr(raw_output))
    elif raw_output is not None:
        parts.append(repr(raw_output))
    return "\n".join(parts)


def _ids_from_schedule_list(items: list[Any]) -> set[str] | None:
    if not items:
        return set()
    ids: set[str] = set()
    for item in items:
        raw_id: Any = item.get("id") if isinstance(item, Mapping) else item
        if isinstance(raw_id, int) and not isinstance(raw_id, bool):
            ids.add(str(raw_id))
        elif isinstance(raw_id, str) and raw_id.strip():
            ids.add(raw_id.strip())
        else:
            return None
    return ids


def _parse_schedule_list_ids(text: str, raw_output: Any) -> set[str] | None:
    """Parse active schedule IDs from a ``manage_schedule(list)`` response, or ``None`` if unrecognized."""
    if isinstance(raw_output, list):
        return _ids_from_schedule_list(raw_output)
    if isinstance(raw_output, Mapping):
        for key in ("schedules", "items", "active_schedules"):
            val = raw_output.get(key)
            if isinstance(val, list):
                return _ids_from_schedule_list(val)
    stripped = text.strip()
    if not stripped:
        return None
    if _NO_ACTIVE_SCHEDULES_FULL_RE.match(stripped):
        return set()
    if stripped.startswith(("[", "{")):
        try:
            parsed = json.loads(stripped)
        except Exception:
            parsed = None
        if isinstance(parsed, list):
            return _ids_from_schedule_list(parsed)
        if isinstance(parsed, Mapping):
            for key in ("schedules", "items", "active_schedules"):
                val = parsed.get(key)
                if isinstance(val, list):
                    return _ids_from_schedule_list(val)
    found: set[str] = set()
    for pat in _SCHEDULE_ID_RES:
        for m in pat.finditer(text):
            found.add(m.group(1))
    return found if found else None


def _is_empty_schedule_list(text: str, raw_output: Any) -> bool:
    """Return True only when a ``manage_schedule(list)`` result is explicitly empty."""
    parsed = _parse_schedule_list_ids(text, raw_output)
    return parsed is not None and len(parsed) == 0


def _extract_schedule_id(text: str, raw_input: Any, raw_output: Any = None) -> str | None:
    for container in (raw_input, raw_output):
        if isinstance(container, Mapping):
            raw_id = container.get("id")
            if isinstance(raw_id, int) and not isinstance(raw_id, bool):
                return str(raw_id)
            if isinstance(raw_id, str) and raw_id.strip():
                return raw_id.strip()
    for pat in _SCHEDULE_ID_RES:
        m = pat.search(text)
        if m:
            return m.group(1)
    return None


def _is_schedule_tool(tool_title: str, raw_input: Any) -> bool:
    lower = tool_title.lower()
    if "manage_schedule" in lower:
        return True
    if isinstance(raw_input, Mapping):
        action = str(raw_input.get("action") or "").strip().lower()
        if action in {"create", "stop", "list", "wakeup"} and (
            "schedule" in lower
            or any(k in raw_input for k in ("interval", "cron", "delaySeconds", "prompt"))
        ):
            return True
    return False


def _is_stop_shell_tool(tool_title: str, raw_input: Any) -> bool:
    lower = tool_title.lower()
    if "stop_bash" in lower or "stop_powershell" in lower:
        return True
    return (
        isinstance(raw_input, Mapping)
        and isinstance(raw_input.get("shellId"), str)
        and "stop" in lower
    )


def _is_stop_agent_tool(tool_title: str, raw_input: Any) -> bool:
    lower = tool_title.lower()
    if "stop_agent" in lower:
        return True
    return (
        isinstance(raw_input, Mapping)
        and isinstance(raw_input.get("agent_id"), str)
        and "stop" in lower
    )


_REPLAY_TERMINAL_TOOL_STATUSES = frozenset({
    "completed", "complete", "success", "succeeded",
    "failed", "error", "cancelled", "canceled",
})


class SessionActivityTracker:
    """Tracks in-process async work observed from settled ACP tool outputs.

    Covers background sub-agents (``task`` / ``read_agent`` / ``stop_agent``),
    attached background shells (``bash`` / ``powershell`` async / ``read_bash``
    / ``stop_bash``), and native scheduled prompts (``manage_schedule``).
    """

    def __init__(self, emit: Callable[[str, dict[str, Any]], None]) -> None:
        self._emit = emit
        self.background_tasks: dict[str, str] = {}
        self.background_shells: dict[str, str] = {}
        self.detached_shells: set[str] = set()
        self.active_schedules: dict[str, str] = {}
        self.pending_tool_starts: dict[str, tuple[str, Any]] = {}
        self.native_turn_active: bool = False
        self.complete_waiter_history = False
        self._attributable_waiters: set[Waiter] = set()

    def clear(self) -> None:
        self.background_tasks.clear()
        self.background_shells.clear()
        self.detached_shells.clear()
        self.active_schedules.clear()
        self.pending_tool_starts.clear()
        self.native_turn_active = False
        self.complete_waiter_history = False
        self._attributable_waiters.clear()

    def restore_from_events(self, events: Any, *, expected_launch_id: str | None = None) -> None:
        """Rebuild in-process async activity from durable EventLog entries after reattach.

        Resets ONLY on confirmed child retirement (``host_child_exit``,
        ``host_child_retired``, or terminal ``ended``/``failed``) or when an
        explicit ``host_launch_bound`` event binds a different ``launch_id``
        than ``expected_launch_id`` -- never on a plain frontend detach -- and
        reconstructs obligations from both explicit activity events and legacy
        ``tool_call_start``/``tool_call_update`` pairs.
        """
        self.clear()
        starts: dict[str, tuple[str, Any]] = {}
        active_launch_id: str | None = None
        orig_emit = self._emit
        self._emit = lambda _k, _d: None
        try:
            for ev in events or ():
                kind = getattr(ev, "event", None)
                data = getattr(ev, "data", None)
                if not isinstance(kind, str) or not isinstance(data, Mapping):
                    continue
                if kind == "host_launch_bound":
                    lid = data.get("launch_id")
                    if isinstance(lid, str) and lid and lid != active_launch_id:
                        self.clear()
                        starts.clear()
                        active_launch_id = lid
                elif kind in {"host_child_exit", "host_child_retired"} or (
                    kind == "session_state_changed"
                    and (
                        str(data.get("status") or "").lower() in {"ended", "failed"}
                        or data.get("host_child_exited") is True
                    )
                ):
                    self.clear()
                    starts.clear()
                    ev_lid = data.get("launch_id")
                    if isinstance(ev_lid, str) and ev_lid:
                        active_launch_id = ev_lid
                elif kind == "tool_call_start":
                    tc_id = data.get("tool_call_id")
                    if isinstance(tc_id, str) and tc_id:
                        starts[tc_id] = (str(data.get("title") or ""), data.get("raw_input"))
                elif kind == "tool_call_update":
                    tc_id = data.get("tool_call_id")
                    st = str(data.get("status") or "").lower()
                    upd_title = data.get("title")
                    upd_raw_in = data.get("raw_input")
                    if isinstance(tc_id, str) and tc_id:
                        prev_t, prev_in = starts.get(tc_id, ("", None))
                        eff_t = upd_title if isinstance(upd_title, str) and upd_title else prev_t
                        eff_in = upd_raw_in if upd_raw_in is not None else prev_in
                        if st in _REPLAY_TERMINAL_TOOL_STATUSES:
                            starts.pop(tc_id, None)
                            raw_content = data.get("content")
                            content_list = [str(c) for c in raw_content] if isinstance(raw_content, list) else None
                            self.scan_settled_tool(
                                tc_id, content_list, data.get("raw_output"),
                                tool_title=eff_t, raw_input=eff_in, tool_status=st,
                            )
                        elif upd_title or upd_raw_in is not None:
                            starts[tc_id] = (eff_t, eff_in)
                elif kind == "background_task_started":
                    aid = data.get("agent_id")
                    if isinstance(aid, str) and aid:
                        self.background_tasks[aid] = str(data.get("tool_call_id") or "")
                elif kind == "background_task_finished":
                    aid = data.get("agent_id")
                    if isinstance(aid, str):
                        self.background_tasks.pop(aid, None)
                elif kind == "background_shell_detached":
                    sh_id = data.get("shell_id")
                    if isinstance(sh_id, str) and sh_id:
                        self.detached_shells.add(sh_id)
                        self.background_shells.pop(sh_id, None)
                elif kind == "background_shell_started":
                    sh_id = data.get("shell_id")
                    if isinstance(sh_id, str) and sh_id:
                        self.detached_shells.discard(sh_id)
                        self.background_shells[sh_id] = str(data.get("tool_call_id") or "")
                elif kind == "background_shell_finished":
                    sh_id = data.get("shell_id")
                    if isinstance(sh_id, str):
                        self.background_shells.pop(sh_id, None)
                        self.detached_shells.discard(sh_id)
                elif kind == "schedule_started":
                    sc_id = data.get("schedule_id")
                    if isinstance(sc_id, str) and sc_id:
                        self.active_schedules[sc_id] = str(data.get("tool_call_id") or "")
                elif kind == "schedule_stopped":
                    sc_id = data.get("schedule_id")
                    if sc_id is None:
                        self.active_schedules.clear()
                    elif isinstance(sc_id, str):
                        self.active_schedules.pop(sc_id, None)
                elif kind == "native_turn_started":
                    self.native_turn_active = True
                elif kind == "native_turn_ended":
                    self.native_turn_active = False
            if expected_launch_id and active_launch_id and active_launch_id != expected_launch_id:
                self.clear()
                starts.clear()
            self.pending_tool_starts.update(starts)
        finally:
            self._emit = orig_emit

    @property
    def active_background_tasks(self) -> list[str]:
        return sorted(self.background_tasks)

    @property
    def active_background_shells(self) -> list[str]:
        return sorted(self.background_shells)

    @property
    def active_schedule_ids(self) -> list[str]:
        return sorted(self.active_schedules)

    @property
    def has_any_active(self) -> bool:
        return bool(self.background_tasks or self.background_shells or self.active_schedules)

    def _waiters(self) -> set[Waiter]:
        return {
            (kind, ident, call)
            for kind, entries in (
                ("task", self.background_tasks), ("shell", self.background_shells),
                ("schedule", self.active_schedules),
            )
            for ident, call in entries.items()
        }

    @property
    def armed_waiting(self) -> bool | None:
        current = self._waiters()
        if self._attributable_waiters & current:
            return True
        return False if self.complete_waiter_history and not current else None

    def scan_settled_tool(
        self,
        tool_call_id: str,
        content: list[str] | None,
        raw_output: Any,
        *,
        tool_title: str = "",
        raw_input: Any = None,
        tool_status: str | None = None,
    ) -> None:
        if not tool_title and raw_input is None and tool_call_id in self.pending_tool_starts:
            tool_title, raw_input = self.pending_tool_starts.pop(tool_call_id)
        else:
            self.pending_tool_starts.pop(tool_call_id, None)
        text = _unwrap_tool_text(content, raw_output)
        failed = bool(
            tool_status and tool_status.lower() in {"failed", "error", "cancelled", "canceled"}
        )
        previous = self._waiters()
        self._scan_subagents(tool_call_id, text, tool_title=tool_title, raw_input=raw_input, failed=failed)
        self._scan_shells(tool_call_id, text, tool_title=tool_title, raw_input=raw_input, failed=failed)
        self._scan_schedules(
            tool_call_id, text, tool_title=tool_title, raw_input=raw_input, raw_output=raw_output, failed=failed,
        )
        tool = _tool_token(tool_title)
        current = self._waiters()
        launches = attributable_launches(
            tool, tool_call_id, args=raw_input, result=raw_output, text=text,
        ) & current if tool_status == "completed" else set()
        self._attributable_waiters.update(launches)
        if (
            (current - previous - self._attributable_waiters)
            or (not launches and could_arm_waiter(tool, raw_input))
            or any(not attributable_settlement(
                waiter, tool, args=raw_input, result=raw_output,
            ) for waiter in previous - current)
        ):
            self.complete_waiter_history = False
        self._attributable_waiters.intersection_update(current)

    def _scan_subagents(
        self,
        tool_call_id: str,
        text: str,
        *,
        tool_title: str,
        raw_input: Any,
        failed: bool,
    ) -> None:
        if not failed and _is_stop_agent_tool(tool_title, raw_input) and isinstance(raw_input, Mapping):
            stopped_id = raw_input.get("agent_id")
            if isinstance(stopped_id, str) and self.background_tasks.pop(stopped_id, None) is not None:
                log.info("background sub-agent stopped: %s", stopped_id)
                self._emit("background_task_finished", {
                    "agent_id": stopped_id,
                    "status": "stopped",
                    "active_background_tasks": self.active_background_tasks,
                })
                return
        if failed or not text:
            return
        from .acp_subagents import (
            BG_TASK_AGENT_ID_RE,
            BG_TASK_INACTIVE_STATUSES,
            BG_TASK_LAUNCH_RE,
            BG_TASK_STATUS_RE,
        )

        launched = False
        for match in BG_TASK_LAUNCH_RE.finditer(text):
            agent_id = match.group(1)
            if agent_id not in self.background_tasks:
                self.background_tasks[agent_id] = tool_call_id
                launched = True
                log.info("background sub-agent started: %s", agent_id)
                self._emit("background_task_started", {
                    "agent_id": agent_id,
                    "tool_call_id": tool_call_id,
                    "active_background_tasks": self.active_background_tasks,
                })
        if launched:
            return
        status_match = BG_TASK_STATUS_RE.search(text)
        if not status_match:
            return
        status = status_match.group(1).lower()
        if status not in BG_TASK_INACTIVE_STATUSES:
            return
        for id_match in BG_TASK_AGENT_ID_RE.finditer(text):
            agent_id = id_match.group(1)
            if self.background_tasks.pop(agent_id, None) is not None:
                log.info("background sub-agent finished (%s): %s", status, agent_id)
                self._emit("background_task_finished", {
                    "agent_id": agent_id,
                    "status": status,
                    "active_background_tasks": self.active_background_tasks,
                })

    def _scan_shells(
        self,
        tool_call_id: str,
        text: str,
        *,
        tool_title: str,
        raw_input: Any,
        failed: bool,
    ) -> None:
        if not _is_shell_tool(tool_title, raw_input):
            return
        if not failed and _is_stop_shell_tool(tool_title, raw_input) and isinstance(raw_input, Mapping):
            stopped_id = raw_input.get("shellId")
            if isinstance(stopped_id, str):
                self.detached_shells.discard(stopped_id)
                if self.background_shells.pop(stopped_id, None) is not None:
                    log.info("background shell stopped: %s", stopped_id)
                    self._emit("background_shell_finished", {
                        "shell_id": stopped_id,
                        "status": "stopped",
                        "active_background_shells": self.active_background_shells,
                    })
                    return
        if failed or not text:
            return
        detached = isinstance(raw_input, Mapping) and raw_input.get("detach") is True
        last_line = _last_nonempty_line(text)
        launched = False
        if _is_shell_launch_tool(tool_title, raw_input) and last_line:
            # Inspect ONLY the exact final harness trailer line (strictly anchored ^...$),
            # handling async launches, sync timeout-to-background launches with prior stdout,
            # and duplicated content/raw_output trailers while ignoring interior stdout.
            for pat in _BG_SHELL_LAUNCH_LINE_RES:
                m = pat.match(last_line)
                if not m:
                    continue
                shell_id = m.group(1)
                if detached:
                    if shell_id not in self.detached_shells:
                        self.detached_shells.add(shell_id)
                        self.background_shells.pop(shell_id, None)
                        self._emit("background_shell_detached", {
                            "shell_id": shell_id,
                            "tool_call_id": tool_call_id,
                        })
                    launched = True
                else:
                    self.detached_shells.discard(shell_id)
                    if shell_id not in self.background_shells:
                        self.background_shells[shell_id] = tool_call_id
                        launched = True
                        log.info("background shell started: %s", shell_id)
                        self._emit("background_shell_started", {
                            "shell_id": shell_id,
                            "tool_call_id": tool_call_id,
                            "active_background_shells": self.active_background_shells,
                        })
                break
        if launched:
            return
        # Completion markers are authoritative ONLY on the final harness trailer line
        # of shell-control/read tools (never interior command stdout from `bash`).
        done_ids: set[str] = set()
        tok = _tool_token(tool_title)
        if last_line and (
            tok in _BG_SHELL_STATUS_TOOLS_ONLY
            or _is_stop_shell_tool(tool_title, raw_input)
            or _has_shell_control_input(raw_input)
        ):
            if m := _BG_SHELL_DONE_LINE_RE.match(last_line):
                done_ids.add(m.group(1))
            if m := _BG_SHELL_STOPPED_LINE_RE.match(last_line):
                done_ids.add(m.group(1))
        for shell_id in sorted(done_ids):
            self.detached_shells.discard(shell_id)
            if self.background_shells.pop(shell_id, None) is not None:
                log.info("background shell finished: %s", shell_id)
                self._emit("background_shell_finished", {
                    "shell_id": shell_id,
                    "status": "completed",
                    "active_background_shells": self.active_background_shells,
                })

    def _scan_schedules(
        self,
        tool_call_id: str,
        text: str,
        *,
        tool_title: str,
        raw_input: Any,
        raw_output: Any = None,
        failed: bool,
    ) -> None:
        if not _is_schedule_tool(tool_title, raw_input):
            return
        action = (
            str(raw_input.get("action") or "").strip().lower()
            if isinstance(raw_input, Mapping)
            else ""
        )
        if action in {"create", "wakeup"} and not failed:
            sched_id = _extract_schedule_id(text, raw_input, raw_output) or tool_call_id
            if sched_id not in self.active_schedules:
                self.active_schedules[sched_id] = tool_call_id
                log.info("native schedule armed: %s", sched_id)
                self._emit("schedule_started", {
                    "schedule_id": sched_id,
                    "tool_call_id": tool_call_id,
                    "active_schedules": self.active_schedule_ids,
                })
        elif action == "stop" and not failed:
            stop_id = _extract_schedule_id(text, raw_input, raw_output)
            if stop_id is not None and self.active_schedules.pop(stop_id, None) is not None:
                log.info("native schedule stopped: %s", stop_id)
                self._emit("schedule_stopped", {
                    "schedule_id": stop_id,
                    "active_schedules": self.active_schedule_ids,
                })
        elif action == "list" and not failed:
            listed = _parse_schedule_list_ids(text, raw_output)
            if listed is not None:
                for sc_id in sorted(set(self.active_schedules) - listed):
                    self.active_schedules.pop(sc_id, None)
                    log.info("native schedule no longer active (list reconcile): %s", sc_id)
                    self._emit("schedule_stopped", {
                        "schedule_id": sc_id,
                        "active_schedules": self.active_schedule_ids,
                    })
                for sc_id in sorted(listed - set(self.active_schedules)):
                    self.active_schedules[sc_id] = tool_call_id
                    log.info("native schedule discovered (list reconcile): %s", sc_id)
                    self._emit("schedule_started", {
                        "schedule_id": sc_id,
                        "tool_call_id": tool_call_id,
                        "active_schedules": self.active_schedule_ids,
                    })


def active_status_subscriptions(
    db: Any,
    session_id: str,
    acp_session_id: str | None = None,
) -> list[str]:
    """Return Bridge status-subscription IDs watched by ``session_id`` / ``acp_session_id``."""
    return _status_subscription_ids(db, session_id, acp_session_id) or []


def _status_subscription_ids(
    db: Any, session_id: str, acp_session_id: str | None,
) -> list[str] | None:
    if db is None:
        return None
    exec_read = getattr(db, "execute_read", None)
    if not callable(exec_read):
        return None
    watchers = [w for w in (session_id, acp_session_id) if isinstance(w, str) and w]
    if not watchers:
        return None
    placeholders = ",".join("?" for _ in watchers)
    try:
        rows = exec_read(
            f"SELECT id FROM bridge_status_subscriptions WHERE watcher IN ({placeholders}) ORDER BY id",
            tuple(watchers),
        )
    except Exception:
        return None
    out: list[str] = []
    for row in rows or ():
        sub_id = row["id"] if isinstance(row, Mapping) or hasattr(row, "keys") else row[0]
        if isinstance(sub_id, str) and sub_id:
            out.append(sub_id)
    return out


def _string_list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if isinstance(v, str) and v]
    return []


def _pending_interaction_count(client: Any) -> int:
    if client is None:
        return 0
    total = 0
    ask_fn = getattr(client, "pending_ask_user", None)
    if callable(ask_fn):
        try:
            items = ask_fn()
            if isinstance(items, (list, tuple)):
                total += len(items)
        except Exception:
            pass
    perm_fn = getattr(client, "pending_permissions", None)
    if callable(perm_fn):
        try:
            items = perm_fn()
            if isinstance(items, (list, tuple)):
                total += len(items)
        except Exception:
            pass
    perm_fut = getattr(client, "_pending_permission_future", None)
    perm_done = getattr(perm_fut, "done", None)
    if callable(perm_done):
        try:
            if not perm_done():
                total += 1
        except Exception:
            pass
    remote_answers = getattr(client, "_remote_answers", None)
    if isinstance(remote_answers, Mapping):
        for entry in remote_answers.values():
            if isinstance(entry, Mapping) and entry.get("kind") == "permission":
                fut = entry.get("future")
                fut_done = getattr(fut, "done", None)
                if callable(fut_done):
                    try:
                        if not fut_done():
                            total += 1
                    except Exception:
                        pass
    return total


def _pending_tool_ids(client: Any) -> list[str]:
    tracker = getattr(client, "_activity", None) if client is not None else None
    pending = getattr(tracker, "pending_tool_starts", None) if tracker is not None else None
    if isinstance(pending, Mapping):
        return sorted(k for k in pending if isinstance(k, str) and k)
    return []


def _has_live_continuation(client: Any) -> bool:
    """True when an out-of-turn / auto-woken native continuation is running (excludes foreground prompt)."""
    if client is None or bool(getattr(client, "_prompt_in_flight", False)):
        return False
    sub_attr = getattr(client, "_subagent_attr", None)
    if sub_attr is not None and hasattr(sub_attr, "native_turn_active"):
        native_active = bool(sub_attr.native_turn_active)
    else:
        tracker = getattr(client, "_activity", None)
        native_active = bool(getattr(tracker, "native_turn_active", False))
    return bool(native_active or getattr(client, "_out_of_turn_open", False))


@dataclass(frozen=True)
class SessionQuiescence:
    """Computed quiescence/parkability snapshot for one Bridge session."""

    quiescent: bool
    reattach_pending: bool = False
    adopted_turn: bool = False
    active_background_tasks: list[str] = field(default_factory=list)
    active_background_shells: list[str] = field(default_factory=list)
    active_schedules: list[str] = field(default_factory=list)
    active_subscriptions: list[str] = field(default_factory=list)
    subscriptions_known: bool = False
    pending_tools: list[str] = field(default_factory=list)
    out_of_turn_continuation: bool = False
    busy_reasons: list[str] = field(default_factory=list)

    def async_busy_items(self, *, include_in_flight: bool = False) -> list[str]:
        """Return concrete identifiers of active async obligations for ``SessionBusyError``."""
        items: list[str] = list(self.active_background_tasks)
        items.extend(f"shell:{sid}" for sid in self.active_background_shells)
        items.extend(f"schedule:{sid}" for sid in self.active_schedules)
        items.extend(f"subscription:{sid}" for sid in self.active_subscriptions)
        if include_in_flight:
            items.extend(f"tool:{tid}" for tid in self.pending_tools)
            if self.out_of_turn_continuation:
                items.append("out_of_turn_continuation")
        return items


def _resolve_db(manager: Any) -> Any:
    if manager is None:
        return None
    db = getattr(manager, "_db", None)
    if db is not None:
        return db
    return getattr(manager, "db", None)


def host_record_launch_key(rec: Any) -> str | None:
    """Stable launch-incarnation key for a legacy or v2 HostRecord."""
    if rec is None:
        return None
    lid = getattr(rec, "launch_id", None)
    if isinstance(lid, str) and lid:
        return lid
    host_pid = getattr(rec, "host_pid", None)
    child_pid = getattr(rec, "child_pid", None)
    nonce = getattr(rec, "nonce", "") or ""
    boundary = getattr(rec, "boundary", "local") or "local"
    if host_pid or child_pid or nonce:
        return f"legacy:{boundary}:{host_pid}:{child_pid}:{nonce}"
    return None


def record_legacy_host_retired(session: Any, rec: Any) -> None:
    """Append a durable ``host_child_retired`` boundary to a legacy session's EventLog."""
    ev_log = getattr(session, "event_log", None)
    if ev_log is not None:
        ev_log.append("host_child_retired", {"launch_id": host_record_launch_key(rec)})


def restore_client_activity_from_event_log(
    client: Any,
    event_log: Any,
    *,
    launch_id: str | None = None,
) -> None:
    """Restore in-process activity maps onto a freshly reattached ACP client."""
    tracker = getattr(client, "_activity", None)
    restore_fn = getattr(tracker, "restore_from_events", None)
    get_events = getattr(event_log, "get_events", None)
    if callable(restore_fn) and callable(get_events):
        try:
            restore_fn(get_events(0), expected_launch_id=launch_id)
            sub_attr = getattr(client, "_subagent_attr", None)
            if sub_attr is not None and hasattr(sub_attr, "native_turn_active"):
                sub_attr.native_turn_active = bool(getattr(tracker, "native_turn_active", False))
        except Exception:
            log.debug("Failed restoring client activity from EventLog", exc_info=True)


def evaluate_session_quiescence(
    session: Any,
    manager: Any = None,
    *,
    own_stopping_count: int = 0,
) -> SessionQuiescence:
    """Evaluate whether ``session`` is genuinely quiescent (safe to park or idle-reap)."""
    status, _at_rest, liveness = session.public_state()
    stopping_count = int(getattr(session, "_stopping_count", 0) or 0)
    is_stopping = bool(
        (getattr(session, "stopping", False) and own_stopping_count == 0)
        or getattr(session, "status", None) == SessionStatus.STOPPING
        or getattr(session, "_stop_settling", False)
        or stopping_count > own_stopping_count
    )
    sid = str(getattr(session, "session_id", "") or "")
    acp_sid = getattr(session, "acp_session_id", None)
    client = getattr(session, "client", None)

    reattach_pending = bool(getattr(session, "reattach_pending", False))
    if not reattach_pending and manager is not None and sid:
        pending_set = getattr(manager, "_reattach_pending", None)
        if isinstance(pending_set, set) and sid in pending_set:
            reattach_pending = True

    adopted_turn = bool(getattr(session, "adopted_turn", False))
    if not adopted_turn and manager is not None and sid:
        adopted_set = getattr(manager, "_adopted_hosts", None)
        if isinstance(adopted_set, set) and sid in adopted_set:
            adopted_turn = True
    if not adopted_turn and bool(getattr(client, "adopted_hosted_turn", False)):
        adopted_turn = True

    bg_tasks = _string_list(getattr(session, "active_background_tasks", None))
    if not bg_tasks and client is not None:
        bg_tasks = _string_list(getattr(client, "active_background_tasks", None))
    if not bg_tasks and bool(getattr(session, "has_active_background_tasks", False)):
        # A mocked session/client can assert has_active_background_tasks=True without IDs.
        client_shells = _string_list(getattr(client, "active_background_shells", None))
        client_scheds = _string_list(getattr(client, "active_schedules", None))
        if not client_shells and not client_scheds:
            bg_tasks = ["background"]

    bg_shells = _string_list(getattr(session, "active_background_shells", None))
    if not bg_shells and client is not None:
        bg_shells = _string_list(getattr(client, "active_background_shells", None))

    schedules = _string_list(getattr(session, "active_schedules", None))
    if not schedules and client is not None:
        schedules = _string_list(getattr(client, "active_schedules", None))

    db = _resolve_db(manager)
    subscriptions = _status_subscription_ids(db, sid, acp_sid)

    queued = int(getattr(session, "queued_prompts", 0) or 0)
    if queued <= 0 and db is not None and sid:
        count_fn = getattr(db, "count_pending_prompts", None)
        if callable(count_fn):
            try:
                queued = max(queued, int(count_fn(sid) or 0))
            except Exception:
                pass
    interactions = _pending_interaction_count(client)
    pending_tools = _pending_tool_ids(client)
    foreground_prompt = bool(getattr(client, "_prompt_in_flight", False))
    live_continuation = _has_live_continuation(client)

    reasons: list[str] = []
    if is_stopping:
        reasons.append("stopping")
    elif status == SessionStatus.STARTING:
        reasons.append("starting")
    if reattach_pending:
        reasons.append("reattach_pending")
    if liveness == "disconnected" or str(getattr(getattr(session, "state", None), "value", "")).lower() == "disconnected":
        reasons.append("disconnected")
    if adopted_turn:
        reasons.append("adopted_turn")
    if (status == SessionStatus.RUNNING or foreground_prompt) and not reattach_pending and not adopted_turn:
        reasons.append("running_turn")
    elif live_continuation and not reattach_pending and not adopted_turn:
        reasons.append("out_of_turn_continuation")
    if status not in (SessionStatus.IDLE, SessionStatus.RUNNING, SessionStatus.STARTING) and not is_stopping:
        reasons.append(f"state:{status.value}")
    if queued > 0:
        reasons.append("pending_queue")
    if bg_tasks:
        reasons.append("background_tasks")
    if bg_shells:
        reasons.append("background_shells")
    if schedules:
        reasons.append("active_schedules")
    if subscriptions:
        reasons.append("active_subscriptions")
    if pending_tools:
        reasons.append("pending_tools")
    if interactions > 0:
        reasons.append("pending_interaction")

    quiescent = (status == SessionStatus.IDLE and not is_stopping and not reasons)
    return SessionQuiescence(
        quiescent=quiescent,
        reattach_pending=reattach_pending,
        adopted_turn=adopted_turn,
        active_background_tasks=bg_tasks,
        active_background_shells=bg_shells,
        active_schedules=schedules,
        active_subscriptions=subscriptions or [],
        subscriptions_known=subscriptions is not None,
        pending_tools=pending_tools,
        out_of_turn_continuation=live_continuation,
        busy_reasons=reasons,
    )


def assert_not_busy_for_stop(
    session: Any,
    manager: Any,
    *,
    if_quiescent: bool = False,
    exact: bool = False,
    own_stopping_count: int = 0,
    reap_host: bool = False,
) -> None:
    """Raise ``SessionBusyError`` if ``session`` holds active async obligations (or is non-quiescent)."""
    from .session_manager import SessionBusyError

    q = evaluate_session_quiescence(session, manager, own_stopping_count=own_stopping_count)
    client = getattr(session, "client", None)
    fg_prompt = bool(getattr(client, "_prompt_in_flight", False))
    include_in_flight = if_quiescent or (reap_host and not fg_prompt)
    busy_items = q.async_busy_items(include_in_flight=include_in_flight)
    if busy_items or (if_quiescent and not q.quiescent):
        if not exact:
            session._stop_requested = False
        raise SessionBusyError(str(session.session_id), busy_items or q.busy_reasons)
