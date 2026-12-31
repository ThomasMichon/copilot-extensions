"""Creation-pinned process identities and the Host's owner-driven stop.

A frontend may signal a Session Host only by an identity pinned when the
process was created, never one re-derived later from a pid that may have been
reused. :func:`created_start_token` captures that identity at the creation
boundary: the launcher records its Host's token as soon as it spawns it, and
the Host records its child's, each only while the process is provably still
the one just created (an unreaped POSIX child, or one whose Windows handle is
still held).

The Host owns its child tree. Dedicated Linux local legacy Hosts drain
their subreaper-owned children, using the retained direct child and pinned
adopted descendants. Other POSIX legacy Hosts retain the original
process-group and direct-child stop. On Windows the Host's kill-on-close job
ends the tree when the Host exits.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .osutil import process_start_time

log = logging.getLogger("agent-bridge.session-host")


def boot_id() -> str:
    if sys.platform == "win32":
        from .boot_identity import windows_boot_id

        return windows_boot_id()
    if sys.platform.startswith("linux"):
        try:
            return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except OSError:
            pass
    return ""


def process_start_ticks(pid: int) -> str:
    if sys.platform.startswith("linux") and pid > 1:
        try:
            return Path(f"/proc/{pid}/stat").read_text().split()[21]
        except (OSError, IndexError):
            pass
    return ""


def _creation_handle(process: Any) -> Any:
    """The still-open Windows handle ``process`` was created with, or ``None``.

    An ``asyncio`` process reaches it through its transport's ``Popen``,
    which the transport drops once closed; a closing transport counts as
    unavailable. ``subprocess.Popen`` and ``WindowsDaemonProcess`` hold it
    as ``_handle`` until closed.
    """
    transport = getattr(process, "_transport", None)
    if transport is not None:
        is_closing = getattr(transport, "is_closing", None)
        if not callable(is_closing) or is_closing():
            return None
        process = getattr(transport, "_proc", None)
    handle = getattr(process, "_handle", None)
    if not handle or getattr(handle, "closed", False):
        return None
    return handle


def _handle_birth(handle: Any) -> str:
    from agent_procutil._daemon_instance_identity import _windows_birth

    return _windows_birth(int(handle))


def _windows_created_token(process: Any) -> str | None:
    """The creation time read through ``process``'s own creation handle.

    The handle keeps the process object alive, so the token cannot name a
    later process that reused the pid -- unlike a fresh lookup by pid.
    """
    handle = _creation_handle(process)
    if handle is None:
        return None
    try:
        birth = _handle_birth(handle)
    except (OSError, ValueError, TypeError):
        return None
    platform, _, token = birth.partition(":")
    return token if platform == "windows" and token else None


def created_start_token(process: Any) -> str | None:
    """The start token of a process this one just created, or ``None``.

    On Windows the token is read through the creation handle the process
    object still holds, never by pid; without that handle there is no
    token. On POSIX the token is read first and then confirmed to belong to
    the created process: the pid must still be this process's unreaped child
    (so it cannot have been reused in between).
    """
    pid = getattr(process, "pid", None)
    if type(pid) is not int or pid <= 0:
        return None
    if sys.platform == "win32":
        return _windows_created_token(process)
    token = process_start_time(pid)
    if token is None or not _is_unreaped_child(pid):
        return None
    return token


class _Child:
    def __init__(self, pid: int) -> None:
        self.pid = pid


def _is_unreaped_child(pid: int) -> bool:
    """Whether ``pid`` is still this process's own child, running or a zombie.

    Either way its pid cannot have been reused. The kernel's ``waitid`` is
    asked without reaping; on macOS, whose Pythons before 3.13 lack
    ``os.waitid``, through the native call.
    """
    if sys.platform == "win32":
        return False
    if sys.platform == "darwin":
        from agent_procutil._darwin_caller_owned import observe_unreaped

        try:
            observe_unreaped(_Child(pid))
        except (RuntimeError, OSError):
            return False
        return True
    waitid = getattr(os, "waitid", None)
    if waitid is None:
        return False
    try:
        waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except (OSError, AttributeError):
        return False
    return True


def pinned_identity(data: dict[str, Any], pid: int, created: str | None) -> dict[str, Any]:
    """A ready Host's self-reported identities, held to its creation token.

    The Host reads its own and its child's tokens while both are its live
    processes. When the launcher created the Host itself, its creation token
    is authoritative: it stands in for a Host that reports none, and a Host
    token disagreeing with it is discarded rather than trusted.
    """
    reported = data.get("host_process_start_time")
    host_start = reported if isinstance(reported, str) else None
    if int(data["pid"]) == pid and created is not None:
        host_start = created if host_start in (None, created) else None
    child_start = data.get("child_process_start_time")
    return {
        "host_start": host_start,
        "child_start": child_start if isinstance(child_start, str) else None,
        "host_group_leader": data.get("process_group_leader") is True,
    }


def is_group_leader() -> bool:
    """Whether this process leads its own process group (POSIX only)."""
    if sys.platform == "win32":
        return False
    try:
        return os.getpgid(0) == os.getpid()
    except OSError:
        return False


# A stop that cannot finish ends the Host as an unhandled SIGTERM would have.
_OWNER_STOP_BOUND_S = 30.0
_SIGTERM_STATUS = 128 + signal.SIGTERM
# How long a killed child's pipes may outlive its exit before the Host closes
# its own ends of them.
_CHILD_PIPE_GRACE_S = 5.0


def _arm_exit_deadline(bound: float) -> threading.Timer:
    """End the Host with SIGTERM's status unless it exits within ``bound``.

    A daemon timer thread: it fires even while the loop is blocked, covers
    the Host's whole teardown (``run_host``'s finalizer included), and dies
    with the process when the Host exits first.
    """
    timer = threading.Timer(bound, os._exit, (_SIGTERM_STATUS,))
    timer.daemon = True
    timer.start()
    return timer


async def reap_child(
    child: Any, grace: float = _CHILD_PIPE_GRACE_S, *, terminate_grace: float = 0.0,
) -> None:
    """Kill ``child`` if it still runs, then wait for its exit, not its pipes.

    ``Process.wait()`` also waits for the child's pipes to close, which a
    surviving descendant that inherited its stdout can postpone indefinitely.
    After ``grace`` the Host closes its own ends of those pipes, which ends the
    wait once the child's exit is known. A child already reaped is left as is.
    With ``terminate_grace`` the child is first asked to exit with SIGTERM.
    One ``wait()`` serves every step, so the whole reap is bounded.
    """
    if child.returncode is not None:
        return
    waiter: asyncio.Future[Any] | None = None
    try:
        if terminate_grace > 0:
            with contextlib.suppress(ProcessLookupError):
                child.terminate()
            waiter = asyncio.ensure_future(child.wait())
            await asyncio.wait({waiter}, timeout=terminate_grace)
            if waiter.done():
                return
        with contextlib.suppress(ProcessLookupError):
            child.kill()
        if waiter is None:
            waiter = asyncio.ensure_future(child.wait())
        _done, pending = await asyncio.wait({waiter}, timeout=grace)
        if pending:
            _close_child_transport(child)
            await asyncio.wait({waiter}, timeout=grace)
    finally:
        if waiter is not None and not waiter.done():
            waiter.cancel()
        elif waiter is not None and not waiter.cancelled():
            waiter.exception()


def _kill_retained_child(child: Any) -> None:
    """Kill the Host's direct child through its retained process object.

    Its unreaped process object pins the pid (``Popen`` skips the signal once
    the child is reaped), unlike a numeric pid read now.
    """
    if child is None or getattr(child, "returncode", None) is not None:
        return
    kill = getattr(child, "kill", None)
    if callable(kill):
        with contextlib.suppress(ProcessLookupError, OSError):
            kill()


def _close_child_transport(child: Any) -> None:
    close = getattr(getattr(child, "_transport", None), "close", None)
    if callable(close):
        with contextlib.suppress(Exception):
            close()


async def _wait_local_child_exit(child: Any, deadline: float) -> object:
    waiter = asyncio.ensure_future(child.wait())
    try:
        grace = max(0.0, min(_CHILD_PIPE_GRACE_S, deadline - time.monotonic()))
        _, pending = await asyncio.wait({waiter}, timeout=grace)
        if pending:
            # wait() may be gated on a paused stdout transport even after
            # the retained process exits. Close our pipes, not its wait status.
            _close_child_transport(child)
        return int(await waiter)
    finally:
        if not waiter.done():
            waiter.cancel()


async def drain_local_child_tree(child: Any) -> None:
    """Stop the dedicated Linux Host's own children, including adopted orphans."""
    from .host_shutdown import SHUTDOWN_DEADLINE_S, drain

    deadline = time.monotonic() + SHUTDOWN_DEADLINE_S
    waiter = asyncio.create_task(_wait_local_child_exit(child, deadline))
    try:
        _kill_retained_child(child)
        remaining = await drain(
            [(waiter, child.pid)], deadline, require_pin=True,
        )
        if remaining:
            raise RuntimeError("Local Session Host descendant drain is incomplete")
        waiter.result()
    finally:
        if not waiter.done():
            waiter.cancel()


