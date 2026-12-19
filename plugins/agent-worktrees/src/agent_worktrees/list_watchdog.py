"""Bounded deadline and caller-liveness watchdog for ``agent-worktrees list --json``.

Prevents remote/background ``list --json --mux-details`` invocations on Windows
(often invoked through ``uv.exe -> .venv\\Scripts\\python.exe -> python.exe``
over SSH) from hanging indefinitely or leaking orphaned process trees after the
caller exits or closes its stdout/stderr pipe.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import os
import select
import stat
import sys
import threading
import time
from typing import Any

_DEADLINE_ENV = "AGENT_WORKTREES_LIST_DEADLINE_SECONDS"
_HARD_GRACE_ENV = "AGENT_WORKTREES_LIST_HARD_GRACE_SECONDS"
DEFAULT_DEADLINE_SECONDS = 30.0
HARD_DEADLINE_GRACE_SECONDS = 15.0
WATCHDOG_POLL_SECONDS = 0.25

_WIN_FILE_TYPE_PIPE = 0x0003
_WIN_ERROR_BROKEN_PIPE = 109
_WIN_ERROR_NO_DATA = 232
_WIN_ERROR_INVALID_PARAMETER = 87
_WIN_SYNCHRONIZE = 0x00100000
_WIN_PROCESS_TERMINATE = 0x0001
_WIN_WAIT_OBJECT_0 = 0


def resolve_deadline_seconds(override: float | None = None) -> float:
    """Resolve the cooperative internal deadline for ``list --json`` (seconds)."""
    if override is not None:
        return max(0.05, float(override))
    raw = os.environ.get(_DEADLINE_ENV, "").strip()
    if raw:
        try:
            value = float(raw)
            if 1.0 <= value <= 300.0:
                return value
        except ValueError:
            pass
    return DEFAULT_DEADLINE_SECONDS


def resolve_hard_grace_seconds(override: float | None = None) -> float:
    """Resolve the extra grace before the hard watchdog terminates a wedged probe."""
    if override is not None:
        return max(0.05, float(override))
    raw = os.environ.get(_HARD_GRACE_ENV, "").strip()
    if raw:
        try:
            value = float(raw)
            if 0.5 <= value <= 60.0:
                return value
        except ValueError:
            pass
    return HARD_DEADLINE_GRACE_SECONDS


@dataclass(frozen=True)
class ListDeadline:
    """Shared monotonic deadline across ``list --json`` probes."""

    deadline: float

    def remaining(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def expired(self) -> bool:
        return time.monotonic() >= self.deadline

    def capped(self, cap: float, *, floor: float = 0.0) -> float:
        rem = self.remaining()
        if rem <= 0.0:
            return 0.0
        return min(cap, max(floor, rem))


def pipe_closed(stream: Any) -> bool:
    """Return True iff *stream* is a pipe whose reading end has closed.

    Writes zero bytes so it never corrupts JSON output on healthy pipes, and
    returns False for consoles, regular files, NUL/devnull, or non-FD streams.
    """
    if stream is None:
        return False
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return False
    if not isinstance(fd, int) or fd < 0:
        return False

    if os.name == "nt":
        return _windows_pipe_closed(fd)
    return _posix_pipe_closed(fd)


def _windows_pipe_closed(fd: int) -> bool:
    import ctypes
    from ctypes import wintypes
    import msvcrt

    try:
        handle = int(getattr(msvcrt, "get_osfhandle")(fd))
    except OSError:
        return False
    if not handle or handle == -1:
        return False
    k32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    k32.GetFileType.argtypes = [wintypes.HANDLE]
    k32.GetFileType.restype = wintypes.DWORD
    if int(k32.GetFileType(handle)) != _WIN_FILE_TYPE_PIPE:
        return False
    k32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.WriteFile.restype = wintypes.BOOL
    written = wintypes.DWORD(0)
    ok = bool(k32.WriteFile(handle, b"", 0, ctypes.byref(written), None))
    if ok:
        return False
    err = int(getattr(ctypes, "get_last_error")())
    return err in (_WIN_ERROR_BROKEN_PIPE, _WIN_ERROR_NO_DATA)


def _posix_pipe_closed(fd: int) -> bool:
    try:
        mode = os.fstat(fd).st_mode
    except OSError:
        return False
    if not stat.S_ISFIFO(mode):
        return False
    poll_factory = getattr(select, "poll", None)
    if poll_factory is None:
        return False
    poller = poll_factory()
    mask = getattr(select, "POLLERR", 0) | getattr(select, "POLLHUP", 0)
    poller.register(fd, mask)
    try:
        events = poller.poll(0)
    except OSError:
        return False
    return any(bool(ev & mask) for _fd, ev in events)


class _ParentMonitor:
    """Detect exit of the immediate parent process without PID-reuse ambiguity."""

    def __init__(self, ppid: int | None = None) -> None:
        self._ppid = os.getppid() if ppid is None else ppid
        self._handle: int | None = None
        self._already_dead = False
        if os.name == "nt" and self._ppid > 0:
            self._open_windows_handle()

    def _open_windows_handle(self) -> None:
        import ctypes
        from ctypes import wintypes

        k32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        handle = int(k32.OpenProcess(_WIN_SYNCHRONIZE, False, self._ppid) or 0)
        if handle:
            self._handle = handle
        elif int(getattr(ctypes, "get_last_error")()) == _WIN_ERROR_INVALID_PARAMETER:
            self._already_dead = True

    def exited(self) -> bool:
        if self._already_dead:
            return True
        if os.name == "nt":
            if not self._handle:
                return False
            import ctypes
            from ctypes import wintypes

            k32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
            k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            k32.WaitForSingleObject.restype = wintypes.DWORD
            return int(k32.WaitForSingleObject(self._handle, 0)) == _WIN_WAIT_OBJECT_0
        if self._ppid <= 1:
            return False
        if os.getppid() != self._ppid:
            return True
        try:
            os.kill(self._ppid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        return False

    def close(self) -> None:
        handle = self._handle
        self._handle = None
        if handle and os.name == "nt":
            import ctypes
            from ctypes import wintypes

            k32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            k32.CloseHandle(handle)


def _status_monitor_pids() -> set[int]:
    """Return any live status-monitor PIDs that must never be terminated on list abort."""
    excluded: set[int] = set()
    try:
        from . import locks, status_monitor_runtime

        data = locks.read_lock(status_monitor_runtime._monitor_lock_path())
        if isinstance(data, dict):
            pid = data.get("pid")
            if isinstance(pid, int) and pid > 0:
                excluded.add(pid)
    except Exception:
        pass
    return excluded


def _descendant_pids(root_pid: int, table: dict[int, int]) -> list[int]:
    """Return descendant PIDs of *root_pid* in leaf-first order."""
    children: dict[int, list[int]] = {}
    for pid, ppid in table.items():
        if pid != root_pid:
            children.setdefault(ppid, []).append(pid)
    ordered: list[int] = []
    seen: set[int] = {root_pid}

    def _walk(parent: int) -> None:
        for child in children.get(parent, ()):
            if child in seen:
                continue
            seen.add(child)
            _walk(child)
            ordered.append(child)

    _walk(root_pid)
    return ordered


def _terminate_windows_descendants(root_pid: int, excluded: set[int]) -> None:
    import ctypes
    from ctypes import wintypes
    from . import locks

    table = locks.windows_process_table()
    if not table:
        return
    ppid_map = {
        pid: int(info["ppid"])
        for pid, info in table.items()
        if isinstance(info.get("ppid"), int)
    }
    victims = [pid for pid in _descendant_pids(root_pid, ppid_map) if pid not in excluded]
    if not victims:
        return
    k32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    for pid in victims:
        handle = int(k32.OpenProcess(_WIN_PROCESS_TERMINATE, False, pid) or 0)
        if not handle:
            continue
        try:
            k32.TerminateProcess(handle, 1)
        finally:
            k32.CloseHandle(handle)


def _terminate_posix_descendants(root_pid: int, excluded: set[int]) -> None:
    import signal
    import subprocess

    getsid = getattr(os, "getsid", None)
    my_sid = int(getsid(0)) if callable(getsid) else None
    ppid_map: dict[int, int] = {}
    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid=,ppid="],
            capture_output=True, text=True, timeout=2.0, check=False,
        )
        for line in (proc.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                ppid_map[int(parts[0])] = int(parts[1])
    except Exception:
        return
    victims: list[int] = []
    for pid in _descendant_pids(root_pid, ppid_map):
        if pid in excluded:
            continue
        if my_sid is not None and callable(getsid):
            try:
                if int(getsid(pid)) != my_sid:
                    continue
            except OSError:
                continue
        victims.append(pid)
    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
    for pid in victims:
        try:
            os.kill(pid, sigkill)
        except OSError:
            pass


def terminate_owned_descendants() -> None:
    """Terminate foreground probe subprocesses owned by this list invocation.

    Excludes independently owned resident monitors (WMI-launched on Windows,
    ``setsid()``-detached on POSIX, and any PID recorded in ``status-monitor.lock``).
    """
    root_pid = os.getpid()
    excluded = _status_monitor_pids()
    try:
        if os.name == "nt":
            _terminate_windows_descendants(root_pid, excluded)
        else:
            _terminate_posix_descendants(root_pid, excluded)
    except Exception:
        pass


def _default_abort(reason: str) -> None:
    terminate_owned_descendants()
    code = 124 if reason == "hard-deadline-exceeded" else 141
    os._exit(code)


@contextmanager
def list_guard(
    *,
    deadline_seconds: float | None = None,
    hard_grace_seconds: float | None = None,
    enabled: bool | None = None,
    poll_interval: float = WATCHDOG_POLL_SECONDS,
    check_parent: bool = True,
    check_pipes: bool = True,
    on_abort: Callable[[str], None] | None = None,
) -> Iterator[ListDeadline]:
    """Enforce a shared cooperative deadline and a hard/caller-exit watchdog."""
    budget = resolve_deadline_seconds(deadline_seconds)
    grace = resolve_hard_grace_seconds(hard_grace_seconds)
    now = time.monotonic()
    list_deadline = ListDeadline(deadline=now + budget)
    active = (not bool(os.environ.get("PYTEST_CURRENT_TEST"))) if enabled is None else enabled
    if not active:
        yield list_deadline
        return

    hard_deadline = list_deadline.deadline + grace
    stop = threading.Event()
    abort_fn = _default_abort if on_abort is None else on_abort
    parent_monitor = _ParentMonitor() if check_parent else None

    def _watch() -> None:
        while not stop.wait(max(0.01, poll_interval)):
            if check_pipes and (pipe_closed(sys.stdout) or pipe_closed(sys.stderr)):
                abort_fn("caller-pipe-closed")
                return
            if parent_monitor is not None and parent_monitor.exited():
                abort_fn("parent-exited")
                return
            if time.monotonic() >= hard_deadline:
                abort_fn("hard-deadline-exceeded")
                return

    watcher = threading.Thread(target=_watch, name="aw-list-watchdog", daemon=True)
    watcher.start()
    try:
        yield list_deadline
    finally:
        stop.set()
        watcher.join(timeout=1.0)
        if parent_monitor is not None:
            parent_monitor.close()
