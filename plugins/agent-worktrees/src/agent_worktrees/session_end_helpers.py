"""Incremental transcript fold and Stop-intent rollback helpers for ``session_end``."""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

from agent_procutil import no_window_kwargs

from . import config as cfg, locks, psmux_restore_store, tracking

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

    def __init__(self, events_path: Path, *, require_quiescence: bool = False) -> None:
        self._path = events_path
        self._require_quiescence = require_quiescence
        self._offset = 0
        self._open_tools: set[str] = set()
        self._open_subagents: set[str] = set()
        self._pending_permissions: set[str] = set()
        self._pending_inputs: set[str] = set()
        self._busy = False
        self._saw_any = False
        self._saw_quiescent_boundary = False

    def _reset(self) -> None:
        self._open_tools.clear()
        self._open_subagents.clear()
        self._pending_permissions.clear()
        self._pending_inputs.clear()
        self._busy = False
        self._saw_quiescent_boundary = False

    def refresh(self, *, require_quiescence: bool | None = None) -> str | None:
        must_be_quiescent = (
            self._require_quiescence if require_quiescence is None else require_quiescence
        )
        try:
            if not self._path.is_file():
                if self._saw_any:
                    return "transcript unreadable"
                return "no transcript evidence of quiescence" if must_be_quiescent else None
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
                            self._saw_quiescent_boundary = True
                            continue
                        self._pending_inputs.clear()
                        if etype in {"assistant.idle", "session.idle"}:
                            self._pending_permissions.clear()
                            self._saw_quiescent_boundary = True
                    if etype in _BUSY_EVENT_TYPES or etype in _SETTLED_EVENT_TYPES:
                        if not subagent:
                            self._busy = etype in _BUSY_EVENT_TYPES
                            if etype in _SETTLED_EVENT_TYPES:
                                self._saw_quiescent_boundary = True
                            elif etype in _BUSY_EVENT_TYPES:
                                self._saw_quiescent_boundary = False
        except FileNotFoundError:
            if self._saw_any:
                return "transcript unreadable"
            return "no transcript evidence of quiescence" if must_be_quiescent else None
        except OSError:
            return "transcript unreadable"
        if trailing_incomplete:
            return "incomplete trailing transcript record"
        if not self._saw_any:
            return "no transcript evidence of quiescence" if must_be_quiescent else None
        if self._open_subagents:
            return "active background sub-agent in transcript"
        if self._pending_permissions or self._pending_inputs:
            return "unanswered permission or user input in transcript"
        if self._open_tools:
            return "in-flight tool call in transcript"
        if self._busy:
            return "active turn in transcript"
        if must_be_quiescent and not self._saw_quiescent_boundary:
            return "no confirmed quiescent turn boundary in transcript"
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


