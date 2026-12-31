"""Host-only child launch options a launcher can opt into.

A Session Host normally starts its child with the Host's environment plus the
launch overlay and discards the child's stderr. A command-transport launcher
(for example a local provider command; a Host never runs ``ssh``) needs two
more controls, passed through the Host's environment and removed before the
child starts:

* ``CHILD_ENV_UNSET_ENV`` -- a JSON list of inherited variable names the child
  must not receive (for example the launcher's own virtualenv variables).
* ``CHILD_STDERR_LOG_ENV`` -- a private file that receives the newest
  ``STDERR_LOG_LIMIT`` bytes of the child's stderr, so its diagnostics stay
  readable without ever blocking the child or growing without bound.

A present but empty or malformed option refuses the launch. File I/O for the
stderr log never runs on the Host's event loop: a dedicated writer thread
rewrites only the newest snapshot, so a slow file system can neither stall ACP
handling nor back up the child's stderr pipe. The log is always a file this
Host creates exclusively, with private permissions (``0600`` or a private
Windows DACL) and without following a link: a regular file already at the path
is unlinked first, and anything else (a symlink, junction or other reparse
point, FIFO, device or directory) refuses the log rather than being opened,
so no existing file is ever truncated through the path. Readers verify the
same identity. The Host awaits :func:`finish_stderr_capture` during teardown
so the final snapshot reaches the file before it exits; an exit hook bounds
the same flush for paths that never reach that teardown.
"""

from __future__ import annotations

import asyncio
import atexit
import errno
import json
import os
import stat
import sys
import threading
import time
import weakref
from pathlib import Path

from agent_procutil._daemon_instance_owner import open_private

CHILD_ENV_UNSET_ENV = "AGENT_REMOTE_DRIVER_CHILD_ENV_UNSET"
CHILD_STDERR_LOG_ENV = "AGENT_REMOTE_DRIVER_CHILD_STDERR_LOG"
STDERR_LOG_LIMIT = 64 * 1024
STDERR_FLUSH_SECONDS = 5.0
_DRAINS: set[asyncio.Task[None]] = set()
_CAPTURES: weakref.WeakKeyDictionary[object, tuple[asyncio.Task[None], _TailWriter]] = (
    weakref.WeakKeyDictionary()
)
_LIVE_WRITERS: set[_TailWriter] = set()
_LIVE_LOCK = threading.Lock()
_EXIT_HOOK: list[bool] = []


def detach_stdio_from_frontend() -> None:
    """Close the frontend's crash-tail pipe once the Host publishes readiness."""
    try:
        devnull_fd = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        return
    try:
        os.dup2(devnull_fd, sys.stdout.fileno())
        os.dup2(devnull_fd, sys.stderr.fileno())
    except (OSError, ValueError):
        pass
    finally:
        os.close(devnull_fd)


def env_key(name: str) -> str:
    """The identity of environment variable ``name`` on this platform.

    Windows environment names are case-insensitive, so the Host matches its
    unset list case-insensitively there; a launch that builds the list uses
    the same rule.
    """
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
            raise ValueError(f"{CHILD_ENV_UNSET_ENV} must be a JSON list of variable names")
        unset = {env_key(name) for name in names}
        for key in [key for key in env if env_key(key) in unset]:
            del env[key]
    if stderr_log is not None and not stderr_log:
        raise ValueError(f"{CHILD_STDERR_LOG_ENV} must name a file")
    return stderr_log


def stderr_mode(stderr_log: str | None) -> int:
    return asyncio.subprocess.PIPE if stderr_log else asyncio.subprocess.DEVNULL


def _open_flags(base: int) -> int:
    # POSIX: O_NOFOLLOW refuses a symlink. Windows has no equivalent flag;
    # open_private opens a reparse point itself instead of its target.
    for name in ("O_NOFOLLOW", "O_CLOEXEC", "O_BINARY"):
        base |= getattr(os, name, 0)
    return base


_FILE_ATTRIBUTE_REPARSE_POINT = 0x400  # stat.FILE_ATTRIBUTE_REPARSE_POINT (win32-only)


def _plain_file(info: os.stat_result) -> bool:
    reparse = getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    return stat.S_ISREG(info.st_mode) and not reparse


def _refuse(path: str) -> OSError:
    return OSError(errno.EINVAL, "Child stderr log is not a regular file", path)


