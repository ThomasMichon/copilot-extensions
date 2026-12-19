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
from pathlib import Path
import platform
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


def _descendant_pids(
    root_pid: int,
    table: dict[int, int],
    *,
    start_times: dict[int, str] | None = None,
) -> list[int]:
    """Return descendant PIDs of *root_pid* in leaf-first order.

    When *start_times* is provided, only follow parent->child edges where both
    endpoints have numeric start tokens and ``child_start >= parent_start``,
    excluding older unrelated processes whose original parent PID was recycled.
    """
    children: dict[int, list[int]] = {}
    for pid, ppid in table.items():
        if pid != root_pid:
            children.setdefault(ppid, []).append(pid)
    ordered: list[int] = []
    seen: set[int] = {root_pid}

    def _edge_valid(parent: int, child: int) -> bool:
        if start_times is None:
            return True
        p_raw = start_times.get(parent)
        c_raw = start_times.get(child)
        if not p_raw or not c_raw:
            return False
        try:
            return int(c_raw) >= int(p_raw)
        except ValueError:
            return False

    def _walk(parent: int) -> None:
        for child in children.get(parent, ()):
            if child in seen or not _edge_valid(parent, child):
                continue
            seen.add(child)
            _walk(child)
            ordered.append(child)

    _walk(root_pid)
    return ordered


def _terminate_windows_descendants(root_pid: int, excluded: set[int]) -> None:
    from . import locks, procs

    table = locks.windows_process_table()
    if not table:
        return
    ppid_map = {
        pid: int(info["ppid"])
        for pid, info in table.items()
        if isinstance(info.get("ppid"), int)
    }
    start_map = {
        pid: str(info["start_time"])
        for pid, info in table.items()
        if isinstance(info.get("start_time"), str) and info["start_time"]
    }
    if root_pid not in start_map:
        return
    for pid in _descendant_pids(root_pid, ppid_map, start_times=start_map):
        if pid in excluded:
            continue
        start_time = start_map.get(pid)
        if not start_time:
            continue
        procs.terminate_pid_if_identity(pid, start_time)


def _linux_process_table() -> dict[int, dict[str, Any]]:
    """Snapshot Linux processes ``{pid: {ppid, start_time, sid}}`` via ``/proc``."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return {}
    table: dict[int, dict[str, Any]] = {}
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return {}
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            text = (entry / "stat").read_text(errors="ignore")
        except OSError:
            continue
        rparen = text.rfind(")")
        if rparen == -1:
            continue
        rest = text[rparen + 1 :].split()
        if len(rest) < 20 or not rest[1].isdigit() or not rest[19].isdigit():
            continue
        sid = int(rest[3]) if rest[3].isdigit() else None
        table[pid] = {
            "ppid": int(rest[1]),
            "start_time": rest[19],
            "sid": sid,
        }
    return table


def _linux_process_uid(pid: int) -> int | None:
    try:
        return int(os.stat(f"/proc/{pid}").st_uid)
    except OSError:
        return None


def _resolve_linux_pidfd() -> tuple[Callable[[int], int], Callable[[int, int], None]] | None:
    import signal

    pidfd_open = getattr(os, "pidfd_open", None)
    pidfd_send_signal = getattr(signal, "pidfd_send_signal", None)
    if callable(pidfd_open) and callable(pidfd_send_signal):
        return (
            lambda pid: int(pidfd_open(pid)),
            lambda fd, sig: pidfd_send_signal(fd, sig),
        )
    if platform.system() != "Linux":
        return None
    try:
        from zdd.singleton_linux import _open_pidfd, _send_pidfd_signal
    except Exception:
        return None
    return _open_pidfd, _send_pidfd_signal


def _terminate_linux_descendant_if_identity(
    pid: int,
    expected_start_time: str,
    *,
    expected_sid: int | None,
    expected_uid: int | None,
) -> bool:
    """Terminate one Linux descendant only through a verified, identity-bound pidfd.

    Fails closed when pidfd is unavailable or when start time, owner UID, or
    session ID no longer matches after pinning the process handle.
    """
    import signal
    from . import locks

    if pid <= 0 or not expected_start_time:
        return False
    primitives = _resolve_linux_pidfd()
    if primitives is None:
        return False
    pidfd_open, pidfd_send_signal = primitives
    try:
        fd = pidfd_open(pid)
    except (OSError, NotImplementedError):
        return False
    try:
        if locks.process_start_time(pid) != str(expected_start_time):
            return False
        if expected_uid is not None and _linux_process_uid(pid) != expected_uid:
            return False
        if expected_sid is not None:
            getsid = getattr(os, "getsid", None)
            if not callable(getsid):
                return False
            try:
                if int(getsid(pid)) != expected_sid:
                    return False
            except OSError:
                return False
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        try:
            pidfd_send_signal(fd, sigkill)
        except OSError:
            return False
        return True
    finally:
        os.close(fd)


def _terminate_linux_descendants(root_pid: int, excluded: set[int]) -> None:
    getsid = getattr(os, "getsid", None)
    getuid = getattr(os, "getuid", None)
    my_sid = int(getsid(0)) if callable(getsid) else None
    my_uid = int(getuid()) if callable(getuid) else None
    table = _linux_process_table()
    if not table:
        return
    ppid_map = {
        pid: int(info["ppid"])
        for pid, info in table.items()
        if isinstance(info.get("ppid"), int)
    }
    start_map = {
        pid: str(info["start_time"])
        for pid, info in table.items()
        if isinstance(info.get("start_time"), str) and info["start_time"]
    }
    if root_pid not in start_map:
        return
    for pid in _descendant_pids(root_pid, ppid_map, start_times=start_map):
        if pid in excluded:
            continue
        start_time = start_map.get(pid)
        if not start_time:
            continue
        _terminate_linux_descendant_if_identity(
            pid,
            start_time,
            expected_sid=my_sid,
            expected_uid=my_uid,
        )


def terminate_owned_descendants() -> None:
    """Terminate foreground probe subprocesses owned by this list invocation.

    Uses atomic identity-bound handles on Windows (``OpenProcess`` creation-time
    check via ``procs.terminate_pid_if_identity``) and Linux (``/proc`` census
    plus ``pidfd_open``/``pidfd_send_signal``). Excludes independently owned
    resident monitors (WMI-launched on Windows, ``setsid()``-detached on Linux,
    and any PID recorded in ``status-monitor.lock``).

    On macOS and other POSIX platforms lacking an atomic identity-bound process
    handle (matching ``procs.terminate_pid_if_identity`` / ``zdd.diagnostics``),
    this intentionally fails closed without issuing bare ``os.kill()`` signals
    that could race PID reuse; active probes still terminate via their own
    bounded timeouts or closed pipes after ``os._exit()``.
    """
    root_pid = os.getpid()
    excluded = _status_monitor_pids()
    try:
        if os.name == "nt":
            _terminate_windows_descendants(root_pid, excluded)
        elif platform.system() == "Linux":
            _terminate_linux_descendants(root_pid, excluded)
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
