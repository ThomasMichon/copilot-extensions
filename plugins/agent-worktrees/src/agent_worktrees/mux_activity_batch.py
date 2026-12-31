"""Bounded, metadata-only native transcript observations for the Bridge owner."""

from __future__ import annotations

import json
from itertools import islice
import math
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, TextIO

import psutil  # type: ignore[import-untyped]
from agent_procutil.owned_budget import OwnedExecutionBudget
from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned
from agent_remote_driver.mux_creation import is_psmux

from . import locks, procs, sessions

_MAX_ROWS = 24
_MAX_INPUT = 20_000
_MAX_TAIL = 256 * 1024
_MAX_EVENTS = 256
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})")
_BOUNDARIES = frozenset({"session.start", "session.resume", "session.reset"})
_IDLE = frozenset({"session.idle", "assistant.idle"})
_EVENTS = _BOUNDARIES | {
    "user.message", "assistant.turn_start", "assistant.turn_end", "assistant.idle",
    "session.idle", "abort", "session.shutdown", "session.error", "session.autopilot_stopped",
    "tool.execution_start", "tool.execution_complete", "permission.requested", "permission.completed",
    "user_input.requested", "user_input.completed", "elicitation.requested", "elicitation.completed",
}


class _IncompletePaneRead(RuntimeError):
    """No more native reads may run in this batch."""


def _panes(mux: str, names: set[str], *, deadline: float | None = None) -> list[str]:
    if is_psmux(mux):
        from agent_remote_driver.mux_observation import observe_psmux_many

        return [
            f"{name}|{pane.pane_id}|{pane.pid}|{result.incarnation}"
            for name, result in observe_psmux_many(sorted(names), timeout=0.55, with_pid=True).items()
            if result.status == "present" and name in names
            for pane in result.panes if not pane.dead and pane.pid is not None
        ]
    if (
        sys.platform not in ("linux", "darwin")
        or deadline is None or not math.isfinite(deadline) or not 0 < deadline - time.monotonic() <= 2.5
    ):
        raise _IncompletePaneRead("enclosing-scope-unavailable")
    budget = OwnedExecutionBudget(deadline, cleanup_reserve=0.2)
    predicates = [f"#{{==:#{{session_name}},{name}}}" for name in sorted(names)]
    where = predicates.pop()
    for other in predicates:
        where = f"#{{||:{other},{where}}}"
    try:
        result = run_caller_owned(
            [mux, "list-panes", "-a", "-f", where, "-F",
             "#{session_name}|#{pane_id}|#{pane_pid}|#{session_id}:#{session_created}|#{pane_dead}"],
            timeout=0.55, max_stdout_bytes=128 * 1024, max_stderr_bytes=4096,
            budget=budget, borrow_parent_scope=True,
        )
    except OwnedCleanupError as error:
        # The enclosing caller, not this short-lived worker, settles the group.
        raise _IncompletePaneRead("enclosing-cleanup-required") from error
    except (OSError, RuntimeError, subprocess.SubprocessError):
        raise _IncompletePaneRead("pane-read-incomplete") from None
    if result.returncode:
        return []
    return [line.rpartition("|")[0] for line in result.stdout.splitlines()
            if line.endswith("|0") and line.count("|") == 4 and line.partition("|")[0] in names]


def _birth_order(token: str | None) -> tuple[int, ...] | None:
    if not token or not token.isascii():
        return None
    parts = token.split(":")
    if not all(part.isdecimal() and len(part) <= 20 for part in parts):
        return None
    if sys.platform == "darwin":
        if len(parts) != 2 or int(parts[0]) == 0 or int(parts[1]) >= 1_000_000:
            return None
    elif len(parts) != 1:
        return None
    return tuple(map(int, parts))


def _lineage(directory: Path) -> dict[int, dict[str, Any]]:
    """Read only the named conversation's lock PIDs and their ancestry."""
    table: dict[int, dict[str, Any]] = {}
    try:
        if not stat.S_ISDIR(directory.lstat().st_mode):
            return {}
        with os.scandir(directory) as entries:
            names = [entry.name for entry in islice(entries, 257)]
        if len(names) > 256:
            return {}
        pids = [int(match[1]) for name in names if (
            match := re.fullmatch(r"inuse\.([1-9][0-9]{0,9})\.lock", name)
        ) is not None]
        if len(pids) > 4:
            return {}
        for pid in pids:
            expected_born: str | None = None
            for _ in range(24):
                if not pid or pid in table:
                    break
                born = locks.process_start_time(pid)
                if not born or (expected_born is not None and born != expected_born):
                    break
                try:
                    parent: object = (
                        psutil.Process(pid).ppid() if sys.platform == "darwin" else procs.parent_pid(pid)
                    )
                except psutil.Error:
                    break
                if type(parent) is not int or parent <= 0 or locks.process_start_time(pid) != born:
                    break
                parent_born = locks.process_start_time(parent)
                child_order, parent_order = _birth_order(born), _birth_order(parent_born)
                if child_order is None or parent_order is None or parent_order > child_order:
                    break
                table[pid] = {"ppid": parent}
                pid = parent
                expected_born = parent_born
    except OSError:
        return {}
    return table


