#!/usr/bin/env python3
"""Provable-liveness lock files -- the shared primitive of the session-state
lattice (#4272).

The worktree picker wants to read every session-state layer's liveness as a
cheap **filesystem** check instead of a subprocess or socket poke: the Copilot
session lock (`inuse.<pid>.lock`, already authoritative), a per-worktree
**mux-lock** (`mux.<id>.lock`), and a per-session **bridge-lock**
(`bridge.<session>.lock`). This module is the common mechanism all three build
on -- a small JSON lock file whose liveness is *provable* so a crash (no clean
teardown) leaves a **detectably stale** lock rather than a false "alive".

Liveness proof: **PID + process start-time**. Presence of the file is not
liveness -- a reader confirms the recorded pid is still alive AND its process
start-time still matches the recorded one, which defeats PID reuse (a new,
unrelated process that happens to inherit the dead owner's pid has a different
start-time, so the lock reads stale). This needs no long-lived handle held open
by the owner, so it works for third-party owners (the mux server) as well as our
own processes -- the durable, broadly-applicable choice over an advisory
``flock`` a live owner must keep held.

Leaf module: no intra-package imports, so every layer (sessions, reclaim,
picker, doctor) can depend on it without a cycle. Everything is best-effort and
never raises on I/O or process-query failure; an unreadable/torn lock reads as
absent, and an unprovable owner (alive pid, unreadable start-time) is treated as
live (fail-open -- never hide a session that might be real).
"""
from __future__ import annotations

import json
import logging
import os
import platform
import tempfile
import time
from threading import Lock
from typing import Any, cast
from pathlib import Path

# Bumped only on a breaking change to the on-disk shape; readers tolerate an
# absent/unknown version (treat as legacy best-effort) so a rollout is safe.
LOCK_SCHEMA = 1
_EXIT_WARNING_LIMIT = 256
_EXIT_WARNED_OWNERS: dict[tuple[int, str], None] = {}
_EXIT_WARNED_LOCK = Lock()


# ---------------------------------------------------------------------------
# Process liveness + identity (cross-platform, dependency-free)
# ---------------------------------------------------------------------------

def _pid_alive(pid: int) -> bool:
    """True when a process with ``pid`` currently exists. Best-effort.

    **Fail-open on an unprovable pid.** Only a definitive "no such process"
    answer reads as dead; an access-denied result means the pid *does* exist
    (you cannot be denied access to a process that isn't there) and any other
    error means we simply cannot tell. Both read as alive, which is the module's
    stated contract -- never hide a session that might be real -- and is what
    makes this safe to use as a reaper's safety veto, where a false "dead"
    terminates a live process.

    Delegates to :func:`single_instance_lease.pid_alive` -- the shared
    liveness primitive also used by the self-retire/reaper backstop
    (process-slot-ownership Phase 4, the downstream tracker) -- rather than
    reimplementing the same OS-level probe a second time in this module.
    """
    if pid <= 0:
        return False
    import single_instance_lease

    return single_instance_lease.pid_alive(pid)


def pid_alive(pid: int) -> bool:
    """Public alias of :func:`_pid_alive` -- "does this pid exist right now?".

    Exposed for callers outside this module that need a **direct** liveness
    probe rather than a lock read (e.g. the launcher-shell reaper asking whether
    a candidate's parent terminal is still running). Inherits that function's
    fail-open contract: an access-denied or otherwise unprovable pid reads as
    alive, so a caller using this as a safety veto over-spares rather than
    over-kills.
    """
    return _pid_alive(pid)