def restore_prior_stop_state(
    worktree_id: str,
    project: str | None,
    *,
    prior_stop: bytes | None,
    attempt_token: str,
    prior_live: dict[str, Any] | None,
) -> None:
    """Conditionally roll back our exact Stop marker (by ``attempt_token``) and last-live snapshot."""
    effective_project = project or cfg.project_name()
    stop_path = psmux_restore_store._stop_marker_path(effective_project, worktree_id)
    try:
        stop_path.parent.mkdir(parents=True, exist_ok=True)
        with tracking._RecordLock(stop_path, require_sidecar=True):
            try:
                current_data = json.loads(stop_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return
            if (
                not isinstance(current_data, dict)
                or current_data.get("attempt_token") != attempt_token
            ):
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
                psmux_restore_store.restore_last_live_if_absent(prior_live)
    except Exception:
        pass


_PSMUX_RELEASE_RE = re.compile(r"\b(\d+)\.(\d+)(?:\.\d+)?\b")


def parse_psmux_major_minor(raw: str | None) -> tuple[int, int] | None:
    """Extract ``(major, minor)`` from a PSMux ``-V`` or ``#{version}`` string."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    match = _PSMUX_RELEASE_RE.search(raw.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def query_psmux_client_version(mux_bin: str) -> str | None:
    """Read the selected PSMux executable's ``-V`` release string."""
    try:
        res = subprocess.run(
            [mux_bin, "-V"],
            capture_output=True,
            text=True,
            timeout=5,
            encoding="utf-8",
            errors="replace",
            **no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    text = (res.stdout or res.stderr or "").strip()
    return text or None


def resolve_psmux_pane_target(
    named_session: str,
    pane_id: str,
    *,
    client_version: str | None,
    server_version: str | None,
) -> tuple[str | None, str | None]:
    """Select exact session-scoped PSMux pane target syntax by client/server release.

    Matches ``docs/testing/optional-native-mux-companion-navigation.md``:
    - 3.3.x client against 3.3.x or 3.4.x server -> ``session:%id``
    - 3.4.x client against 3.4.x server -> ``session:.%id``
    - 3.4.x client against retained 3.3.x server -> refuse before mutation
    - Other or unrecognized release lines -> refuse before mutation
    """
    client_mm = parse_psmux_major_minor(client_version)
    server_mm = parse_psmux_major_minor(server_version)
    if client_mm is None or server_mm is None:
        return None, (
            f"Unrecognized PSMux client ({client_version!r}) or server ({server_version!r}) "
            "release; refusing pane mutation"
        )
    if client_mm == (3, 3) and server_mm in {(3, 3), (3, 4)}:
        return f"{named_session}:{pane_id}", None
    if client_mm == (3, 4) and server_mm == (3, 4):
        return f"{named_session}:.{pane_id}", None
    if client_mm == (3, 4) and server_mm == (3, 3):
        return None, (
            f"PSMux {client_version!r} client cannot safely send pane-ID targets to "
            f"retained {server_version!r} server"
        )
    return None, (
        f"Unsupported PSMux client ({client_version!r}) / server ({server_version!r}) pair; "
        "refusing pane mutation"
    )


def verify_expected_incarnation(
    copilot_pid: int,
    *,
    expected_pid: int | None,
    expected_started_at: float | None,
) -> str | None:
    """Verify caller-supplied registered process incarnation before Stop write or signaling."""
    if expected_pid is not None and copilot_pid != expected_pid:
        return (
            f"Live Copilot process PID {copilot_pid} does not match expected "
            f"registered PID {expected_pid}"
        )
    if expected_started_at is not None:
        try:
            import psutil  # type: ignore[import-untyped]

            observed_create = float(psutil.Process(copilot_pid).create_time())
        except Exception as exc:
            return f"Could not verify Copilot process start time for PID {copilot_pid}: {exc}"
        if abs(observed_create - expected_started_at) >= 1e-4:
            return (
                f"Live Copilot process PID {copilot_pid} start time does not match "
                "registered process incarnation"
            )
    return None


def list_session_panes(session_name: str, mux_bin: str) -> list[dict[str, Any]] | None:
    """List every pane across every window in ``session_name`` with its incarnation."""
    fmt = "#{session_name}\t#{window_index}.#{pane_index}\t#{pane_id}\t#{pane_pid}\t#{session_id}:#{session_created}\t#{version}"
    try:
        result = subprocess.run(
            [mux_bin, "list-panes", "-a", "-F", fmt],
            capture_output=True,
            text=True,
            timeout=5,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    from agent_remote_driver.mux_creation import is_psmux as _is_psmux

    psmux_backend = _is_psmux(mux_bin)
    panes: list[dict[str, Any]] = []
    pane_sessions: dict[str, set[str]] = {}
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) not in (5, 6):
            continue
        found_session, window_pane, pane_id, pane_pid_raw, incarnation = parts[:5]
        server_version = parts[5].strip() if len(parts) == 6 and parts[5].strip() else None
        if not psmux_backend and found_session and pane_id:
            pane_sessions.setdefault(pane_id, set()).add(found_session)
        if found_session != session_name:
            continue
        obj_id, _, created = incarnation.rpartition(":")
        if not window_pane or not pane_id or not obj_id or not created.isdecimal():
            return None
        try:
            pane_pid = int(pane_pid_raw)
        except ValueError:
            return None
        panes.append({
            "session_name": found_session,
            "window_pane": window_pane,
            "pane_id": pane_id,
            "pane_pid": pane_pid,
            "session_incarnation": incarnation,
            "server_version": server_version,
        })
    for pane in panes:
        others = (
            []
            if psmux_backend
            else sorted(pane_sessions.get(pane["pane_id"], set()) - {session_name})
        )
        pane["linked_sessions"] = others
    return panes


def finalize_lock_for_record(record: tracking.WorktreeRecord) -> Any | None:
    """Resolve the owning worktree repository's ``FinalizeLock``, or ``None`` if unavailable."""
    from . import finalize

    try:
        config = cfg.load_config(project=record.repo) if record.repo else cfg.load_config()
        repo = tracking._repo_for_record(config, record)
        if repo is not None and getattr(repo, "worktree_root", None):
            return finalize.FinalizeLock(
                Path(repo.worktree_root) / ".finalize.lock",
                timeout=10,
                stale_after=3600,
            )
    except Exception:
        return None
    return None


def finite_timeout(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid timeout {value!r}") from exc
    if not math.isfinite(parsed) or parsed < 0.0:
        raise argparse.ArgumentTypeError("timeout must be a finite non-negative number")
    return parsed


def copilot_still_alive(pid: int, expected_start: str) -> bool:
    """Identity-pinned liveness check using OS process birth token (fail-closed if unreadable)."""
    current = locks.process_start_time(pid)
    if current is not None:
        return current == expected_start
    return bool(locks.pid_alive(pid))
