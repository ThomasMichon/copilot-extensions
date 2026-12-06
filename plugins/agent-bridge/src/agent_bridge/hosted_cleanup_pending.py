"""Custody of hosted transport processes not yet seen to exit.

Stopping a hosted SSH/command transport signals its child tree and Host by
the identity recorded at launch, but a process can outlive that cleanup: a
sudo-wrapped elevated child runs as another user and exits only on the stdin
EOF its Host's death delivers. Until such a process is confirmed gone, a
relaunch for the same session would start a second agent on the same
conversation. Each reap therefore records what it signalled in a small
durable ledger, which outlives the Host record and a bridge restart, and every
hosted launch first requires the session's entry to settle. Settling only
observes: a process counts as exited once its recorded start-time identity is
positively gone (a reused pid included), and evidence that cannot be read
keeps it pending; nothing here signals or elevates.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from .session_host.spawner import RemoteSpawnCleanupPendingError

_POLL_S = 0.05
_LOCK = threading.Lock()


class HostedCleanupPendingError(RemoteSpawnCleanupPendingError):
    """A previous launch's processes have not been confirmed to exit."""

    def __init__(self) -> None:
        super().__init__(
            "A previous launch of this session has not finished exiting; retry once it has"
        )


def _directory() -> Path:
    from .config import config_dir

    return Path(os.path.abspath(config_dir())) / "hosted-cleanup-pending"


def _path(session_id: str) -> Path:
    return _directory() / f"{hashlib.sha256(session_id.encode('utf-8')).hexdigest()[:32]}.json"


def _read(path: Path) -> dict[str, Any] | None:
    """The entry at ``path``, ``None`` without one; a malformed entry raises."""
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(entry, dict):
        raise ValueError("malformed hosted cleanup ledger entry")
    processes = entry.get("processes")
    if not isinstance(processes, list) or not all(
        isinstance(item, dict) and type(item.get("pid")) is int
        and (item.get("start") is None or isinstance(item.get("start"), str))
        for item in processes
    ):
        raise ValueError("malformed hosted cleanup ledger entry")
    return entry


def _write(path: Path, entry: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(entry, handle)
    os.replace(temporary, path)


def exited(pid: int, start: str | None) -> bool:
    """Whether the process recorded as ``(pid, start)`` is confirmed gone.

    Only positive evidence counts: the pid no longer exists or is a zombie,
    or it now carries a different start-time identity than ``start``. A
    process whose state or identity cannot be read stays pending, and one
    recorded without an identity stays pending until its pid is gone.
    """
    from zdd.diagnostics import process_start_time

    from .hosted_transport_launch import _process_gone

    if start:
        from zdd.process_exit import observe_original_exit

        with contextlib.suppress(Exception):
            return observe_original_exit(pid, start)
    if _process_gone(pid):
        return True
    current = process_start_time(pid) if start else None
    return current is not None and current != start


def record(
    session_id: str, pids: list[int], starts: dict[int, str | None], *, elevated: bool = False,
) -> bool:
    """Hold ``pids`` (with their launch identities) pending until they exit.

    A pid already gone is skipped; one without a retained identity is held by
    the identity it has now. Returns whether anything is pending; an
    unreadable entry is left in place and counts as pending.
    """
    from zdd.diagnostics import process_start_time

    path = _path(session_id)
    with _LOCK:
        try:
            entry = _read(path) or {"session_id": session_id, "elevated": False, "processes": []}
        except (OSError, ValueError):
            return True
        held = {(item["pid"], item["start"]) for item in entry["processes"]}
        for pid in dict.fromkeys(pid for pid in pids if pid):
            start = starts.get(pid) or process_start_time(pid)
            if (pid, start) not in held and not exited(pid, start):
                entry["processes"].append({"pid": pid, "start": start})
        entry["elevated"] = bool(entry.get("elevated")) or elevated
        if entry["processes"]:
            _write(path, entry)
        return bool(entry["processes"])


def settled(session_id: str, grace: float | None = None) -> bool:
    """Whether every process held for the session has exited, waiting ``grace`` s.

    Defaults to the elevated grace for an entry that holds another user's
    processes. A settled entry is removed; an unreadable one never settles.
    """
    from .hosted_transport_launch import _REAP_GRACE_S, ELEVATED_EXIT_GRACE_S

    path = _path(session_id)
    deadline: float | None = None
    while True:
        with _LOCK:
            try:
                entry = _read(path)
            except (OSError, ValueError):
                return False
            if entry is None:
                return True
            if all(exited(item["pid"], item["start"]) for item in entry["processes"]):
                with contextlib.suppress(FileNotFoundError):
                    path.unlink()
                return True
        if deadline is None:
            wait = grace if grace is not None else (
                ELEVATED_EXIT_GRACE_S if entry.get("elevated") else _REAP_GRACE_S
            )
            deadline = time.monotonic() + wait
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_S)


def _sweep(keep: Path) -> None:
    """Remove other sessions' entries whose processes have all exited."""
    with contextlib.suppress(OSError):
        for other in _directory().glob("*.json"):
            if other == keep:
                continue
            with _LOCK, contextlib.suppress(OSError, ValueError):
                entry = _read(other)
                if entry is not None and all(
                    exited(item["pid"], item["start"]) for item in entry["processes"]
                ):
                    other.unlink()


def require_settled(session_id: str) -> None:
    """Refuse a launch while a previous one's processes may still be running.

    Blocking (bounded by the exit grace); call it off the event loop.
    """
    _sweep(_path(session_id))
    if not settled(session_id):
        raise HostedCleanupPendingError()