def process_start_time(pid: int) -> str | None:
    """A stable, per-process **start-time identity token** for ``pid``, or None.

    The token only needs to be *stable for the life of the process* and *differ*
    when the pid is later reused -- it is compared for equality, never
    interpreted as a wall-clock. Returns None when the process is gone or its
    start-time can't be read (caller treats None as "can't disprove liveness").

    * Windows -- the process creation ``FILETIME`` (100 ns ticks since 1601) via
      ``GetProcessTimes``.
    * macOS -- microsecond birth time from ``proc_pidinfo(PROC_PIDTBSDINFO)``.
    * Linux -- field 22 (``starttime``, clock ticks since boot) of
      ``/proc/<pid>/stat``.
    """
    if pid <= 0:
        return None
    if platform.system() == "Windows":
        return _start_time_windows(pid)
    if platform.system() == "Darwin":
        return _start_time_darwin(pid)
    return _start_time_posix(pid)


def _start_time_darwin(pid: int) -> str | None:
    from zdd.darwin_identity import birth_time

    return birth_time(pid)


_WIN_KERNEL32: Any = None
_WIN_NT_QUERY: Any = None
_WIN_NT_STRUCTS: tuple[Any, int] | None = None
_WIN_NT_BUF_SIZE = 1 << 20


def _win_kernel32() -> Any:
    global _WIN_KERNEL32
    import ctypes
    from ctypes import wintypes

    real_windll = getattr(ctypes, "WinDLL", None)
    if _WIN_KERNEL32 is not None and _WIN_KERNEL32[0] is real_windll and real_windll is not None:
        return _WIN_KERNEL32[1]
    k32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    k32.GetProcessTimes.restype = wintypes.BOOL
    if real_windll is not None:
        _WIN_KERNEL32 = (real_windll, k32)
    return k32


def _start_time_windows(pid: int) -> str | None:
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    k32 = _win_kernel32()
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        creation = wintypes.FILETIME()
        exit_ = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        ok = k32.GetProcessTimes(
            handle, ctypes.byref(creation), ctypes.byref(exit_),
            ctypes.byref(kernel), ctypes.byref(user),
        )
        if not ok:
            return None
        ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        return str(ticks)
    except OSError:
        return None
    finally:
        k32.CloseHandle(handle)


