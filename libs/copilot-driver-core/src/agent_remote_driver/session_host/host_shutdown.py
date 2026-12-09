"""The v2 Session Host's shutdown routine and descendant drain (design 7.1).

The v2 launch child marks itself a child subreaper before the Host spawns
copilot, so every orphaned descendant, including one that called ``setsid``,
is re-parented to the Host. Shutdown then lists the Host's direct children,
SIGKILLs and reaps them by PID, and reports how many remain at the deadline.

Listing, killing and reaping only happen when this process really is a child
subreaper. Anywhere else (an in-process test Host, a v1 launch, a non-Linux
far side) the drain cannot verify the descendants are gone and reports one
remaining process for that, which keeps the outcome ``incomplete``.

The Host never calls ``waitpid(-1)`` and never ``waitpid`` on the copilot PID
that asyncio owns: those would steal exit statuses the event loop relies on.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import logging
import os
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Iterator
from typing import Any, Protocol

from . import host_auth
from . import protocol as proto

log = logging.getLogger("agent-bridge.session-host")

# One deadline covers terminating copilot, waiting for it and the drain.
SHUTDOWN_DEADLINE_S = 20.0
# The terminal ack's own write bound, after the shutdown deadline.
X_WRITE_BOUND_S = 2.0
DRAIN_POLL_S = 0.05
# How often a subreaper Host reaps orphans that exited during its lifetime.
ORPHAN_REAP_INTERVAL_S = 5.0

_PR_SET_CHILD_SUBREAPER = 36
_PR_GET_CHILD_SUBREAPER = 37


def _prctl() -> Callable[..., int] | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        return ctypes.CDLL(None, use_errno=True).prctl
    except (OSError, AttributeError):
        return None


def set_child_subreaper() -> bool:
    """Make this process a child subreaper; False where that is unavailable."""
    prctl = _prctl()
    if prctl is None:
        return False
    try:
        return prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0 and is_child_subreaper()
    except (OSError, ctypes.ArgumentError):
        return False


def is_child_subreaper() -> bool:
    prctl = _prctl()
    if prctl is None:
        return False
    flag = ctypes.c_int(0)
    try:
        if prctl(_PR_GET_CHILD_SUBREAPER, ctypes.byref(flag), 0, 0, 0) != 0:
            return False
    except (OSError, ctypes.ArgumentError):
        return False
    return flag.value != 0


def _parent_pid(stat: bytes) -> int:
    # The command name is parenthesised and may contain spaces and ')'.
    return int(stat[stat.rindex(b")") + 2:].split()[1])


def list_children() -> set[int] | None:
    """The Host's direct children, or None when they cannot be listed."""
    try:
        tasks = os.listdir("/proc/self/task")
    except OSError:
        return None
    found: set[int] = set()
    readable = True
    for tid in tasks:
        try:
            with open(f"/proc/self/task/{tid}/children", "rb") as handle:
                found.update(int(pid) for pid in handle.read().split())
        except FileNotFoundError:
            # The thread ended, or the kernel lacks the children file.
            if os.path.isdir(f"/proc/self/task/{tid}"):
                readable = False
        except (OSError, ValueError):
            readable = False
    return found if readable else _scan_children()


def _scan_children() -> set[int] | None:
    me = os.getpid()
    try:
        entries = [entry for entry in os.listdir("/proc") if entry.isdigit()]
    except OSError:
        return None
    found: set[int] = set()
    for entry in entries:
        try:
            with open(f"/proc/{entry}/stat", "rb") as handle:
                if _parent_pid(handle.read()) == me:
                    found.add(int(entry))
        except (OSError, ValueError, IndexError):
            # Gone between the listing and the read.
            continue
    return found


def kill_child(pid: int) -> None:
    if sys.platform == "win32":
        return
    # Safe from PID reuse: an unreaped child's PID cannot be reassigned.
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)


def reap_child(pid: int) -> None:
    if sys.platform == "win32":
        return
    with contextlib.suppress(OSError):
        os.waitpid(pid, os.WNOHANG)


def reap_orphans(exclude: int | None) -> None:
    """Reap exited orphans by PID, leaving the asyncio-owned child alone."""
    if not is_child_subreaper():
        return
    for pid in list_children() or ():
        if pid != exclude:
            reap_child(pid)


async def drain(
    child_wait: asyncio.Future[object], child_pid: int | None, deadline: float, *,
    clock: Callable[[], float] = time.monotonic,
    lister: Callable[[], set[int] | None] | None = None,
    killer: Callable[[int], None] | None = None,
    reaper: Callable[[int], None] | None = None,
) -> int:
    """Kill and reap the Host's children until none remain or ``deadline``.

    ``child_wait`` completes when copilot's asyncio ``wait()`` does; until
    then copilot's PID is excluded and copilot counts as one remaining
    process. Returns the number of processes still outstanding: 0 only when
    copilot's wait completed and a listing after the last reap was empty.
    """
    if not is_child_subreaper():
        # Unverifiable: let copilot finish exiting, but never report complete.
        budget = max(0.0, deadline - clock())
        await asyncio.wait((child_wait,), timeout=budget)
        return (0 if child_wait.done() else 1) + 1
    lister, killer, reaper = (
        lister or list_children, killer or kill_child, reaper or reap_child,
    )
    while True:
        child_done = child_wait.done()
        exclude = None if child_done else child_pid
        left = _without(lister(), exclude)
        if left is not None:
            for pid in left:
                killer(pid)
                reaper(pid)
            left = _without(lister(), exclude)
        remaining = (0 if child_done else 1) + (1 if left is None else len(left))
        if remaining == 0 or clock() >= deadline:
            return remaining
        budget = max(0.0, min(DRAIN_POLL_S, deadline - clock()))
        if child_done:
            await asyncio.sleep(budget)
        else:
            await asyncio.wait((child_wait,), timeout=budget)


