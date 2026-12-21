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
_WIN_ERROR_ACCESS_DENIED = 5
_WIN_ERROR_INVALID_PARAMETER = 87
_WIN_SYNCHRONIZE = 0x00100000
_WIN_QUERY_LIMITED_INFO = 0x1000
_WIN_WAIT_OBJECT_0 = 0
_MAX_TRAMPOLINE_DEPTH = 4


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


def _is_windows_venv_trampoline(image_path: str | None) -> bool:
    """Return True when *image_path* is a Windows uv or venv launcher stub."""
    if not image_path:
        return False
    normalized = image_path.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part]
    if not parts:
        return False
    exe_name = parts[-1].casefold()
    if exe_name == "uv.exe":
        return True
    if len(parts) < 3 or parts[-2].casefold() != "scripts":
        return False
    try:
        venv_root = Path(image_path).parent.parent
        return (venv_root / "pyvenv.cfg").is_file()
    except OSError:
        return False


def _windows_process_image_path(pid: int) -> str | None:
    """Return the full executable path for Windows *pid*, or None if unavailable."""
    if os.name != "nt" or pid <= 0:
        return None
    import ctypes
    from ctypes import wintypes

    k32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    handle = int(k32.OpenProcess(_WIN_QUERY_LIMITED_INFO, False, pid) or 0)
    if not handle:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if not k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        return str(buf.value)
    finally:
        k32.CloseHandle(handle)


def _windows_handle_start_time(handle: int) -> str | None:
    """Read creation FILETIME (100ns ticks) from an already-open Windows process handle."""
    import ctypes
    from ctypes import wintypes

    k32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    k32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    k32.GetProcessTimes.restype = wintypes.BOOL
    created = wintypes.FILETIME()
    exited = wintypes.FILETIME()
    kernel = wintypes.FILETIME()
    user = wintypes.FILETIME()
    if not k32.GetProcessTimes(
        handle, ctypes.byref(created), ctypes.byref(exited),
        ctypes.byref(kernel), ctypes.byref(user),
    ):
        return None
    ticks = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
    return str(ticks) if ticks > 0 else None


def _resolve_windows_ancestor_chain(
    self_pid: int,
    immediate_ppid: int,
    *,
    table: dict[int, dict[str, Any]] | None = None,
    get_image_path: Callable[[int], str | None] | None = None,
    is_trampoline: Callable[[str | None], bool] | None = None,
) -> tuple[list[tuple[int, str | None]], bool]:
    """Walk past Windows uv/venv trampoline stubs to find the real caller.

    Returns ``(watch_entries, already_dead)`` where each entry is
    ``(pid, expected_start_time)`` from immediate parent up through the first
    non-trampoline caller. When any required ancestor along the trampoline chain
    is already missing or its PID was reused by a newer process, returns
    ``already_dead=True`` without pinning the recycled PID.
    """
    if table is None:
        from . import locks

        table = locks.windows_process_table()
    if not table or self_pid not in table:
        return ([(immediate_ppid, None)] if immediate_ppid > 0 else []), False

    self_info = table[self_pid]
    cur_start_raw = self_info.get("start_time")
    if not isinstance(cur_start_raw, str) or not cur_start_raw.isdigit():
        return ([(immediate_ppid, None)] if immediate_ppid > 0 else []), False

    image_fn = _windows_process_image_path if get_image_path is None else get_image_path
    trampoline_fn = _is_windows_venv_trampoline if is_trampoline is None else is_trampoline
    cur_pid = self_pid
    cur_start = int(cur_start_raw)
    visited: set[int] = {self_pid}
    chain: list[tuple[int, str | None]] = []

    for _ in range(_MAX_TRAMPOLINE_DEPTH):
        cur_info = table.get(cur_pid)
        parent_pid = cur_info.get("ppid") if isinstance(cur_info, dict) else None
        if not isinstance(parent_pid, int) or parent_pid <= 0 or parent_pid in visited:
            return chain, (cur_pid != self_pid)
        visited.add(parent_pid)
        parent_info = table.get(parent_pid)
        if parent_info is None:
            return chain, True
        parent_start_raw = parent_info.get("start_time")
        if not isinstance(parent_start_raw, str) or not parent_start_raw.isdigit():
            chain.append((parent_pid, None))
            return chain, False
        parent_start = int(parent_start_raw)
        if parent_start > cur_start:
            # Original parent exited and its PID was recycled by a newer process.
            return chain, True
        chain.append((parent_pid, parent_start_raw))
        if trampoline_fn(image_fn(parent_pid)):
            cur_pid = parent_pid
            cur_start = parent_start
            continue
        break
    return chain, False