def windows_process_table() -> dict[int, dict[str, Any]] | None:
    """Snapshot all Windows processes ``{pid: {ppid, name, start_time}}`` via one ``NtQuerySystemInformation`` call.

    Returns ``None`` if the native NT query is unavailable so callers can fall
    back to Toolhelp32 enumeration.
    """
    global _WIN_NT_QUERY, _WIN_NT_STRUCTS, _WIN_NT_BUF_SIZE
    import ctypes
    import ntpath
    from ctypes import wintypes

    try:
        if _WIN_NT_STRUCTS is None:
            class _UnicodeString(ctypes.Structure):
                _fields_ = [
                    ("length", wintypes.USHORT),
                    ("maximum_length", wintypes.USHORT),
                    ("buffer", ctypes.c_void_p),
                ]

            class _SystemProcessInfo(ctypes.Structure):
                _fields_ = [
                    ("next", wintypes.ULONG),
                    ("threads", wintypes.ULONG),
                    ("private", ctypes.c_longlong),
                    ("faults", wintypes.ULONG),
                    ("watermark", wintypes.ULONG),
                    ("cycles", ctypes.c_ulonglong),
                    ("created", ctypes.c_longlong),
                    ("user", ctypes.c_longlong),
                    ("kernel", ctypes.c_longlong),
                    ("image", _UnicodeString),
                    ("priority", ctypes.c_long),
                    ("pid", ctypes.c_void_p),
                    ("ppid", ctypes.c_void_p),
                ]

            _WIN_NT_STRUCTS = (_SystemProcessInfo, ctypes.sizeof(_SystemProcessInfo))

        real_windll = getattr(ctypes, "WinDLL", None)
        if _WIN_NT_QUERY is not None and _WIN_NT_QUERY[0] is real_windll and real_windll is not None:
            query_fn: Any = _WIN_NT_QUERY[1]
        else:
            query = getattr(ctypes, "WinDLL")("ntdll", use_last_error=True).NtQuerySystemInformation
            query.argtypes = [ctypes.c_int, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
            query.restype = ctypes.c_long
            if real_windll is not None:
                _WIN_NT_QUERY = (real_windll, query)
            query_fn = query
        info_cls, struct_size = _WIN_NT_STRUCTS
        size = _WIN_NT_BUF_SIZE
        while True:
            buf = ctypes.create_string_buffer(size)
            needed = wintypes.ULONG()
            status = query_fn(5, buf, size, ctypes.byref(needed))
            if status == 0:
                if size > _WIN_NT_BUF_SIZE:
                    _WIN_NT_BUF_SIZE = size
                break
            if status & 0xFFFFFFFF != 0xC0000004 or size >= 1 << 26:
                return None
            size = max(size * 2, int(needed.value) + 65536)

        table: dict[int, dict[str, Any]] = {}
        offset = 0
        while offset + struct_size <= size:
            entry = info_cls.from_buffer(buf, offset)
            pid = int(entry.pid or 0)
            ppid = int(entry.ppid or 0)
            if entry.image.buffer and entry.image.length:
                raw = ctypes.string_at(entry.image.buffer, entry.image.length).decode("utf-16-le", errors="ignore")
                name = ntpath.basename(raw).lower()
            else:
                name = ""
            table[pid] = {
                "ppid": ppid,
                "name": name,
                "start_time": str(entry.created) if entry.created else None,
            }
            if not entry.next:
                break
            offset += entry.next
        return table
    except (OSError, ValueError, AttributeError):
        return None


def _start_time_posix(pid: int) -> str | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(errors="ignore")
    except OSError:
        return None
    # comm (field 2) may contain spaces/parens -- split on the LAST ')'.
    rparen = stat.rfind(")")
    if rparen == -1:
        return None
    rest = stat[rparen + 1:].split()
    # After comm, `rest` holds fields from state (field 3) onward, so starttime
    # (field 22) is rest[19]: state=0, ppid=1, ... starttime=19.
    if len(rest) < 20:
        return None
    token = rest[19]
    return token if token.isdigit() else None


# ---------------------------------------------------------------------------
# Lock file read / write / liveness / removal
# ---------------------------------------------------------------------------

_WINDOWS_REPLACE_ATTEMPTS = 20
_WINDOWS_REPLACE_DELAY_S = 0.025
_WINDOWS_RETRY_WINERRORS = frozenset({5, 32, 33})


def _windows_replace_file(source: Path, target: Path) -> int:
    """Replace ``target`` with ``source`` via ``ReplaceFileW``; return 0 or Win32 error."""
    import ctypes
    from ctypes import wintypes

    k32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    replace = k32.ReplaceFileW
    replace.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.LPVOID,
    ]
    replace.restype = wintypes.BOOL
    if replace(str(target), str(source), None, 0, None, None):
        return 0
    return int(getattr(ctypes, "get_last_error")())


def _replace_lock_file(source: Path, target: Path) -> None:
    """Atomically replace ``target`` with ``source``, tolerating Windows reader contention."""
    if platform.system() != "Windows":
        os.replace(str(source), str(target))
        return
    import ctypes

    for attempt in range(_WINDOWS_REPLACE_ATTEMPTS):
        try:
            os.replace(str(source), str(target))
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in _WINDOWS_RETRY_WINERRORS:
                raise
            err = _windows_replace_file(source, target)
            if err == 0:
                return
            if attempt == _WINDOWS_REPLACE_ATTEMPTS - 1:
                if err in (2, 3):
                    raise
                raise cast(OSError, getattr(ctypes, "WinError")(err)) from exc
            if err not in _WINDOWS_RETRY_WINERRORS and err not in (2, 3):
                raise cast(OSError, getattr(ctypes, "WinError")(err)) from exc
            time.sleep(_WINDOWS_REPLACE_DELAY_S)


