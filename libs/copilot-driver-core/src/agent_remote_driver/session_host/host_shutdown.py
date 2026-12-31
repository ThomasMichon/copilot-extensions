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
Every process the launch spawns is held by its asyncio process object until
that object's ``wait()`` settles, and the drain leaves each held PID alone
until then, because an asyncio child watcher may reap it at any moment.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import functools
import logging
import os
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from typing import Any, Protocol

from agent_procutil._linux_pidfd import open_pidfd, send_pidfd_signal

from . import host_auth
from . import protocol as proto

log = logging.getLogger("agent-bridge.session-host")

# One deadline covers terminating copilot, waiting for it and the drain.
SHUTDOWN_DEADLINE_S = 20.0
# The terminal ack's own write bound, after the shutdown deadline.
X_WRITE_BOUND_S = 2.0
DRAIN_POLL_S = 0.05
# How often a subreaper Host checks for exited orphans via waitid(WNOWAIT).
# Keep well below native_capture.sh's 5s process-group settlement deadline:
# an unreaped zombie keeps ``kill -0 -- -$pgid`` succeeding until reaped.
ORPHAN_REAP_INTERVAL_S = 0.2
# Fallback /proc scan cadence when waitid(WNOWAIT) is unavailable or errors.
# Rate-limited relative to ORPHAN_REAP_INTERVAL_S while staying well inside
# native_capture.sh's worst-case 4s integer-second settlement window + two 20ms
# empty-group checks even when an orphan exits immediately after a scan.
ORPHAN_REAP_FALLBACK_INTERVAL_S = 2.0

_PR_SET_CHILD_SUBREAPER = 36
_PR_GET_CHILD_SUBREAPER = 37
_PROC_MOUNTINFO = "/proc/self/mountinfo"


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


def pinned_child_drain_available() -> bool:
    """Probe the private startup Host's drain without delivering a signal."""
    pid = os.getpid()
    if list_children() is None or _stat_parent(pid) is None:
        return False
    try:
        descriptor = open_pidfd(pid)
        try:
            send_pidfd_signal(descriptor, 0)
        finally:
            os.close(descriptor)
    except (OSError, RuntimeError):
        return False
    return True


def _parent_pid(stat: bytes) -> int:
    # The command name is parenthesised and may contain spaces and ')'.
    return int(stat[stat.rindex(b")") + 2:].split()[1])


def list_children() -> set[int] | None:
    """The Host's direct children, or None when they cannot be listed.

    Reads every thread's ``children`` file. Any doubt (an unreadable or
    missing file, or a thread set that changed while it was read, since an
    ending thread's children move to a thread already read) falls back to
    the full ``/proc`` scan rather than trusting a partial listing.
    """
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
        except (OSError, ValueError):
            # The thread ended, the kernel lacks the file, or it is unreadable.
            readable = False
    try:
        readable = readable and set(os.listdir("/proc/self/task")) == set(tasks)
    except OSError:
        readable = False
    return found if readable else _scan_children()