async def watch_local_orphans(child_pid: int) -> None:
    """Keep adopted exits reaped without taking the direct child's wait status."""
    from .host_shutdown import (
        ORPHAN_REAP_FALLBACK_INTERVAL_S, ORPHAN_REAP_INTERVAL_S, has_exited_child, reap_orphans,
    )

    loop = asyncio.get_running_loop()
    next_scan = 0.0
    while True:
        await asyncio.sleep(ORPHAN_REAP_INTERVAL_S)
        exited = has_exited_child()
        now = loop.time()
        if exited is not False and now >= next_scan:
            if not reap_orphans(child_pid, _probed=True) or exited is None:
                next_scan = now + ORPHAN_REAP_FALLBACK_INTERVAL_S


async def _owner_stop(host: Any, child: Any) -> None:
    # The bound runs until the Host exits, not only through close(): the
    # teardown after it waits on a child that its descendants may outlive.
    _arm_exit_deadline(_OWNER_STOP_BOUND_S)
    if getattr(host, "v2", False) is True:
        # The shutdown routine terminates the child and drains the tree
        # itself, and wait_child() lasts until every owed ``X`` is sent.
        # A routine that fails is left to the launch child's failure
        # teardown, which drains the tree; the bound above still ends it.
        try:
            await asyncio.shield(host.shutdown())
            await host.wait_child()
            await asyncio.shield(host.close())
        except Exception:
            log.warning("Session Host owner stop failed", exc_info=True)
        return
    if getattr(host, "local_child_drain", None) is not None:
        # The launcher awaits the same drain after close, including its result.
        await asyncio.shield(host.close())
        return
    # Never the Host's census-based child reap (its descendant walk signals
    # numeric pids that may have been reused): the group and the retained
    # child object are the whole tree this stop may reach.
    if sys.platform != "win32" and is_group_leader():
        # The whole tree the Host started, including descendants its child
        # orphaned; the Host's own handler ignores the copy it receives.
        with contextlib.suppress(OSError):
            os.killpg(0, signal.SIGTERM)
    _kill_retained_child(child)
    try:
        await asyncio.shield(host.close())
    except Exception:
        os._exit(_SIGTERM_STATUS)


