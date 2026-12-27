"""Durable custody of a hosted transport launch until it is confirmed gone.

Stopping a hosted command transport asks its Session Host to stop its own
tree (see :mod:`.hosted_transport_launch`), but processes can outlive that
request: a sudo-wrapped elevated child runs as another user and exits only on
the stdin EOF its Host's death delivers, and a Host may be unreachable. Until
every member of a launch is confirmed gone, a relaunch for the same session
would start a second agent on the same conversation.

Each launch therefore writes its members -- the Host and child by their
creation-pinned start tokens, and the Host's process group when it leads one
-- to a per-launch entry *before* anything is signalled. The entry outlives
the Host record and a bridge restart, and every hosted launch first requires
all of its session's entries to settle. Settling only observes: a member is
gone on positive evidence alone, and evidence that cannot be read keeps it
pending; nothing here signals or elevates.

Entries are keyed by session and launch nonce, so one launch's release never
names another's entry. Bridge generations overlap during a cutover and share
the ledger, so every read-decide-write or read-decide-remove runs under one
inter-process lock; a lock that stays busy fails closed (pending, never
settled), as does an unreadable entry.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import threading
import time
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from single_instance_lease import AlreadyRunningError, SingleInstance

from .session_host.index_writer import (
    LedgerJob,
    acquire_by,
    critical_section,
    lock_deadline,
    run_index_job,
    warn_if_on_loop,
)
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

    def __init__(self, detail: str | None = None) -> None:
        super().__init__(
            detail or "A previous launch of this session has not finished exiting; retry once it has"
        )


class HostedLedgerBusyError(OSError):
    """Another bridge process held the ledger lock past its bound."""

    def __init__(self) -> None:
        super().__init__("The hosted cleanup ledger is busy in another bridge process")


def _directory() -> Path:
    from .config import config_dir

    return Path(os.path.abspath(config_dir())) / "hosted-cleanup-pending"


def _digest(value: str, length: int) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def _path(session_id: str, nonce: str) -> Path:
    """The entry of one launch: never the name of another launch's entry."""
    return _directory() / f"{_digest(session_id, 32)}.{_digest(nonce, 16)}.json"


def _read(path: Path) -> dict[str, Any] | None:
    """The entry at ``path``, ``None`` without one; a malformed entry raises."""
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(entry, dict):
        raise ValueError("malformed hosted cleanup ledger entry")
    processes, groups = entry.get("processes"), entry.get("groups", [])
    incomplete_index = entry.get("evidence") == "incomplete-index"
    if not isinstance(processes, list) or not all(
        isinstance(item, dict) and type(item.get("pid")) is int
        and (item.get("start") is None or isinstance(item.get("start"), str))
        for item in processes
    ) or not isinstance(groups, list) or not all(
        isinstance(item, dict) and type(item.get("pgid")) is int
        and (
            isinstance(item.get("leader_start"), str)
            or (incomplete_index and "leader_start" in item and item["leader_start"] is None)
        )
        for item in groups
    ):
        raise ValueError("malformed hosted cleanup ledger entry")
    return entry


@contextlib.contextmanager
def _exclusive() -> Iterator[None]:
    """Hold the ledger across this process's threads and every bridge process.

    Raises :class:`HostedLedgerBusyError` when another thread or process
    keeps the lock past the bound; callers treat that as pending. The
    process gate and the lease share that one bound, which for an index
    writer job starts at its submission
    (:func:`~.session_host.index_writer.lock_deadline`), so a job queued past
    it is refused before it creates anything. An async caller runs it on the
    index writer (:func:`require_settled_async`).
    """
    warn_if_on_loop("Hosted cleanup ledger")
    deadline = lock_deadline(_LEASE_TIMEOUT_S)
    if not acquire_by(_LOCK, deadline):
        raise HostedLedgerBusyError()
    try:
        directory = _directory()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        lease = SingleInstance(
            directory, service="agent-bridge-hosted-cleanup-pending", lock_name=_LEASE_NAME,
        )
        while True:
            try:
                lease.acquire()
                break
            except AlreadyRunningError as exc:
                if time.monotonic() >= deadline:
                    raise HostedLedgerBusyError() from exc
                time.sleep(_LEASE_POLL_S)
        try:
            with critical_section():
                yield
        finally:
            lease.release()
    finally:
        _LOCK.release()


