"""Creation-pinned process identities and the Host's owner-driven stop.

A frontend may signal a Session Host only by an identity pinned when the
process was created, never one re-derived later from a pid that may have been
reused. :func:`created_start_token` captures that identity at the creation
boundary: the launcher records its Host's token as soon as it spawns it, and
the Host records its child's, each only while the process is provably still
the one just created (an unreaped POSIX child, or one whose Windows handle is
still held).

The Host owns its child tree. :func:`install_owner_stop` makes a SIGTERM to the
Host stop that tree through the Host itself -- its process group (it is a
session leader outside contained test mode) and its own child-termination
path -- so a frontend never enumerates or signals descendants it cannot pin.
On Windows the Host's kill-on-close job ends the tree when the Host exits.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .osutil import process_start_time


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


def created_start_token(process: Any) -> str | None:
    """The start token of a process this one just created, or ``None``.

    The token is read first and then confirmed to belong to the created
    process: on POSIX the pid must still be this process's unreaped child (so
    it cannot have been reused in between); on Windows the process object
    holds the creation handle, which keeps the pid from being reused.
    """
    pid = getattr(process, "pid", None)
    if type(pid) is not int or pid <= 0:
        return None
    token = process_start_time(pid)
    if token is None or sys.platform == "win32":
        return token
    waitid = getattr(os, "waitid", None)
    if waitid is None:
        return None
    try:
        waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except (OSError, AttributeError):
        return None
    return token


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


async def _owner_stop(host: Any) -> None:
    if sys.platform != "win32" and is_group_leader():
        # The whole tree the Host started, including descendants its child
        # orphaned; the Host's own handler ignores the copy it receives.
        with contextlib.suppress(OSError):
            os.killpg(0, signal.SIGTERM)
    try:
        await asyncio.wait_for(
            asyncio.shield(host._self_reap("stop requested by the Host's owner")),
            _OWNER_STOP_BOUND_S,
        )
    except Exception:
        os._exit(128 + signal.SIGTERM)


def install_owner_stop(host: Any) -> Callable[[], None]:
    """Stop ``host``'s child tree, then the Host, when it receives SIGTERM.

    Returns the function that removes the handler. A no-op on Windows, where
    the Host's kill-on-close job already ends the tree with the Host.
    """
    if sys.platform == "win32":
        return lambda: None
    loop = asyncio.get_running_loop()
    stopping: list[asyncio.Task[None]] = []

    def on_sigterm() -> None:
        if not stopping:
            stopping.append(loop.create_task(_owner_stop(host)))

    try:
        loop.add_signal_handler(signal.SIGTERM, on_sigterm)
    except (NotImplementedError, RuntimeError, ValueError):
        return lambda: None

    def uninstall() -> None:
        with contextlib.suppress(Exception):
            loop.remove_signal_handler(signal.SIGTERM)

    return uninstall