def write_lock(
    path: Path | str, *, pid: int | None = None, extra: dict[str, Any] | None = None,
) -> bool:
    """Atomically write a provable-liveness lock file. Returns success.

    Records the owner ``pid`` (default: this process), its ``start_time`` token,
    a ``created_at`` epoch, and any ``extra`` fields (e.g. ``worktree_id``,
    ``session_id``). Written to a temp file in the same directory then
    atomically replaced, so a reader never sees a torn file. Best-effort:
    returns False (never raises) if the directory can't be created or the write
    fails.
    """
    p = Path(path)
    owner = os.getpid() if pid is None else pid
    payload: dict[str, Any] = {
        "schema": LOCK_SCHEMA,
        "pid": owner,
        "start_time": process_start_time(owner),
        "created_at": time.time(),
    }
    if extra:
        payload.update(extra)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            prefix=p.name + ".", suffix=".tmp", dir=str(p.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            _replace_lock_file(Path(tmp), p)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return False
        return True
    except OSError:
        return False


def read_lock(path: Path | str) -> dict[str, Any] | None:
    """Parse a lock file's JSON payload, or None when absent/torn/unreadable."""
    p = Path(path)
    try:
        if platform.system() == "Windows":
            from zdd.routing_persistence import open_reader

            with open_reader(p) as handle:
                text = handle.read()
        else:
            text = p.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def lock_is_live(data: dict[str, Any] | None) -> bool:
    """Whether a parsed lock payload denotes a **currently live** owner.

    Live iff the recorded pid is still alive AND (its start-time is unknown, or
    still matches the recorded token). A pid-reuse -- an unrelated process now
    holding the dead owner's pid -- has a *different* start-time, so the lock
    reads **stale**. Fail-open on an unprovable-but-alive owner (recorded or
    current start-time unavailable): a live pid with no usable start-time is
    treated as live, so a real session is never hidden by a missing token.
    """
    if not isinstance(data, dict):
        return False
    pid = data.get("pid")
    if not isinstance(pid, int) or not _pid_alive(pid):
        return False
    recorded = data.get("start_time")
    if not recorded:
        return True  # no reuse guard recorded -- can't disprove, assume live
    current = process_start_time(pid)
    if current is None:
        return True  # alive pid, start-time unreadable -- can't disprove
    return str(recorded) == str(current)


def lock_live(path: Path | str) -> bool:
    """Convenience: read ``path`` and report whether its owner is live."""
    return lock_is_live(read_lock(path))


def lock_is_running(data: dict[str, Any] | None) -> bool:
    """Keep unknown owners live, but reject a retained, already-exited process."""
    if not isinstance(data, dict) or not lock_is_live(data):
        return False
    birth = data.get("start_time")
    if not birth or platform.system() not in {"Windows", "Linux"}:
        return True
    from zdd.process_exit import observe_original_exit

    owner = data["pid"], str(birth)
    try:
        exited = observe_original_exit(data["pid"], birth)
    except NotImplementedError:
        return True
    except (OSError, ValueError) as exc:
        with _EXIT_WARNED_LOCK:
            if owner in _EXIT_WARNED_OWNERS:
                return True
            if len(_EXIT_WARNED_OWNERS) >= _EXIT_WARNING_LIMIT:
                del _EXIT_WARNED_OWNERS[next(iter(_EXIT_WARNED_OWNERS))]
            _EXIT_WARNED_OWNERS[owner] = None
        logging.getLogger(__name__).warning(
            "Owner exit evidence unavailable; retaining liveness protection: %s", exc,
        )
        return True
    with _EXIT_WARNED_LOCK:
        _EXIT_WARNED_OWNERS.pop(owner, None)
    return not exited


def remove_lock(path: Path | str) -> None:
    """Remove a lock file if present. Best-effort; never raises."""
    try:
        Path(path).unlink()
    except OSError:
        pass
