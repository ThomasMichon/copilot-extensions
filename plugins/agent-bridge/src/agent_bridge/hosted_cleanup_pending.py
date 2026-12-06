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

Bridge generations overlap during a cutover and share the ledger, so every
read-decide-write or read-decide-remove runs under one inter-process lock:
no generation can remove an entry another has just replaced with a live
survivor. A lock that stays busy fails closed (pending, never settled).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import threading
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from single_instance_lease import AlreadyRunningError, SingleInstance

from .session_host.spawner import RemoteSpawnCleanupPendingError

_POLL_S = 0.05
# One process's threads queue here first; the lease then serializes the
# bridge generations (processes) that share the directory.
_LOCK = threading.Lock()
_LEASE_NAME = "ledger.lock"
_LEASE_TIMEOUT_S = 5.0
_LEASE_POLL_S = 0.02


class HostedCleanupPendingError(RemoteSpawnCleanupPendingError):
    """A previous launch's processes have not been confirmed to exit."""

    def __init__(self) -> None:
        super().__init__(
            "A previous launch of this session has not finished exiting; retry once it has"
        )


class HostedLedgerBusyError(OSError):
    """Another bridge process held the ledger lock past its bound."""

    def __init__(self) -> None:
        super().__init__("The hosted cleanup ledger is busy in another bridge process")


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


@contextlib.contextmanager
def _exclusive() -> Iterator[None]:
    """Hold the ledger across this process's threads and every bridge process.

    Raises :class:`HostedLedgerBusyError` when another process keeps the lock
    past the bound; callers treat that as pending.
    """
    with _LOCK:
        directory = _directory()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        lease = SingleInstance(
            directory, service="agent-bridge-hosted-cleanup-pending", lock_name=_LEASE_NAME,
        )
        deadline = time.monotonic() + _LEASE_TIMEOUT_S
        while True:
            try:
                lease.acquire()
                break
            except AlreadyRunningError as exc:
                if time.monotonic() >= deadline:
                    raise HostedLedgerBusyError() from exc
                time.sleep(_LEASE_POLL_S)
        try:
            yield
        finally:
            lease.release()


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
    session_id: str, pids: list[int], starts: Mapping[int, str | None], *, elevated: bool = False,
) -> bool:
    """Hold ``pids`` (with their launch identities) pending until they exit.

    Each pid is held by the identity ``starts`` retained for it -- the one
    it carried at launch or when the reap's census enumerated it -- never one
    read now, which could belong to a process that reused the pid. A pid
    without a retained identity is held until the pid itself is gone. A pid
    already gone is skipped. Returns whether anything is pending; an
    unreadable entry is left in place and counts as pending. Raises
    :class:`HostedLedgerBusyError` (an ``OSError``) when the ledger lock
    stays busy, as for any other failure to record.
    """
    path = _path(session_id)
    with _exclusive():
        try:
            entry = _read(path) or {"session_id": session_id, "elevated": False, "processes": []}
        except (OSError, ValueError):
            return True
        held = {(item["pid"], item["start"]) for item in entry["processes"]}
        for pid in dict.fromkeys(pid for pid in pids if pid):
            start = starts.get(pid)
            if (pid, start) not in held and not exited(pid, start):
                entry["processes"].append({"pid": pid, "start": start})
        entry["elevated"] = bool(entry.get("elevated")) or elevated
        if entry["processes"]:
            _write(path, entry)
        return bool(entry["processes"])


def settled(session_id: str, grace: float | None = None) -> bool:
    """Whether every process held for the session has exited, waiting ``grace`` s.

    Defaults to the elevated grace for an entry that holds another user's
    processes. A settled entry is removed; an unreadable one never settles,
    nor does one whose lock another bridge process keeps busy.
    """
    from .hosted_transport_launch import _REAP_GRACE_S, ELEVATED_EXIT_GRACE_S

    path = _path(session_id)
    deadline: float | None = None
    while True:
        try:
            with _exclusive():
                entry = _read(path)
                if entry is None:
                    return True
                # Read, decided and removed under one hold: no other
                # generation can have replaced the entry in between.
                if all(exited(item["pid"], item["start"]) for item in entry["processes"]):
                    with contextlib.suppress(FileNotFoundError):
                        path.unlink()
                    return True
        except (OSError, ValueError):
            return False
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
            try:
                with _exclusive():
                    entry = _read(other)
                    if entry is not None and all(
                        exited(item["pid"], item["start"]) for item in entry["processes"]
                    ):
                        other.unlink()
            except HostedLedgerBusyError:
                return
            except (OSError, ValueError):
                continue


def require_settled(session_id: str) -> None:
    """Refuse a launch while a previous one's processes may still be running.

    Blocking (bounded by the exit grace); call it off the event loop.
    """
    _sweep(_path(session_id))
    if not settled(session_id):
        raise HostedCleanupPendingError()