def _write(path: Path, entry: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    durable = entry.get("evidence") == "incomplete-index"
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(entry, handle)
            if durable:
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    if durable and os.name == "posix":
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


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


def group_gone(pgid: int, leader_start: str | None) -> bool:
    """Whether the process group the Host led as ``pgid`` is confirmed empty.

    The kernel keeps a group's id from being reused while any member lives,
    so the number now naming another process (or no group at all) proves the
    original group empty. A group that still answers -- including one whose
    members run as another user -- or evidence that cannot be read is not.
    """
    from zdd.diagnostics import process_start_time

    killpg = getattr(os, "killpg", None)
    if killpg is None:
        return False
    try:
        killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    except OSError:
        return False
    # Without a pin only positive group absence, not identity comparison,
    # can settle the held group.
    current = process_start_time(pgid) if leader_start else None
    return current is not None and current != leader_start


def members_gone(entry: Mapping[str, Any]) -> bool:
    """Whether every process and group an entry holds is confirmed gone."""
    return all(exited(item["pid"], item["start"]) for item in entry["processes"]) and all(
        group_gone(item["pgid"], item["leader_start"]) for item in entry.get("groups", [])
    )


def hold(
    session_id: str, nonce: str, processes: Iterable[tuple[int, str | None]],
    groups: Iterable[tuple[int, str | None]] = (), *, elevated: bool = False,
    incomplete_index: bool = False,
) -> bool:
    """Record one launch's members before anything is signalled.

    ``processes`` pairs each pid with its creation-pinned start token
    (``None`` when unavailable: held until the pid itself is gone);
    ``groups`` pairs a process group with its leader's token. Raises
    ``OSError`` -- :class:`HostedLedgerBusyError` included -- when the hold
    cannot be written, or when an existing entry for the launch is
    unreadable; the caller must then retire nothing it cannot confirm gone.
    For incomplete index evidence, observe (do not stop) the recorded
    members first. Return false only if all already have positive exit proof.
    """
    path = _path(session_id, nonce)
    with _exclusive():
        try:
            entry = _read(path)
        except ValueError as exc:
            raise OSError("unreadable hosted cleanup ledger entry") from exc
        entry = entry or {
            "session_id": session_id, "nonce": nonce, "elevated": False,
            "processes": [], "groups": [],
        }
        for pid, start in processes:
            if pid and {"pid": pid, "start": start} not in entry["processes"]:
                entry["processes"].append({"pid": pid, "start": start})
        entry.setdefault("groups", [])
        for pgid, leader_start in groups:
            if pgid and {"pgid": pgid, "leader_start": leader_start} not in entry["groups"]:
                entry["groups"].append({"pgid": pgid, "leader_start": leader_start})
        entry["elevated"] = bool(entry.get("elevated")) or elevated
        if incomplete_index:
            if members_gone(entry):
                return False
            entry["evidence"] = "incomplete-index"
        _write(path, entry)
        return True


def record_incomplete_index(
    session_id: str, nonce: str, host: tuple[int, str | None], child: tuple[int, str | None],
    group: tuple[int, str | None] | None,
) -> bool:
    """Record only the original retained launch; never obtain authority to stop it."""
    return hold(session_id, nonce, (host, child), (group,) if group else (), incomplete_index=True)


def release(session_id: str, nonce: str) -> bool:
    """Remove one launch's entry once every member is confirmed gone.

    Returns whether nothing is held for the launch. The read, the decision and
    the removal share one hold of the inter-process lock; an unreadable entry
    or a busy lock is pending.
    """
    path = _path(session_id, nonce)
    try:
        with _exclusive():
            entry = _read(path)
            if entry is None:
                return True
            if not members_gone(entry):
                return False
            path.unlink(missing_ok=True)
            return True
    except (OSError, ValueError):
        return False


def _entries() -> list[Path]:
    """Every ledger entry path; an unlistable directory raises.

    ``Path.glob`` swallows listing errors, which would read an unreadable
    ledger as empty and release a survivor's hold.
    """
    directory = _directory()
    with os.scandir(directory) as listing:
        names = sorted(entry.name for entry in listing if entry.name.endswith(".json"))
    return [directory / name for name in names]


def _settle_once(
    session_id: str, *, others: bool = False, incomplete_only: bool = False,
) -> tuple[bool, bool]:
    """Remove each settled entry of ``session_id`` (or, with ``others``, of
    every other session); return ``(all settled, any elevated)``.

    The listing, every read, decision and removal share one hold of the
    inter-process lock, so no other generation can write an entry between
    them; a busy lock raises :class:`HostedLedgerBusyError`.
    """
    own = f"{_digest(session_id, 32)}."
    settled_all, elevated = True, False
    with _exclusive():
        for path in _entries():
            if path.name.startswith(own) is others:
                continue
            try:
                entry = _read(path)
            except (OSError, ValueError):
                if not others:
                    raise
                continue
            if entry is None:
                continue
            if incomplete_only and entry.get("evidence") != "incomplete-index":
                continue
            if members_gone(entry):
                path.unlink(missing_ok=True)
                continue
            settled_all = False
            elevated = elevated or bool(entry.get("elevated"))
    return settled_all, elevated


def settled(session_id: str, grace: float | None = None) -> bool:
    """Whether every launch held for the session has exited, waiting ``grace`` s.

    Defaults to the elevated grace when an entry holds another user's
    processes. Settled entries are removed; an unreadable one never settles,
    nor does the session while another bridge process keeps the lock busy.
    """
    from .hosted_transport_launch import _REAP_GRACE_S, ELEVATED_EXIT_GRACE_S

    deadline: float | None = None
    while True:
        try:
            done, elevated = _settle_once(session_id)
        except (OSError, ValueError):
            return False
        if done:
            return True
        if deadline is None:
            wait = grace if grace is not None else (
                ELEVATED_EXIT_GRACE_S if elevated else _REAP_GRACE_S
            )
            deadline = time.monotonic() + wait
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_S)


