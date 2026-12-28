"""Incremental transcript fold and Stop-intent rollback helpers for ``session_end``."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from typing import Any

from . import config as cfg, psmux_restore_store, tracking

_BUSY_EVENT_TYPES = frozenset({
    "user.message",
    "assistant.turn_start",
    "assistant.message",
    "assistant.reasoning",
    "tool.execution_start",
    "tool.execution_complete",
    "permission.requested",
})
_SETTLED_EVENT_TYPES = frozenset({"assistant.turn_end", "assistant.idle", "session.idle"})
_BOUNDARY_EVENT_TYPES = frozenset({"session.start", "session.resume", "session.handoff"})
_INPUT_REQUESTED_TYPES = frozenset({"elicitation.requested", "user_input.requested"})
_INPUT_COMPLETED_TYPES = frozenset({"elicitation.completed", "user_input.completed"})
_INPUT_CLEARED_TYPES = frozenset({"session.shutdown", "session.error", "session.idle", "assistant.idle"})


class TranscriptFold:
    """Incremental streaming transcript fold that never skips split/partial trailing records."""

    def __init__(self, events_path: Path) -> None:
        self._path = events_path
        self._offset = 0
        self._open_tools: set[str] = set()
        self._open_subagents: set[str] = set()
        self._pending_permissions: set[str] = set()
        self._pending_inputs: set[str] = set()
        self._busy = False
        self._saw_any = False

    def _reset(self) -> None:
        self._open_tools.clear()
        self._open_subagents.clear()
        self._pending_permissions.clear()
        self._pending_inputs.clear()
        self._busy = False

    def refresh(self) -> str | None:
        try:
            if not self._path.is_file():
                return "transcript unreadable" if self._saw_any else None
            size = self._path.stat().st_size
            if size < self._offset:
                self._offset = 0
                self._saw_any = False
                self._reset()
            trailing_incomplete = False
            with self._path.open("rb") as handle:
                if self._offset:
                    handle.seek(self._offset)
                while True:
                    line_start = handle.tell()
                    raw_line = handle.readline()
                    if not raw_line:
                        break
                    # Never advance past a split/partial trailing record: wait until it ends with '\n'.
                    if not raw_line.endswith(b"\n"):
                        self._offset = line_start
                        trailing_incomplete = True
                        break
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        self._offset = handle.tell()
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        # A malformed line at EOF may still be mid-flush; retain start offset and fail closed.
                        if handle.tell() >= size:
                            self._offset = line_start
                            trailing_incomplete = True
                            break
                        self._offset = handle.tell()
                        continue
                    self._offset = handle.tell()
                    if not isinstance(ev, dict):
                        continue
                    self._saw_any = True
                    etype = ev.get("type")
                    raw_data = ev.get("data")
                    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
                    sub_id = ev.get("agentId") or data.get("agentId")
                    subagent = bool(sub_id or data.get("parentToolCallId"))
                    if etype in _BOUNDARY_EVENT_TYPES and not subagent:
                        self._reset()
                    call_id = data.get("toolCallId")
                    req_id = data.get("requestId")
                    if etype == "subagent.started":
                        marker = str(sub_id or call_id or ev.get("id") or "")
                        if marker:
                            self._open_subagents.add(marker)
                    elif etype in {"subagent.completed", "subagent.failed"}:
                        for key in (sub_id, call_id):
                            if key:
                                self._open_subagents.discard(str(key))
                    elif etype == "tool.execution_start" and isinstance(call_id, str) and call_id:
                        if data.get("toolName") == "ask_user" and not subagent:
                            self._pending_inputs.add(call_id)
                        else:
                            self._open_tools.add(call_id)
                    elif etype == "tool.execution_complete" and isinstance(call_id, str) and call_id:
                        self._open_tools.discard(call_id)
                        self._pending_inputs.discard(call_id)
                    elif etype == "permission.requested":
                        self._pending_permissions.add(str(req_id or ev.get("id") or "permission"))
                    elif etype == "permission.completed" and req_id:
                        self._pending_permissions.discard(str(req_id))
                    elif etype in _INPUT_REQUESTED_TYPES and not subagent:
                        self._pending_inputs.add(str(req_id or call_id or ev.get("id") or "input"))
                    elif etype in _INPUT_COMPLETED_TYPES and not subagent:
                        for key in (req_id, call_id):
                            if key:
                                self._pending_inputs.discard(str(key))
                    elif etype in _INPUT_CLEARED_TYPES and not subagent:
                        if etype == "session.shutdown":
                            self._reset()
                            continue
                        self._pending_inputs.clear()
                        if etype in {"assistant.idle", "session.idle"}:
                            self._pending_permissions.clear()
                    if etype in _BUSY_EVENT_TYPES or etype in _SETTLED_EVENT_TYPES:
                        if not subagent:
                            self._busy = etype in _BUSY_EVENT_TYPES
        except FileNotFoundError:
            if not self._saw_any:
                return None
            return "transcript unreadable"
        except OSError:
            return "transcript unreadable"
        if trailing_incomplete:
            return "incomplete trailing transcript record"
        if not self._saw_any:
            return None
        if self._open_subagents:
            return "active background sub-agent in transcript"
        if self._pending_permissions or self._pending_inputs:
            return "unanswered permission or user input in transcript"
        if self._open_tools:
            return "in-flight tool call in transcript"
        if self._busy:
            return "active turn in transcript"
        return None


def snapshot_restore_state(
    worktree_id: str, project: str | None,
) -> tuple[bytes | None, dict[str, Any] | None]:
    """Capture prior stop marker bytes and last-live snapshot before persisting Stop intent."""
    effective_project = project or cfg.project_name()
    stop_path = psmux_restore_store._stop_marker_path(effective_project, worktree_id)
    prior_stop: bytes | None = None
    try:
        prior_stop = stop_path.read_bytes()
    except OSError:
        prior_stop = None
    prior_live = psmux_restore_store.load_last_live(worktree_id, project=effective_project)
    return prior_stop, prior_live


def read_stop_marker_bytes(worktree_id: str, project: str | None) -> bytes | None:
    effective_project = project or cfg.project_name()
    stop_path = psmux_restore_store._stop_marker_path(effective_project, worktree_id)
    try:
        return stop_path.read_bytes()
    except OSError:
        return None


def restore_prior_stop_state(
    worktree_id: str,
    project: str | None,
    *,
    prior_stop: bytes | None,
    written_stop: bytes | None,
    prior_live: dict[str, Any] | None,
) -> None:
    """Conditionally roll back our Stop marker and restore last-live snapshot on pre-signal refusal."""
    effective_project = project or cfg.project_name()
    stop_path = psmux_restore_store._stop_marker_path(effective_project, worktree_id)
    try:
        stop_path.parent.mkdir(parents=True, exist_ok=True)
        with tracking._RecordLock(stop_path, require_sidecar=True):
            try:
                current = stop_path.read_bytes()
            except OSError:
                current = None
            if written_stop is None or current != written_stop:
                return
            if prior_stop is None:
                stop_path.unlink(missing_ok=True)
            else:
                fd, tmp = tempfile.mkstemp(prefix=".stop-restore-", suffix=".tmp", dir=str(stop_path.parent))
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(prior_stop)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(tmp, stop_path)
                finally:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
        if prior_live is not None:
            psmux_restore_store.save_last_live(prior_live)
    except Exception:
        pass