def _create_exclusive(path: str) -> int:
    fd = open_private(Path(path), _open_flags(os.O_WRONLY | os.O_CREAT | os.O_EXCL))
    try:
        if not _plain_file(os.fstat(fd)):
            raise _refuse(path)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_log(path: str) -> int:
    """Create ``path`` as a new private regular file and return its descriptor.

    Creation is exclusive and never follows a link, so it cannot reach an
    existing file. A plain regular file already at the path is unlinked first
    (unlinking only removes the name, never another file's content); any other
    entry is refused. A replacement racing the unlink makes creation fail.
    """
    try:
        return _create_exclusive(path)
    except FileExistsError:
        if not _plain_file(os.lstat(path)):
            raise _refuse(path) from None
    os.unlink(path)
    return _create_exclusive(path)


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
    into the newest one, and memory stays bounded by one snapshot. The thread
    is a daemon so a write that never returns cannot hold the Host open; the
    Host instead waits a bounded time for it (:func:`finish_stderr_capture`
    and the exit hook).
    """

    def __init__(self, path: str) -> None:
        self._path = path
        self._condition = threading.Condition()
        self._pending: bytes | None = None
        self._closed = False
        self._thread = threading.Thread(
            target=self._run, name="session-host-child-stderr-log", daemon=True,
        )
        with _LIVE_LOCK:
            _LIVE_WRITERS.add(self)
            if not _EXIT_HOOK:
                atexit.register(_flush_at_exit)
                _EXIT_HOOK.append(True)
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
            self._write_all()
        finally:
            with _LIVE_LOCK:
                _LIVE_WRITERS.discard(self)

    def _write_all(self) -> None:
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


def _flush_at_exit(timeout: float = STDERR_FLUSH_SECONDS) -> bool:
    """Close every live writer and wait, within ``timeout`` in total, for each."""
    deadline = time.monotonic() + timeout
    with _LIVE_LOCK:
        writers = list(_LIVE_WRITERS)
    for writer in writers:
        writer.close()
    return all(writer.join(max(0.0, deadline - time.monotonic())) for writer in writers)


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
        _CAPTURES[process] = (task, writer)
    return process


async def finish_stderr_capture(
    process: object, timeout: float = STDERR_FLUSH_SECONDS,
) -> bool:
    """Flush ``process``'s stderr log without blocking the event loop.

    Waits at most ``timeout`` seconds for the drain to reach end of file
    (cancelling it at the deadline, for example when a grandchild still holds
    the pipe), then at most ``timeout`` seconds more for the writer thread to
    store the final snapshot. Returns whether the log was completely flushed;
    a process without a log capture is trivially flushed.
    """
    try:
        capture = _CAPTURES.pop(process, None)
    except TypeError:
        capture = None
    if capture is None:
        return True
    drain, writer = capture
    try:
        _, pending = await asyncio.wait({drain}, timeout=timeout)
        if pending:
            drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
    finally:
        writer.close()
    deadline = time.monotonic() + timeout
    while not writer.join(0):
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.01)
    return True


def _open_for_reading(path: str) -> int | None:
    try:
        before = os.lstat(path)
        if not _plain_file(before):
            return None
        # O_NONBLOCK: a FIFO swapped in after the check never waits for a peer.
        fd = open_private(Path(path), _open_flags(os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)))
    except OSError:
        return None
    try:
        after = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None
    if _plain_file(after) and os.path.samestat(before, after):
        return fd
    os.close(fd)
    return None


def stderr_tail(stderr_log: str | None, lines: int = 10) -> str:
    """The last ``lines`` lines of a child stderr log.

    Only the trailing line breaks are removed; other whitespace is kept. Returns
    "" when ``lines`` is not positive, when the log is absent, or when the path
    is not the plain regular file it named when checked (a link or reparse point
    is never read through).
    """
    if lines <= 0 or not stderr_log:
        return ""
    fd = _open_for_reading(stderr_log)
    if fd is None:
        return ""
    try:
        size = os.fstat(fd).st_size
        os.lseek(fd, max(0, size - STDERR_LOG_LIMIT), os.SEEK_SET)
        data = os.read(fd, STDERR_LOG_LIMIT)
    except OSError:
        return ""
    finally:
        os.close(fd)
    text = data.decode("utf-8", errors="replace").rstrip("\r\n")
    return "\n".join(text.splitlines()[-lines:]) if text else ""