def _sweep(session_id: str) -> None:
    """Remove other sessions' entries whose members have all exited."""
    with contextlib.suppress(OSError):
        _settle_once(session_id, others=True)


def require_settled(session_id: str) -> None:
    """Refuse a launch while a previous one's processes may still be running.

    Blocking (bounded by the exit grace); an async caller uses
    :func:`require_settled_async`.
    """
    _sweep(session_id)
    if not settled(session_id):
        raise HostedCleanupPendingError()


def settle_step(session_id: str) -> tuple[bool, bool]:
    """One settle pass of the session's entries, for the index writer."""
    return _settle_once(session_id)


def incomplete_index_settled(session_id: str) -> bool:
    """Check only the fail-closed admission receipts, without a project sweep."""
    settled_all, _ = _settle_once(session_id, incomplete_only=True)
    return settled_all


def sweep_step(session_id: str) -> None:
    """One sweep of every other session's settled entries, for the index writer."""
    _sweep(session_id)


async def require_settled_async(session_id: str) -> None:
    """:func:`require_settled` with each ledger step on the index writer.

    The same sweep, grace and polling; only the waits between steps are
    the event loop's, so neither the loop nor the writer is held for the
    grace.
    """
    from .hosted_transport_launch import _REAP_GRACE_S, ELEVATED_EXIT_GRACE_S

    what = f"Hosted cleanup ledger for {session_id}"
    await run_index_job(LedgerJob("sweep", session_id), what)
    deadline: float | None = None
    while True:
        try:
            done, elevated = await run_index_job(LedgerJob("settle", session_id), what)
        except (OSError, ValueError):
            raise HostedCleanupPendingError() from None
        if done:
            return
        if deadline is None:
            grace = ELEVATED_EXIT_GRACE_S if elevated else _REAP_GRACE_S
            deadline = time.monotonic() + grace
        if time.monotonic() >= deadline:
            raise HostedCleanupPendingError()
        await asyncio.sleep(_POLL_S)