def _without(pids: set[int] | None, exclude: int | None) -> set[int] | None:
    if pids is None or exclude is None:
        return pids
    return pids - {exclude}


class _Child(Protocol):
    @property
    def pid(self) -> int | None: ...

    @property
    def returncode(self) -> int | None: ...

    async def wait(self) -> int: ...


class Shutdown:
    """A v2 Host's single shutdown routine, run at most once.

    It runs on an authenticated ``terminate``, on owner stop and when copilot
    exits on its own. ``finished`` is set once the routine has ended and every
    ``terminate`` connection waiting on it has written ``X`` or given up, so
    nothing that waits on it can close the Host under an unsent ``X``.
    """

    def __init__(
        self, child: _Child, *, stop_accepting: Callable[[], None],
        terminate: Callable[[], Awaitable[None]],
        drain_complete: Callable[[], None] | None,
    ) -> None:
        self._child = child
        self._stop_accepting = stop_accepting
        self._terminate = terminate
        self._drain_complete = drain_complete
        self._task: asyncio.Task[tuple[str, int]] | None = None
        self._side: set[asyncio.Future[Any]] = set()
        self._owners = 0
        self.finished = asyncio.Event()

    def start(self) -> asyncio.Task[tuple[str, int]]:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())
            self._task.add_done_callback(lambda _task: self._settle())
        return self._task

    async def run(self) -> tuple[str, int]:
        """Start the routine if needed and return ``(status, remaining)``."""
        return await asyncio.shield(self.start())

    def cancel(self) -> list[asyncio.Future[Any]]:
        """Abandon the routine (Host teardown); a cancelled run reports nothing."""
        pending = [*self._side, *((self._task,) if self._task is not None else ())]
        for future in pending:
            future.cancel()
        self.finished.set()
        return pending

    @contextlib.contextmanager
    def hold(self) -> Iterator[None]:
        """Keep ``finished`` unset while a connection may still owe an ``X``.

        A connection holds from before its handshake, which its own
        pre-authentication deadline bounds, until its ``X`` is written or
        abandoned at the write bound.
        """
        self._owners += 1
        try:
            yield
        finally:
            self._owners -= 1
            self._settle()

    async def acknowledge(
        self, writer: asyncio.StreamWriter, session: host_auth.HandshakeSession,
        auth: host_auth.HostAuth,
    ) -> None:
        """Run shutdown for a ``terminate`` connection, then send it ``X``."""
        with self.hold():
            status, remaining = await self.run()
            payload = session.terminated(auth, status, remaining)
            with contextlib.suppress(asyncio.TimeoutError, OSError, ConnectionError):
                await asyncio.wait_for(
                    proto.write_message(writer, proto.MsgType.TERMINATED, payload),
                    X_WRITE_BOUND_S,
                )

    async def follow_exit(self, relay: Callable[[int], Awaitable[None]]) -> None:
        """Start shutdown at copilot's stdout EOF; relay its exit if seen.

        Never waits for copilot past the shutdown, and holds ``finished``
        only for the bounded ``relay``, alongside any terminal ack.
        """
        task = self.start()
        with self.hold():
            waiting = asyncio.ensure_future(self._child.wait())
            try:
                await asyncio.wait((waiting, task), return_when=asyncio.FIRST_COMPLETED)
                complete = (task.done() and not task.cancelled() and task.exception() is None
                            and task.result()[0] == "complete")
                if complete and not waiting.done():
                    # A complete drain saw this same wait finish.
                    await waiting
                if not waiting.done():
                    return
                try:
                    code = waiting.result()
                except ProcessLookupError:
                    code = -1
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(relay(code), X_WRITE_BOUND_S)
            finally:
                if not waiting.done():
                    waiting.cancel()

    async def watch(self) -> None:
        """Reap exited orphans, and notice a copilot exit its stdout hid."""
        while self._task is None:
            await asyncio.sleep(ORPHAN_REAP_INTERVAL_S)
            reap_orphans(self._child.pid)
            if self._child.returncode is not None:
                self.start()

    def _settle(self) -> None:
        if self._owners == 0 and self._task is not None and self._task.done():
            self.finished.set()

    def _observe(self, awaitable: Awaitable[Any]) -> asyncio.Future[Any]:
        future = asyncio.ensure_future(awaitable)
        self._side.add(future)
        future.add_done_callback(_retire(self._side))
        return future

    async def _run(self) -> tuple[str, int]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SHUTDOWN_DEADLINE_S
        self._stop_accepting()
        # Shielded observers: a timeout abandons them without disturbing the
        # process object's own bookkeeping.
        child_wait = self._observe(self._child.wait())
        stopping = self._observe(self._terminate())
        await asyncio.wait((stopping,), timeout=max(0.0, deadline - loop.time()))
        remaining = await drain(child_wait, self._child.pid, deadline, clock=loop.time)
        if remaining == 0 and self._drain_complete is not None:
            try:
                self._drain_complete()
            except Exception:
                # Files left behind keep the launch pending; say so.
                log.warning("Session Host drain-complete step failed", exc_info=True)
                remaining = 1
        return ("complete" if remaining == 0 else "incomplete"), remaining


def _retire(pending: set[asyncio.Future[Any]]) -> Callable[[asyncio.Future[Any]], None]:
    def done(future: asyncio.Future[Any]) -> None:
        pending.discard(future)
        if not future.cancelled():
            future.exception()

    return done