def _proc_shows_every_pid() -> bool:
    """Whether ``/proc`` is a procfs mount that hides no other user's PIDs.

    From ``hidepid=2`` on, other users' ``/proc/<pid>`` entries are absent, so
    a scan could miss a re-parented setuid descendant. Any ``hidepid`` other
    than 0/off on a ``/proc`` mount, or a mount table that cannot be read or
    parsed, is False.
    """
    try:
        with open(_PROC_MOUNTINFO, "rb") as handle:
            lines = handle.read().decode("utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    mounts: list[tuple[str, list[str]]] = []
    for line in lines:
        head, separator, tail = line.partition(" - ")
        fields, source = head.split(), tail.split()
        if not separator or len(fields) < 6 or len(source) < 3:
            return False
        if fields[4] == "/proc":
            mounts.append((source[0], fields[5].split(",") + source[2].split(",")))
    if not mounts or mounts[-1][0] != "proc":
        return False
    return all(
        option.partition("=")[2] in ("0", "off")
        for _type, options in mounts for option in options
        if option.partition("=")[0] == "hidepid"
    )


def _scan_children() -> set[int] | None:
    """Children by ``/proc/<pid>/stat`` parent; None unless every entry was read."""
    if not _proc_shows_every_pid():
        return None
    me = os.getpid()
    try:
        entries = [entry for entry in os.listdir("/proc") if entry.isdigit()]
    except OSError:
        return None
    found: set[int] = set()
    for entry in entries:
        try:
            with open(f"/proc/{entry}/stat", "rb") as handle:
                stat = handle.read()
        except (FileNotFoundError, ProcessLookupError):
            continue  # gone between the listing and the read
        except OSError:
            return None
        try:
            parent = _parent_pid(stat)
        except (ValueError, IndexError):
            return None
        if parent == me:
            found.add(int(entry))
    return found


def kill_child(pid: int, *, require_pin: bool = False) -> None:
    """SIGKILL the Host's child ``pid``, pinned to the process that was listed.

    The signal goes through a pidfd opened on ``pid``, and only when
    ``/proc/<pid>/stat`` then shows this process as the parent. A PID that
    was reaped and reused after the listing therefore never receives it: a
    pidfd opened on the reused PID fails the parent check, and a pidfd
    opened on the listed process cannot reach a later one.

    A listed child that no asyncio watcher owns stays unreaped until the
    drain reaps it, so its PID cannot be reused and a bare ``kill`` is safe
    where pidfds are unavailable. ``require_pin`` is for a listing that may
    include a watcher-owned child: it refuses that fallback, and refuses
    when the parent cannot be read, leaving the child counted as remaining.
    """
    if sys.platform == "win32":
        return
    try:
        descriptor = open_pidfd(pid)
    except ProcessLookupError:
        return
    except (OSError, RuntimeError):
        _bare_kill(pid, require_pin)
        return
    try:
        parent = _stat_parent(pid)
        if parent != os.getpid() and (parent is not None or require_pin):
            return
        try:
            send_pidfd_signal(descriptor, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except RuntimeError:
            _bare_kill(pid, require_pin)
        except OSError:
            pass
    finally:
        os.close(descriptor)


def _bare_kill(pid: int, require_pin: bool) -> None:
    if sys.platform == "win32":
        return
    if require_pin:
        log.warning("Session Host drain left child %d: it cannot be pinned", pid)
        return
    # Safe from PID reuse: an unreaped child no watcher owns keeps its PID.
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)


def _stat_parent(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            return _parent_pid(handle.read())
    except (OSError, ValueError, IndexError):
        return None


def reap_child(pid: int) -> None:
    if sys.platform == "win32":
        return
    with contextlib.suppress(OSError):
        os.waitpid(pid, os.WNOHANG)


def has_exited_child() -> bool | None:
    """Probe whether any direct child has exited without consuming its status.

    Uses ``waitid(P_ALL, 0, WEXITED | WNOHANG | WNOWAIT)`` so an idle
    subreaper Host skips ``/proc`` scans while leaving every child's exit
    status intact for asyncio's watcher or PID-specific reaping. Returns
    ``True`` if an exited child is present, ``False`` if none is exited, or
    ``None`` when ``waitid`` / ``WNOWAIT`` is unavailable or errors (so the
    caller can rate-limit fallback scans).
    """
    if sys.platform == "win32":
        return False
    waitid: Callable[[int, int, int], Any] | None = getattr(os, "waitid", None)
    p_all: int | None = getattr(os, "P_ALL", None)
    wexited: int | None = getattr(os, "WEXITED", None)
    wnohang: int | None = getattr(os, "WNOHANG", None)
    wnowait: int | None = getattr(os, "WNOWAIT", None)
    if (
        waitid is None
        or p_all is None
        or wexited is None
        or wnohang is None
        or wnowait is None
    ):
        return None
    try:
        info = waitid(p_all, 0, wexited | wnohang | wnowait)
    except ChildProcessError:
        return False
    except OSError:
        return None
    return info is not None and bool(getattr(info, "si_pid", 0))


def reap_orphans(
    exclude: int | None, *, held: frozenset[int] = frozenset(), _probed: bool = False,
) -> bool:
    """Reap exited orphans by PID, leaving asyncio-owned children alone.

    Returns ``False`` when child enumeration failed (``list_children() is None``)
    so callers can apply fallback rate-limiting before retrying.
    """
    if not is_child_subreaper():
        return True
    if not _probed and has_exited_child() is False:
        return True
    children = list_children()
    if children is None:
        return False
    for pid in children:
        if pid != exclude and pid not in held:
            reap_child(pid)
    return True


async def drain(
    held: Sequence[tuple[asyncio.Future[object], int | None]], deadline: float, *,
    clock: Callable[[], float] = time.monotonic,
    lister: Callable[[], set[int] | None] | None = None,
    killer: Callable[[int], None] | None = None,
    reaper: Callable[[int], None] | None = None,
    require_pin: bool = False,
) -> int:
    """Kill and reap the Host's children until none remain or ``deadline``.

    ``held`` pairs each process the launch holds by its process object with
    that object's ``wait()``. Until a wait completes its PID is excluded,
    since an asyncio watcher may reap it at any moment, and the process
    counts as one remaining. Returns the number of processes still
    outstanding: 0 only when every held wait completed and a listing after
    the last reap was empty. ``require_pin`` is set when a spawned process
    may have lost its process object; see :func:`kill_child`.
    """
    def pending() -> list[asyncio.Future[object]]:
        return [wait for wait, _pid in held if not wait.done()]

    if not is_child_subreaper():
        # Unverifiable: let the held processes exit, but never report complete.
        undone = pending()
        if undone:
            await asyncio.wait(undone, timeout=max(0.0, deadline - clock()))
        return len(pending()) + 1
    lister = lister or list_children
    if killer is None:
        killer = functools.partial(kill_child, require_pin=True) if require_pin else kill_child
    reaper = reaper or reap_child
    while True:
        exclude = {pid for wait, pid in held if pid is not None and not wait.done()}
        unsettled = len(pending())
        left = _without(lister(), exclude)
        if left is not None:
            for pid in left:
                killer(pid)
                reaper(pid)
            left = _without(lister(), exclude)
        remaining = unsettled + (1 if left is None else len(left))
        if remaining == 0 or clock() >= deadline:
            return remaining
        budget = max(0.0, min(DRAIN_POLL_S, deadline - clock()))
        undone = pending()
        if undone:
            await asyncio.wait(undone, timeout=budget, return_when=asyncio.FIRST_COMPLETED)
        else:
            await asyncio.sleep(budget)


def _without(pids: set[int] | None, exclude: set[int]) -> set[int] | None:
    if pids is None:
        return pids
    return pids - exclude


class _Child(Protocol):
    @property
    def pid(self) -> int | None: ...

    @property
    def returncode(self) -> int | None: ...

    async def wait(self) -> int: ...


class Shutdown:
    """A v2 Host's single shutdown routine, run at most once.

    It runs on an authenticated ``terminate``, on owner stop, when copilot
    exits on its own and when one of the Host's own tasks fails (``fail``).
    ``finished`` is set once the routine has ended, every ``terminate``
    connection waiting on it has written ``X`` or given up, and the reader
    has relayed copilot's final output or the deadline has passed, so
    nothing that waits on it can close the Host under an unsent ``X`` or
    under frames an attached front is still being sent. A failed Host never
    reports ``complete`` and never runs ``drain_complete``: its claim stays.
    """

    def __init__(
        self, child: _Child, *, stop_accepting: Callable[[], None],
        terminate: Callable[[], Awaitable[None]],
        drain_complete: Callable[[], None] | None,
    ) -> None:
        self._child = child
        self._additional_children: tuple[asyncio.subprocess.Process, ...] = ()
        self._watching = False
        self._stop_accepting = stop_accepting
        self._terminate = terminate
        self._drain_complete = drain_complete
        self._task: asyncio.Task[tuple[str, int]] | None = None
        self._side: set[asyncio.Future[Any]] = set()
        self._owners = 0
        self._deadline = 0.0
        self._lapse: asyncio.TimerHandle | None = None
        self._forwarding = False
        self._lapsed = False
        self._failure: str | None = None
        self.finished = asyncio.Event()

    def own_additional_children(self, children: tuple[asyncio.subprocess.Process, ...]) -> None:
        """Bind the registrar's other process objects before starting shutdown or its watcher."""
        if self._watching or self._task is not None or self._additional_children:
            raise RuntimeError("The Session Host shutdown owner is already bound")
        self._additional_children = children

    @property
    def deadline(self) -> float | None:
        """The routine's loop-time deadline, once it has started."""
        return self._deadline if self._task is not None else None

    @property
    def failed(self) -> bool:
        """True when the Host failed, or the routine was abandoned or raised."""
        if self._failure is not None:
            return True
        task = self._task
        if task is None or not task.done():
            # ``finished`` without a finished routine means ``cancel()``.
            return self.finished.is_set()
        return task.cancelled() or task.exception() is not None

    def start(self) -> asyncio.Task[tuple[str, int]]:
        if self._task is None:
            loop = asyncio.get_running_loop()
            self._deadline = loop.time() + SHUTDOWN_DEADLINE_S
            self._lapse = loop.call_at(self._deadline, self._on_lapse)
            self._task = loop.create_task(self._run(self._deadline))
            self._task.add_done_callback(self._ended)
        return self._task

    def fail(self, reason: str) -> asyncio.Task[tuple[str, int]]:
        """Record a Host failure and start the routine (design 7.1).

        A failure after the routine has ended changes nothing: its outcome
        is already final.
        """
        if self._failure is None and (self._task is None or not self._task.done()):
            self._failure = reason
            log.warning("Session Host failed (%s); shutting down", reason)
        return self.start()

    def supervise(self, task: asyncio.Task[Any], name: str) -> None:
        """Fail the Host if ``task`` raises or ends before shutdown starts."""
        def done(task: asyncio.Task[Any]) -> None:
            if task.cancelled():
                return
            error = task.exception()
            if self.finished.is_set():
                return
            if error is not None:
                log.warning("Session Host %s task failed", name, exc_info=error)
                self.fail(name)
            elif self._task is None:
                self.fail(name)

        task.add_done_callback(done)

    async def run(self) -> tuple[str, int]:
        """Start the routine if needed and return ``(status, remaining)``."""
        return await asyncio.shield(self.start())

    def cancel(self) -> list[asyncio.Future[Any]]:
        """Abandon the routine (Host teardown); a cancelled run reports nothing."""
        if self._lapse is not None:
            self._lapse.cancel()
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

    @contextlib.contextmanager
    def forwarding(self) -> Iterator[None]:
        """Keep ``finished`` unset while copilot's output is still relayed.

        The Host's reader holds this for its whole life, so ``finished``
        waits for copilot's final frames to reach an attached front even
        when that front is slow to read. Unlike ``hold`` it lapses at the
        shutdown deadline: a front that stops reading cannot keep the Host.
        """
        self._forwarding = True
        try:
            yield
        finally:
            self._forwarding = False
            self._settle()

    async def acknowledge(
        self, writer: asyncio.StreamWriter, session: host_auth.HandshakeSession,
        auth: host_auth.HostAuth,
    ) -> None:
        """Run shutdown for a ``terminate`` connection, then send it ``X``."""
        with self.hold():
            try:
                status, remaining = await self.run()
            except Exception:
                # The routine itself failed: still a verified answer.
                status, remaining = "incomplete", 1
            payload = session.terminated(auth, status, remaining)
            with contextlib.suppress(asyncio.TimeoutError, OSError, ConnectionError):
                await asyncio.wait_for(
                    proto.write_message(writer, proto.MsgType.TERMINATED, payload),
                    X_WRITE_BOUND_S,
                )

    async def follow_exit(self, relay: Callable[[int], Awaitable[None]]) -> None:
        """Start shutdown at copilot's stdout EOF; relay its exit if seen.

        Never waits for copilot past the shutdown, and holds ``finished``
        only for the bounded ``relay``, which ends by the shutdown deadline
        plus the ``X`` write bound.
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
                # Like ``X``, the relay ends by the deadline plus its bound.
                left = self._deadline + X_WRITE_BOUND_S - asyncio.get_running_loop().time()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(relay(code), max(0.0, min(X_WRITE_BOUND_S, left)))
            finally:
                if not waiting.done():
                    waiting.cancel()

    async def reader_failed(
        self, stdout: asyncio.StreamReader | None, relay: Callable[[int], Awaitable[None]],
    ) -> None:
        """Shut down after the reader failed; keep copilot's stdout from blocking.

        Copilot's remaining output is discarded, not relayed, so copilot can
        still exit while it is terminated. The caller holds ``forwarding``,
        so a stdout that never reaches EOF holds ``finished`` only to the
        deadline.
        """
        self.fail("reader")
        if stdout is not None:
            with contextlib.suppress(Exception):
                while await stdout.read(1 << 16):
                    pass
        await self.follow_exit(relay)

    async def watch(self) -> None:
        """Reap exited orphans, and notice a copilot exit its stdout hid."""
        self._watching = True
        loop = asyncio.get_running_loop()
        next_fallback_scan = 0.0
        while self._task is None:
            await asyncio.sleep(ORPHAN_REAP_INTERVAL_S)
            exited = has_exited_child()
            now = loop.time()
            held = frozenset(child.pid for child in self._additional_children if child.returncode is None)
            if exited is True and now >= next_fallback_scan:
                if not reap_orphans(self._child.pid, held=held, _probed=True):
                    next_fallback_scan = now + ORPHAN_REAP_FALLBACK_INTERVAL_S
            elif exited is None and now >= next_fallback_scan:
                next_fallback_scan = now + ORPHAN_REAP_FALLBACK_INTERVAL_S
                reap_orphans(self._child.pid, held=held, _probed=True)
            if self._child.returncode is not None:
                self.start()

    def _ended(self, task: asyncio.Task[tuple[str, int]]) -> None:
        if not task.cancelled() and task.exception() is not None:
            log.warning("Session Host shutdown routine failed", exc_info=task.exception())
            self._failure = self._failure or "shutdown"
        self._settle()

    def _on_lapse(self) -> None:
        self._lapsed = True
        self._settle()

    def _settle(self) -> None:
        if (self._owners == 0 and self._task is not None and self._task.done()
                and (self._lapsed or not self._forwarding)):
            if self._lapse is not None:
                self._lapse.cancel()
            self.finished.set()

    def _observe(self, awaitable: Awaitable[Any]) -> asyncio.Future[Any]:
        future = asyncio.ensure_future(awaitable)
        self._side.add(future)
        future.add_done_callback(_retire(self._side))
        return future

    async def _run(self, deadline: float) -> tuple[str, int]:
        loop = asyncio.get_running_loop()
        self._stop_accepting()
        # Shielded observers: a timeout abandons them without disturbing the
        # process object's own bookkeeping.
        child_wait = self._observe(self._child.wait())
        additional_waits = [(self._observe(child.wait()), child) for child in self._additional_children]
        for _, child in additional_waits:
            if child.returncode is None:
                try:
                    child.kill()
                except ProcessLookupError:
                    pass
                except OSError:
                    self._failure = self._failure or "additional-child-stop"
        stopping = self._observe(self._terminate())
        await asyncio.wait((stopping,), timeout=max(0.0, deadline - loop.time()))
        remaining = await drain(
            [(child_wait, self._child.pid), *((wait, child.pid) for wait, child in additional_waits)],
            deadline, clock=loop.time,
        )
        if any(child.returncode is None or wait.cancelled() or (wait.done() and wait.exception() is not None)
               for wait, child in additional_waits):
            remaining = max(remaining, 1)
        if self._failure is not None:
            # A failed Host is never complete: its claim stays in place.
            remaining = max(remaining, 1)
        elif remaining == 0 and self._drain_complete is not None:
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