def _fingerprint(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _compact_events(data: bytes, *, clipped: bool) -> list[dict[str, Any]] | None:
    if not data.endswith(b"\n"):
        return None
    if clipped:
        data = data.partition(b"\n")[2]
    events: list[dict[str, Any]] = []
    # Older bytes are irrelevant after an explicit session boundary. A damaged
    # or incomplete suffix is not proof of a settled request.
    for line in reversed(data.splitlines()):
        try:
            item = json.loads(line)
        except (ValueError, UnicodeError, RecursionError):
            return None
        if not isinstance(item, dict) or not isinstance(kind := item.get("type"), str):
            return None
        if kind not in _EVENTS:
            continue
        payload = item.get("data")
        if not isinstance(payload, dict):
            return None
        if item.get("agentId") or payload.get("agentId") or payload.get("parentToolCallId"):
            continue
        # Do not transfer transcript prose, arguments, outputs or credentials.
        fields = {
            key: val for key in ("toolName", "toolCallId", "requestId")
            if isinstance(val := payload.get(key), str) and _TOKEN.fullmatch(val)
        }
        timestamp = item.get("timestamp")
        try:
            timestamp_valid = (
                isinstance(timestamp, str) and len(timestamp) <= 40 and _STAMP.fullmatch(timestamp) is not None
                or isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool) and math.isfinite(timestamp)
            )
        except OverflowError:
            return None
        if not timestamp_valid:
            return None
        events.append({"type": kind, "timestamp": timestamp, "data": fields})
        if len(events) > _MAX_EVENTS:
            return None
        if kind in _BOUNDARIES or kind in _IDLE:
            return list(reversed(events))
    return None


def _tail(
    path: Path, binding: dict[str, Any], prior: object,
) -> tuple[list[int], list[dict[str, Any]] | None] | None:
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or not before.st_size:
            return None
        fingerprint = _fingerprint(before)
        if prior == [binding, fingerprint]:
            return fingerprint, None
        offset = max(0, before.st_size - _MAX_TAIL)
        with path.open("rb") as stream:
            if _fingerprint(os.fstat(stream.fileno())) != fingerprint:
                return None
            stream.seek(offset)
            data = stream.read(_MAX_TAIL)
            if (
                len(data) != before.st_size - offset
                or _fingerprint(os.fstat(stream.fileno())) != fingerprint
            ):
                return None
        events = _compact_events(data, clipped=offset > 0)
        return (fingerprint, events) if events is not None else None
    except OSError:
        return None


def _binding(
    native: str, worktree: str, mux: str, table: dict[int, dict[str, Any]], panes: list[str],
) -> dict[str, Any] | None:
    expected_name = sessions.mux_session_name(worktree)
    result = sessions.mux_binding_for_session(
        native, mux=mux, expected_session_name=expected_name,
        include_incarnation=True, _snapshot=(table, panes),
    )
    if result is None:
        return None
    if (
        result.get("session_name") != expected_name
        or not re.fullmatch(r"%[0-9]+", str(result.get("pane_id", "")))
        or not re.fullmatch(r"\$[0-9]+:[0-9]+", str(result.get("session_incarnation", "")))
        or not result.get("pane_start_time") or not result.get("copilot_start_time")
    ):
        return None
    return {**result, "worktree_id": worktree}


def read_batch(stream: TextIO, *, deadline: float | None = None) -> dict[str, Any]:
    try:
        return _read_batch(stream, deadline=deadline)
    except _IncompletePaneRead as error:
        return {"version": 1, "rows": [], "incomplete": str(error)}


def _read_batch(stream: TextIO, *, deadline: float | None) -> dict[str, Any]:
    candidates = json.loads(stream.read(_MAX_INPUT + 1))
    if not isinstance(candidates, list) or not 1 <= len(candidates) <= _MAX_ROWS:
        raise ValueError("invalid mux activity candidate batch")
    requests: dict[tuple[str, str], Any] = {}
    for row in candidates:
        if not isinstance(row, dict):
            raise ValueError("invalid mux activity candidate")
        native, worktree = row.get("session_id"), row.get("worktree_id")
        if (
            not isinstance(native, str) or not _TOKEN.fullmatch(native)
            or not isinstance(worktree, str) or not _TOKEN.fullmatch(worktree)
        ):
            raise ValueError("invalid mux activity identity")
        requests[native, worktree] = row.get("prior")

    identities: dict[str, set[str]] = {}
    for _, worktree in requests:
        identities.setdefault(sessions.mux_session_name(worktree), set()).add(worktree)
    names = {name for name, worktrees in identities.items() if len(worktrees) == 1}
    if not names:
        return {"version": 1, "rows": []}
    mux = sessions._mux_bin()
    initial = _panes(mux, names, deadline=deadline)
    root = sessions._session_state_dir()
    rows = []
    for (native, worktree), prior in requests.items():
        if sessions.mux_session_name(worktree) not in names:
            continue
        directory = root / native
        table = _lineage(directory) if initial else {}
        if not table or (binding := _binding(native, worktree, mux, table, initial)) is None:
            continue
        path = directory / "events.jsonl"
        if (tail := _tail(path, binding, prior)) is not None:
            rows.append((native, worktree, path, binding, *tail))

    verified = []
    current = _panes(mux, names, deadline=deadline) if rows else []
    for native, worktree, path, binding, fingerprint, events in rows:
        try:
            if _fingerprint(path.lstat()) != fingerprint:
                continue
        except OSError:
            continue
        if (
            not current or _binding(native, worktree, mux, _lineage(path.parent), current) != binding
            or locks.process_start_time(binding["pane_pid"]) != binding["pane_start_time"]
        ):
            continue
        verified.append({
            "session_id": native, "worktree_id": worktree, "binding": binding,
            "fingerprint": fingerprint, "events": events,
        })
    return {"version": 1, "rows": verified}
