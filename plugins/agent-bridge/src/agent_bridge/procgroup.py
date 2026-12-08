"""Process-group teardown helper shared by the transport and ACP client.

Tearing down a spawned agent signals the *child's* process group so the whole
tree dies (``ssh -> remote shell``, ``cmd -> pwsh -> copilot``, ...). That is
only safe when the child leads its **own** process group, which every agent
spawn arranges with ``start_new_session=True``. If a spawn path ever omits it,
the child inherits the bridge's process group and a naive
``os.killpg(os.getpgid(pid), ...)`` resolves to the **bridge's own** group --
SIGTERM-ing the daemon itself (uvicorn logs "Shutting down" and the HTTP server
stops serving). That is exactly how stopping a remote/SSH session took the whole
bridge down -- see agent-bridge #1001.

``safe_killpg`` makes that failure mode impossible: it refuses to signal our own
process group, so the worst a bad spawn path can do is fail to reap a child
(handled by the caller's direct-child fallback) -- never take the bridge down.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
from typing import Any


def safe_killpg(pid: int, sig: int) -> bool:
    """Signal the process group led by ``pid`` -- but never our own group.

    Returns ``True`` if the group signal was delivered. Returns ``False`` when
    it was unsafe or impossible (no such pid, or the child shares this
    process' group), so the caller can fall back to signaling only the direct
    child (``proc.terminate()`` / ``proc.kill()``).
    """
    if sys.platform == "win32":
        return False
    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, OSError):
        return False
    # Never signal our own process group: that would take the bridge down.
    if pgid == os.getpgid(0):
        return False
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True


# A tree is frozen and rescanned until a scan finds nothing new, at most this often.
_FREEZE_ROUNDS = 8
_SETTLE_S = 0.25
_ESCAPEE_EXIT_S = 0.5
_POLL_S = 0.02
_STOPPED = frozenset("TtZX")

# pid -> (ppid, pgid, state letter), for every visible process.
_Table = dict[int, tuple[int, int, str]]


def _process_table() -> _Table | None:
    """Every visible process; ``None`` when the table cannot be read whole."""
    if sys.platform == "linux":
        return _procfs_table()
    import subprocess

    try:
        out = subprocess.run(
            ["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "pgid=", "-o", "stat="],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    table: _Table = {}
    for line in out.splitlines():
        fields = line.split()
        if not fields:
            continue
        try:
            table[int(fields[0])] = (int(fields[1]), int(fields[2]), fields[3][0])
        except (IndexError, ValueError):
            return None
    return table


def _procfs_table() -> _Table | None:
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    table: _Table = {}
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as fh:
                raw = fh.read().decode(errors="replace")
        except OSError:
            continue  # exited since the listing
        fields = raw[raw.rfind(")") + 2:].split()
        try:
            table[int(name)] = (int(fields[1]), int(fields[2]), fields[0])
        except (IndexError, ValueError):
            return None
    return table


def _tree(table: _Table, pgid: int) -> set[int]:
    """The group's members and every descendant of them or of its leader, by parentage."""
    found = {pid for pid, (_ppid, group, _state) in table.items() if group == pgid}
    found.add(pgid)
    children: dict[int, list[int]] = {}
    for pid, (ppid, _group, _state) in table.items():
        children.setdefault(ppid, []).append(pid)
    stack = list(found)
    while stack:
        for kid in children.get(stack.pop(), ()):
            if kid not in found:
                found.add(kid)
                stack.append(kid)
    return {pid for pid in found if pid > 1 and pid not in (pgid, os.getpid())}


def _signal_group(pgid: int, leader_start: str, sig: int) -> bool:
    from zdd.diagnostics import process_start_time

    if sys.platform == "win32" or process_start_time(pgid) != leader_start:
        return False
    with contextlib.suppress(OSError):
        os.killpg(pgid, sig)
    return True


def _signal_pinned(pins: dict[int, str | None], sig: int) -> None:
    """Signal each pin still carrying its token; an unidentified one never."""
    from zdd.diagnostics import process_start_time

    for pid, token in pins.items():
        if token is not None and process_start_time(pid) == token:
            with contextlib.suppress(OSError):
                os.kill(pid, sig)


def _live(table: _Table, pid: int, token: str | None) -> bool:
    """Whether ``pid`` still runs as the pinned process; unidentifiable counts as live."""
    from zdd.diagnostics import process_start_time

    entry = table.get(pid)
    if entry is None or entry[2] in ("Z", "X"):
        return False
    return token is None or process_start_time(pid) in (token, None)


def _settle(pgid: int, pins: dict[int, str | None]) -> None:
    """Wait, briefly, until the group and every live pin show stopped."""
    deadline = time.monotonic() + _SETTLE_S
    while True:
        table = _process_table()
        if table is None or all(
            state in _STOPPED for pid, (_ppid, group, state) in table.items()
            if group == pgid or (pid in pins and _live(table, pid, pins[pid]))
        ) or time.monotonic() >= deadline:
            return
        time.sleep(_POLL_S)


def _freeze(
    pgid: int, leader_start: str, pins: dict[int, str | None], stop: int,
) -> tuple[_Table | None, bool]:
    """Stop the tree and pin into ``pins`` until a later scan finds nothing new.

    Returns that last scan -- ``None`` when the tree could not be read, its
    leader no longer proves the group, or it kept growing -- and whether any
    stop was sent.
    """
    from zdd.diagnostics import process_start_time

    stopped = False
    for _ in range(_FREEZE_ROUNDS):
        table = _process_table()
        if table is None:
            return None, stopped
        new = _tree(table, pgid) - pins.keys()
        if stopped and not new:
            return table, stopped
        for pid in new:
            pins[pid] = process_start_time(pid)
        if not _signal_group(pgid, leader_start, stop):
            return None, stopped
        stopped = True
        _signal_pinned(pins, stop)
        _settle(pgid, pins)
    return None, stopped


def kill_pinned_group(pgid: int, leader_start: str) -> bool:
    """SIGKILL the tree a pinned Session Host leads, only while it is that Host.

    The group is signalled only while ``pgid`` still names the process whose
    start-time token is ``leader_start``; a pid that is gone, names another
    process or cannot be identified is left alone, as is this process' own
    group. Before any kill the tree is stopped and enumerated -- the group's
    members and, by parentage, every descendant of them or of the leader,
    including one that left the group for its own session (a tool or MCP
    server) -- each pinned by its start-time token, and rescanned until
    nothing new appears. Such escaped descendants are killed and seen gone
    first: killing the group first would orphan them out of reach.

    Returns ``False`` when the tree could not be enumerated whole, or an
    escaped descendant is not seen gone (a refused kill, or one whose identity
    cannot be read). The group is then not killed but resumed, so its
    parentage still leads a retry to the survivor. ``True`` otherwise,
    including when there is no group of the Host's to signal; the caller
    still confirms the group empty
    (:func:`agent_bridge.hosted_cleanup_pending.group_gone`). A descendant
    that daemonized away before the first scan cannot be found by parentage.
    """
    if sys.platform == "win32" or pgid <= 1 or pgid == os.getpgrp():
        return True
    import signal

    from zdd.diagnostics import process_start_time

    if process_start_time(pgid) != leader_start:
        return True
    pins: dict[int, str | None] = {}
    table, stopped = _freeze(pgid, leader_start, pins, signal.SIGSTOP)
    escaped = {
        pid: token for pid, token in pins.items()
        if table is not None and table.get(pid, (0, pgid, ""))[1] != pgid
    }
    _signal_pinned(escaped, signal.SIGKILL)
    deadline = time.monotonic() + _ESCAPEE_EXIT_S
    while table is not None and escaped:
        table = _process_table()
        if table is None or not any(_live(table, p, t) for p, t in escaped.items()):
            break
        if time.monotonic() >= deadline:
            table = None
            break
        time.sleep(_POLL_S)
    if table is None:
        if stopped:
            _signal_group(pgid, leader_start, signal.SIGCONT)
            _signal_pinned(pins, signal.SIGCONT)
        return False
    _signal_group(pgid, leader_start, signal.SIGKILL)
    _signal_pinned(pins, signal.SIGKILL)
    return True


async def terminate_windows_tree(
    proc: Any, *, grace: float = 3.0, kill_timeout: float = 5.0,
) -> None:
    """Windows tree-kill, graceful stdin-close first (shared, see #4031).

    A forceful ``taskkill /T /F`` alone vanishes the local process instantly,
    but gives a child like ``ssh.exe`` no chance to tear its own remote
    session down -- the remote end then notices only via its own keepalive
    timeout (tens of seconds). Closing stdin first lets a well-behaved child
    exit on its own within ``grace`` seconds; only then do we escalate to the
    forceful whole-tree kill, unchanged.
    """
    pid = proc.pid
    with contextlib.suppress(Exception):
        if proc.stdin and not proc.stdin.is_closing():
            proc.stdin.close()
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace)
        return
    except (TimeoutError, asyncio.TimeoutError):
        pass
    try:
        killer = await asyncio.create_subprocess_exec(
            "taskkill", "/PID", str(pid), "/T", "/F",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(killer.wait(), timeout=kill_timeout)
    except (TimeoutError, asyncio.TimeoutError, OSError, ProcessLookupError):
        pass
