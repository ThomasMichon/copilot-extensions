"""Host-only child launch options a launcher can opt into.

A Session Host normally starts its child with the Host's environment plus the
launch overlay and discards the child's stderr. A transport launcher (an
``ssh`` client or a provider command) needs two more controls, passed through
the Host's environment and removed before the child starts:

* ``CHILD_ENV_UNSET_ENV`` -- a JSON list of inherited variable names the child
  must not receive (for example the launcher's own virtualenv variables).
* ``CHILD_STDERR_LOG_ENV`` -- a private file that receives the newest
  ``STDERR_LOG_LIMIT`` bytes of the child's stderr, so its diagnostics stay
  readable without ever blocking the child or growing without bound.

A present but empty or malformed option refuses the launch. File I/O for the
stderr log never runs on the Host's event loop: a dedicated writer thread opens
the file without blocking, refuses anything but a private regular file, and
rewrites only the newest snapshot, so a slow file system can neither stall ACP
handling nor back up the child's stderr pipe.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import stat
import sys
import threading

CHILD_ENV_UNSET_ENV = "AGENT_REMOTE_DRIVER_CHILD_ENV_UNSET"
CHILD_STDERR_LOG_ENV = "AGENT_REMOTE_DRIVER_CHILD_STDERR_LOG"
STDERR_LOG_LIMIT = 64 * 1024
_LOG_MODE = 0o600
_DRAINS: set[asyncio.Task[None]] = set()


def _env_key(name: str) -> str:
    return name.casefold() if sys.platform == "win32" else name


def take_child_options(env: dict[str, str]) -> str | None:
    """Apply and remove the Host-only options in ``env``; return the stderr log path.

    An absent option is a no-op; a present one must be well formed, so an empty
    value never silently disables the unset list or the log.
    """
    raw = env.pop(CHILD_ENV_UNSET_ENV, None)
    stderr_log = env.pop(CHILD_STDERR_LOG_ENV, None)
    if raw is not None:
        try:
            names = json.loads(raw)
        except ValueError:
            names = None
        if not isinstance(names, list) or not all(
            isinstance(name, str) and name for name in names
        ):
            raise ValueError("Child environment unset list must be a JSON list of names")
        unset = {_env_key(name) for name in names}
        for key in [key for key in env if _env_key(key) in unset]:
            del env[key]
    if stderr_log is not None and not stderr_log:
        raise ValueError("Child stderr log must name a file")
    return stderr_log


def stderr_mode(stderr_log: str | None) -> int:
    return asyncio.subprocess.PIPE if stderr_log else asyncio.subprocess.DEVNULL


def _open_flags(base: int) -> int:
    # O_NONBLOCK: opening a FIFO never waits for a peer. O_NOFOLLOW: a symlink
    # is refused, not followed. Windows has neither; O_BINARY stops its CRT
    # from translating newlines.
    for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC", "O_BINARY"):
        base |= getattr(os, name, 0)
    return base


def _require_regular(fd: int, path: str) -> os.stat_result:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, "Child stderr log is not a regular file", path)
    return info


def _open_log(path: str) -> int:
    """Open ``path`` as a private, empty regular file without blocking.

    On POSIX an existing file readable by group or others is tightened to
    ``0600`` before anything is written, failing closed when that is not
    permitted. Windows has no POSIX modes: the file keeps the ACL it inherits.
    """
    fd = os.open(path, _open_flags(os.O_WRONLY | os.O_CREAT), _LOG_MODE)
    try:
        info = _require_regular(fd, path)
        if sys.platform != "win32":
            if info.st_mode & 0o077:
                os.fchmod(fd, _LOG_MODE)
            os.set_blocking(fd, True)
        os.ftruncate(fd, 0)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _rewrite(fd: int, data: bytes) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, "Child stderr log write made no progress")
        view = view[written:]
    os.ftruncate(fd, len(data))


class _TailWriter:
    """Writes the newest stderr snapshot from a dedicated daemon thread.

    :meth:`submit` only replaces the pending snapshot, so the drain never waits
    for the file system; snapshots that arrive during a slow write coalesce
    into the newest one, and memory stays bounded by one snapshot. A daemon
    thread never delays the Host's own exit, even if a write never returns.
    """

    def __init__(self, path: str) -> None:
        self._path = path
        self._condition = threading.Condition()
        self._pending: bytes | None = None
        self._closed = False
        self._thread = threading.Thread(
            target=self._run, name="session-host-child-stderr-log", daemon=True,
        )
        self._thread.start()

    def submit(self, data: bytes) -> None:
        with self._condition:
            self._pending = data
            self._condition.notify()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify()

    def join(self, timeout: float | None = None) -> bool:
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def _next(self) -> bytes | None:
        with self._condition:
            while self._pending is None and not self._closed:
                self._condition.wait()
            data, self._pending = self._pending, None
            return data

    def _run(self) -> None:
        try:
            fd = _open_log(self._path)
        except OSError:
            # The child keeps running and its stderr keeps draining; only the
            # log is unavailable.
            return
        try:
            while (data := self._next()) is not None:
                try:
                    _rewrite(fd, data)
                except OSError:
                    return
        finally:
            os.close(fd)


async def _drain(stream: asyncio.StreamReader, writer: _TailWriter, limit: int) -> None:
    tail = bytearray()
    try:
        while chunk := await stream.read(8192):
            tail += chunk
            del tail[:max(0, len(tail) - limit)]
            writer.submit(bytes(tail))
    finally:
        writer.close()


def capture_stderr(
    process: asyncio.subprocess.Process, stderr_log: str | None, limit: int = STDERR_LOG_LIMIT,
) -> asyncio.subprocess.Process:
    """Drain ``process``'s stderr into ``stderr_log`` when one was requested."""
    if stderr_log and process.stderr is not None:
        writer = _TailWriter(stderr_log)
        task = asyncio.get_running_loop().create_task(_drain(process.stderr, writer, limit))
        _DRAINS.add(task)
        task.add_done_callback(_DRAINS.discard)
    return process


def stderr_tail(stderr_log: str | None, lines: int = 10) -> str:
    """The last ``lines`` lines of a child stderr log ("" when absent or not a regular file)."""
    if not stderr_log:
        return ""
    try:
        fd = os.open(stderr_log, _open_flags(os.O_RDONLY))
    except OSError:
        return ""
    try:
        size = _require_regular(fd, stderr_log).st_size
        os.lseek(fd, max(0, size - STDERR_LOG_LIMIT), os.SEEK_SET)
        data = os.read(fd, STDERR_LOG_LIMIT)
    except OSError:
        return ""
    finally:
        os.close(fd)
    text = data.decode("utf-8", errors="replace").rstrip()
    return "\n".join(text.splitlines()[-lines:]) if text else ""