class _ParentMonitor:
    """Detect exit of the caller process (walking past Windows uv/venv trampolines)."""

    def __init__(
        self,
        ppid: int | None = None,
        *,
        resolve_trampoline: bool | None = None,
    ) -> None:
        self._ppid = os.getppid() if ppid is None else ppid
        self._lock = threading.Lock()
        self._handles: list[int] = []
        self._already_dead = False
        if os.name == "nt" and self._ppid > 0:
            walk = (ppid is None) if resolve_trampoline is None else resolve_trampoline
            self._open_windows_handles(resolve_trampoline=walk)

    def _open_windows_handles(self, *, resolve_trampoline: bool) -> None:
        import ctypes
        from ctypes import wintypes

        if resolve_trampoline:
            entries, already_dead = _resolve_windows_ancestor_chain(os.getpid(), self._ppid)
            if already_dead:
                self._already_dead = True
                return
        else:
            entries = [(self._ppid, None)]

        k32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        for pid, expected_start in entries:
            if pid <= 0:
                continue
            access = _WIN_SYNCHRONIZE | _WIN_QUERY_LIMITED_INFO
            handle = int(k32.OpenProcess(access, False, pid) or 0)
            has_query = bool(handle)
            if not handle:
                err = int(getattr(ctypes, "get_last_error")())
                if err == _WIN_ERROR_INVALID_PARAMETER:
                    self._already_dead = True
                    self.close()
                    return
                if err == _WIN_ERROR_ACCESS_DENIED:
                    handle = int(k32.OpenProcess(_WIN_SYNCHRONIZE, False, pid) or 0)
                    if not handle:
                        if int(getattr(ctypes, "get_last_error")()) == _WIN_ERROR_INVALID_PARAMETER:
                            self._already_dead = True
                            self.close()
                            return
                        continue
                else:
                    continue
            if has_query and expected_start is not None:
                observed = _windows_handle_start_time(handle)
                if observed is not None and observed != expected_start:
                    k32.CloseHandle(handle)
                    self._already_dead = True
                    self.close()
                    return
            self._handles.append(handle)

    def exited(self) -> bool:
        if self._already_dead:
            return True
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            with self._lock:
                if not self._handles:
                    return False
                k32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
                k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
                k32.WaitForSingleObject.restype = wintypes.DWORD
                return any(
                    int(k32.WaitForSingleObject(handle, 0)) == _WIN_WAIT_OBJECT_0
                    for handle in self._handles
                )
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
        with self._lock:
            handles = self._handles
            self._handles = []
            if handles and os.name == "nt":
                import ctypes
                from ctypes import wintypes

                k32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
                k32.CloseHandle.argtypes = [wintypes.HANDLE]
                k32.CloseHandle.restype = wintypes.BOOL
                for handle in handles:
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
    abort_lock = threading.Lock()
    aborted = False
    abort_fn = _default_abort if on_abort is None else on_abort

    def _trigger_abort(reason: str) -> None:
        nonlocal aborted
        with abort_lock:
            if aborted:
                return
            aborted = True
        stop.set()
        abort_fn(reason)

    parent_monitor = _ParentMonitor() if check_parent else None
    interval = max(0.01, poll_interval)
    # On Windows, pipe_closed() issues a synchronous 0-byte WriteFile that can block
    # on the kernel FILE_OBJECT lock while the main thread is blocked writing a full
    # pipe. Isolate Windows pipe probes on their own daemon thread so hard_deadline
    # and parent-exit checks can never be deadlocked by pipe I/O.
    separate_pipe_thread = check_pipes and os.name == "nt"

    def _watch() -> None:
        while True:
            if time.monotonic() >= hard_deadline:
                _trigger_abort("hard-deadline-exceeded")
                return
            if parent_monitor is not None and parent_monitor.exited():
                _trigger_abort("parent-exited")
                return
            if check_pipes and not separate_pipe_thread and (
                pipe_closed(sys.stdout) or pipe_closed(sys.stderr)
            ):
                _trigger_abort("caller-pipe-closed")
                return
            if stop.wait(interval):
                return

    def _watch_pipes() -> None:
        while not stop.wait(interval):
            if pipe_closed(sys.stdout) or pipe_closed(sys.stderr):
                _trigger_abort("caller-pipe-closed")
                return

    watcher = threading.Thread(target=_watch, name="aw-list-watchdog", daemon=True)
    watcher.start()
    pipe_watcher: threading.Thread | None = None
    if separate_pipe_thread:
        pipe_watcher = threading.Thread(
            target=_watch_pipes, name="aw-list-pipe-watchdog", daemon=True,
        )
        pipe_watcher.start()
    try:
        yield list_deadline
    finally:
        stop.set()
        watcher.join(timeout=1.0)
        if pipe_watcher is not None:
            pipe_watcher.join(timeout=0.25)
        if parent_monitor is not None:
            parent_monitor.close()