def owner_stop_handler(
    host: Any, child: Any,
) -> tuple[
    Callable[[], asyncio.Task[None]], Callable[[], None], asyncio.Future[asyncio.Task[None]],
]:
    """Share one Host-owned teardown between SIGTERM and an explicit owner request."""
    loop = asyncio.get_running_loop()
    stopping: asyncio.Future[asyncio.Task[None]] = loop.create_future()

    def stop() -> asyncio.Task[None]:
        if not stopping.done():
            stopping.set_result(loop.create_task(_owner_stop(host, child)))
        return stopping.result()

    if sys.platform == "win32":
        return stop, lambda: None, stopping
    try:
        loop.add_signal_handler(signal.SIGTERM, stop)
    except (NotImplementedError, RuntimeError, ValueError):
        return stop, lambda: None, stopping

    def uninstall() -> None:
        with contextlib.suppress(Exception):
            loop.remove_signal_handler(signal.SIGTERM)

    return stop, uninstall, stopping


def install_owner_stop(host: Any, child: Any) -> Callable[[], None]:
    """Stop ``host``'s child tree, then the Host, when it receives SIGTERM.

    ``child`` is the process object the Host created its child with. Returns
    the function that removes the handler. A no-op on Windows, where the
    Host's kill-on-close job already ends the tree with the Host.
    """
    if sys.platform == "win32":
        return lambda: None
    return owner_stop_handler(host, child)[1]
