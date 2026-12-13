"""Process discovery + termination by working directory (dependency-free).

When a worktree is reaped, processes that were spawned inside it (a stray
``gh``, an ``agent-worktrees status-updater``, a leftover shell) may outlive
the session with their **current working directory** still rooted in the
worktree.  On Windows an open cwd handle keeps a directory locked, so
``shutil.rmtree`` fails and the worktree is left behind as an empty shell.

This module finds and terminates those orphans.  It is intentionally
**dependency-free** (pure ``ctypes`` on Windows, ``/proc`` on POSIX, matching
the style already used in :mod:`agent_worktrees.sessions`) and degrades
gracefully -- any failure to enumerate or read a process is swallowed so a
cleanup is never crashed by this best-effort sweep.
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

__all__ = [
    "checkout_retirement_blocker",
    "copilot_relaunch_path",
    "count_processes_named",
    "is_descendant_of",
    "parent_pid",
    "process_age_seconds",
    "process_executable_path",
    "processes_with_cwd_under",
    "processes_with_executable_under",
    "terminate_pid",
    "terminate_pid_if_identity",
    "terminate_processes_under",
    "terminate_processes_under_executable",
]


def _norm(p: str) -> str:
    """Normalize a path for prefix comparison (resolve, strip trailing sep)."""
    try:
        return os.path.normcase(os.path.normpath(os.path.abspath(p)))
    except (OSError, ValueError):
        return os.path.normcase(p.rstrip("\\/"))


def _is_under(cwd: str, root: str) -> bool:
    """True when ``cwd`` is ``root`` or a descendant of it."""
    if not cwd:
        return False
    c, r = _norm(cwd), _norm(root)
    return c == r or c.startswith(r + os.sep)


def _physical_path(path: str, *, strict: bool = False) -> str:
    resolved = os.path.realpath(path, strict=strict)
    if os.name == "nt" and resolved.startswith("\\\\?\\"):
        return "\\\\" + resolved[8:] if resolved[4:8].upper() == "UNC\\" else resolved[4:]
    return resolved


# ---------------------------------------------------------------------------
# POSIX
# ---------------------------------------------------------------------------

def _iter_processes_posix(*, strict: bool = False) -> Iterator[tuple[int, str, str]]:
    """Yield ``(pid, cwd, name)`` for readable processes via ``/proc``."""
    proc = Path("/proc")
    try:
        entries = list(proc.iterdir())
    except OSError:
        if strict:
            raise
        return
    if strict and str(os.getpid()) not in (entry.name for entry in entries):
        raise OSError("process inspection unavailable: /proc does not contain the inspecting process")
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            cwd = os.readlink(entry / "cwd")
        except OSError:
            continue
        name = ""
        try:
            name = (entry / "comm").read_text(errors="ignore").strip()
        except OSError:
            pass
        yield pid, cwd, name


def _terminate_posix(pid: int) -> bool:
    import signal
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        return False


def _parent_pid_posix(pid: int) -> int | None:
    """Return ``pid``'s parent pid via ``/proc/<pid>/stat`` field 4 (ppid)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(errors="ignore")
    except OSError:
        return None
    # comm (field 2) may contain spaces/parens -- split on the LAST ')'.
    rparen = stat.rfind(")")
    if rparen == -1:
        return None
    rest = stat[rparen + 1:].split()
    # After comm, `rest` holds fields from state (field 3) onward, so ppid
    # (field 4) is rest[1]: state=rest[0], ppid=rest[1].
    if len(rest) < 2:
        return None
    try:
        return int(rest[1])
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Windows -- read each process's cwd from its PEB (64-bit layout)
# ---------------------------------------------------------------------------

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_VM_READ = 0x0010
_PROCESS_TERMINATE = 0x0001
# Offsets into the 64-bit PEB / RTL_USER_PROCESS_PARAMETERS.
_PEB_PROCESS_PARAMETERS_OFFSET = 0x20
_RTL_CURRENT_DIRECTORY_OFFSET = 0x38  # UNICODE_STRING DosPath
_UNICODE_STRING_BUFFER_OFFSET = 8     # PWSTR Buffer within UNICODE_STRING (x64)


def _win_kernel32() -> Any:
    if sys.platform != "win32":
        raise OSError("Windows only")
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.ReadProcessMemory.argtypes = [
        wintypes.HANDLE, wintypes.LPCVOID, wintypes.LPVOID,
        ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t),
    ]
    k32.ReadProcessMemory.restype = wintypes.BOOL
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL
    k32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    k32.GetProcessTimes.restype = wintypes.BOOL
    k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD,
        wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    return k32


def _win_enum_pids(*, strict: bool = False) -> list[int]:
    if sys.platform != "win32":
        if strict:
            raise OSError("Windows only")
        return []
    import ctypes
    from ctypes import wintypes

    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    psapi.EnumProcesses.argtypes = [
        ctypes.POINTER(wintypes.DWORD), wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    psapi.EnumProcesses.restype = wintypes.BOOL

    count = 4096
    while True:
        arr = (wintypes.DWORD * count)()
        needed = wintypes.DWORD()
        if not psapi.EnumProcesses(arr, ctypes.sizeof(arr), ctypes.byref(needed)):
            if strict:
                raise ctypes.WinError(ctypes.get_last_error())
            return []
        got = needed.value // ctypes.sizeof(wintypes.DWORD)
        if got < count:
            return [arr[i] for i in range(got) if arr[i]]
        count *= 2  # buffer was full -- grow and retry


def _win_read_cwd(k32: Any, pid: int) -> tuple[str, str]:
    """Return ``(cwd, exe_name)`` for ``pid`` (either may be ``""``)."""
    if sys.platform != "win32":
        return "", ""
    import ctypes
    from ctypes import wintypes

    handle = k32.OpenProcess(
        _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_VM_READ, False, pid)
    if not handle:
        return "", ""
    try:
        exe_name = ""
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            exe_name = Path(buf.value).name.lower()

        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)

        class _PBI(ctypes.Structure):
            _fields_ = [
                ("Reserved1", ctypes.c_void_p),       # ExitStatus (+ pad)
                ("PebBaseAddress", ctypes.c_void_p),
                ("Reserved2", ctypes.c_void_p * 2),
                ("UniqueProcessId", ctypes.c_void_p),
                ("Reserved3", ctypes.c_void_p),
            ]

        ntdll.NtQueryInformationProcess.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
            wintypes.ULONG, ctypes.POINTER(wintypes.ULONG),
        ]
        ntdll.NtQueryInformationProcess.restype = ctypes.c_long

        pbi = _PBI()
        status = ntdll.NtQueryInformationProcess(
            handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), None)
        if status != 0 or not pbi.PebBaseAddress:
            return "", exe_name

        def _rpm(addr: int, length: int) -> bytes | None:
            out = (ctypes.c_char * length)()
            read = ctypes.c_size_t(0)
            ok = k32.ReadProcessMemory(
                handle, ctypes.c_void_p(addr), out, length, ctypes.byref(read))
            if not ok or read.value != length:
                return None
            return out.raw

        pp_raw = _rpm(pbi.PebBaseAddress + _PEB_PROCESS_PARAMETERS_OFFSET, 8)
        if not pp_raw:
            return "", exe_name
        params = int.from_bytes(pp_raw, "little")
        if not params:
            return "", exe_name

        us_raw = _rpm(params + _RTL_CURRENT_DIRECTORY_OFFSET, 16)
        if not us_raw:
            return "", exe_name
        length = int.from_bytes(us_raw[0:2], "little")
        ptr = int.from_bytes(
            us_raw[_UNICODE_STRING_BUFFER_OFFSET:_UNICODE_STRING_BUFFER_OFFSET + 8],
            "little")
        if not length or not ptr:
            return "", exe_name
        cwd_raw = _rpm(ptr, length)
        if not cwd_raw:
            return "", exe_name
        return cwd_raw.decode("utf-16-le", "ignore").rstrip("\\/"), exe_name
    finally:
        k32.CloseHandle(handle)


def _win_parent_pid(pid: int) -> int | None:
    """Return ``pid``'s parent pid via ``NtQueryInformationProcess``."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    try:
        k32 = _win_kernel32()
    except OSError:
        return None
    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)

        class _PBI(ctypes.Structure):
            _fields_ = [
                ("ExitStatus", ctypes.c_void_p),
                ("PebBaseAddress", ctypes.c_void_p),
                ("AffinityMask", ctypes.c_void_p),
                ("BasePriority", ctypes.c_void_p),
                ("UniqueProcessId", ctypes.c_void_p),
                ("InheritedFromUniqueProcessId", ctypes.c_void_p),
            ]

        ntdll.NtQueryInformationProcess.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
            wintypes.ULONG, ctypes.POINTER(wintypes.ULONG),
        ]
        ntdll.NtQueryInformationProcess.restype = ctypes.c_long

        pbi = _PBI()
        status = ntdll.NtQueryInformationProcess(
            handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), None)
        if status != 0:
            return None
        ppid = int(pbi.InheritedFromUniqueProcessId or 0)
        return ppid or None
    except OSError:
        return None
    finally:
        k32.CloseHandle(handle)


def _process_age_seconds_posix(pid: int) -> float | None:
    """Seconds elapsed since ``pid`` started, via ``/proc/<pid>/stat`` +
    ``/proc/uptime`` (both in the kernel's own clock-tick/uptime units)."""
    if sys.platform == "win32":
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(errors="ignore")
        uptime_text = Path("/proc/uptime").read_text(errors="ignore")
    except OSError:
        return None
    rparen = stat.rfind(")")
    if rparen == -1:
        return None
    rest = stat[rparen + 1:].split()
    if len(rest) < 20:
        return None
    try:
        starttime_ticks = int(rest[19])
        clk_tck = os.sysconf("SC_CLK_TCK")
        uptime_seconds = float(uptime_text.split()[0])
    except (ValueError, OSError, IndexError):
        return None
    if not clk_tck:
        return None
    return max(0.0, uptime_seconds - (starttime_ticks / clk_tck))


def _win_process_age_seconds(pid: int) -> float | None:
    """Seconds elapsed since ``pid`` started via ``GetProcessTimes``."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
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
    k32.GetSystemTimeAsFileTime.argtypes = [ctypes.POINTER(wintypes.FILETIME)]

    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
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
        created_ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        now = wintypes.FILETIME()
        k32.GetSystemTimeAsFileTime(ctypes.byref(now))
        now_ticks = (now.dwHighDateTime << 32) | now.dwLowDateTime
        return max(0.0, (now_ticks - created_ticks) / 10_000_000.0)
    except OSError:
        return None
    finally:
        k32.CloseHandle(handle)


def process_age_seconds(pid: int) -> float | None:
    """Seconds elapsed since ``pid`` started, or ``None`` when unreadable.

    Best-effort and dependency-free on both platforms; never raises.
    """
    if pid <= 0:
        return None
    try:
        if platform.system() == "Windows":
            return _win_process_age_seconds(pid)
        return _process_age_seconds_posix(pid)
    except OSError:
        return None


# A candidate this old is treated as genuinely stuck rather than a launcher's
# still-in-flight subprocess call -- #4268 observed wedged invocations
# surviving for roughly two hours; a short-lived `resolve`/`activity-log`/
# `get` call normally completes in well under a minute. Generous on purpose:
# ancestor protection is meant to shield brief legitimate work, not
# indefinitely shelter anything descended from a live launcher.
_PROTECT_ANCESTOR_GRACE_SECONDS = 120.0


def parent_pid(pid: int) -> int | None:
    """Return ``pid``'s parent pid, or ``None`` when unknown/unreadable.

    Best-effort and dependency-free on both platforms; never raises.
    """
    if pid <= 0:
        return None
    try:
        if platform.system() == "Windows":
            return _win_parent_pid(pid)
        return _parent_pid_posix(pid)
    except OSError:
        return None


def is_descendant_of(pid: int, ancestors: set[int], *, max_depth: int = 64) -> bool:
    """True when ``pid`` (or an ancestor of it) is in ``ancestors``.

    Walks the parent-pid chain, bounded by ``max_depth`` so a misread or
    (impossible, but never trust an OS API unconditionally) cyclic chain
    can't loop forever. A broken/unreadable chain simply stops the walk and
    returns False -- this is a safety exclusion, so failing to *prove*
    descent must never be treated as descent.
    """
    if not ancestors:
        return False
    seen: set[int] = set()
    current = pid
    for _ in range(max_depth):
        if current in ancestors:
            return True
        if current <= 0 or current in seen:
            return False
        seen.add(current)
        nxt = parent_pid(current)
        if not nxt:
            return False
        current = nxt
    return False


def process_executable_path(pid: int) -> str | None:
    """Return the absolute executable path for a live process when supported."""
    if pid <= 0:
        return None
    if platform.system() == "Windows":
        import ctypes
        from ctypes import wintypes

        try:
            k32 = _win_kernel32()
        except OSError:
            return None
        handle = k32.OpenProcess(
            _PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return None
        try:
            buf = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buf))
            if not k32.QueryFullProcessImageNameW(
                handle, 0, buf, ctypes.byref(size)
            ):
                return None
            path = buf.value
        finally:
            k32.CloseHandle(handle)
    else:
        proc_link = Path("/proc") / str(pid) / "exe"
        try:
            path = os.readlink(proc_link)
        except OSError:
            return None
        if path.endswith(" (deleted)"):
            path = str(proc_link) if os.access(proc_link, os.X_OK) else ""
    return path if path and os.path.isabs(path) else None


def copilot_relaunch_path(
    process_path: str | None,
    *,
    timeout: float = 5.0,
) -> str | None:
    """Return a predecessor-derived executable that identifies as Copilot.

    Package managers may rename an in-use Windows executable to
    ``copilot.exe.old-*`` while the predecessor keeps running from that image.
    Such retained images can exist and report valid file metadata yet silently
    exit when relaunched. Prefer the canonical sibling for that replacement
    shape, then require a bounded ``--version`` probe before trusting either
    path as a handoff launch authority.
    """
    if not process_path or not os.path.isabs(process_path):
        return None
    original = Path(process_path)
    candidates: list[Path] = []
    name = original.name.lower()
    if platform.system() == "Windows" and name.startswith("copilot.exe.old"):
        candidates.append(original.with_name("copilot.exe"))
    candidates.append(original)

    seen: set[str] = set()
    for candidate in candidates:
        normalized = os.path.normcase(os.path.abspath(candidate))
        if normalized in seen:
            continue
        seen.add(normalized)
        try:
            if not candidate.is_file():
                continue
            probe = subprocess.run(
                [str(candidate), "--version"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        output = f"{probe.stdout}\n{probe.stderr}".lower()
        if probe.returncode == 0 and "github copilot cli" in output:
            return str(candidate)
    return None


def _terminate_windows(k32: Any, pid: int) -> bool:
    handle = k32.OpenProcess(_PROCESS_TERMINATE, False, pid)
    if not handle:
        return False
    try:
        return bool(k32.TerminateProcess(handle, 1))
    finally:
        k32.CloseHandle(handle)


def _windows_start_time_from_handle(k32: Any, handle: Any) -> str | None:
    import ctypes
    from ctypes import wintypes

    created = wintypes.FILETIME()
    exited = wintypes.FILETIME()
    kernel = wintypes.FILETIME()
    user = wintypes.FILETIME()
    if not k32.GetProcessTimes(
        handle,
        ctypes.byref(created),
        ctypes.byref(exited),
        ctypes.byref(kernel),
        ctypes.byref(user),
    ):
        return None
    return str((created.dwHighDateTime << 32) | created.dwLowDateTime)


def _terminate_windows_if_identity(
    pid: int, expected_start_time: str
) -> dict[str, Any]:
    k32 = _win_kernel32()
    handle = k32.OpenProcess(
        _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_TERMINATE,
        False,
        pid,
    )
    if not handle:
        return {
            "killed": False, "identity_verified": False,
            "method": "windows-handle-unavailable",
        }
    try:
        current = _windows_start_time_from_handle(k32, handle)
        if current != str(expected_start_time):
            return {
                "killed": False, "identity_verified": False,
                "method": "windows-handle-identity-mismatch",
            }
        return {
            "killed": bool(k32.TerminateProcess(handle, 1)),
            "identity_verified": True,
            "method": "windows-verified-handle",
        }
    finally:
        k32.CloseHandle(handle)


def _terminate_posix_if_identity(
    pid: int, expected_start_time: str
) -> dict[str, Any]:
    import signal

    pidfd_open = getattr(os, "pidfd_open", None)
    pidfd_send_signal = getattr(signal, "pidfd_send_signal", None)
    if not callable(pidfd_open) or not callable(pidfd_send_signal):
        return {
            "killed": False, "identity_verified": False,
            "method": "pidfd-unavailable",
        }
    try:
        fd = pidfd_open(pid, 0)
    except OSError:
        return {
            "killed": False, "identity_verified": False,
            "method": "pidfd-open-failed",
        }
    try:
        from . import locks

        if locks.process_start_time(pid) != str(expected_start_time):
            return {
                "killed": False, "identity_verified": False,
                "method": "pidfd-identity-mismatch",
            }
        try:
            pidfd_send_signal(fd, signal.SIGTERM)
        except OSError:
            return {
                "killed": False, "identity_verified": True,
                "method": "pidfd-signal-failed",
            }
        return {
            "killed": True, "identity_verified": True,
            "method": "pidfd",
        }
    finally:
        os.close(fd)


def terminate_pid_if_identity(
    pid: int, expected_start_time: str | None, *, exit_timeout: float | None = None,
) -> dict[str, Any]:
    """Terminate only through an OS object bound to the verified process.

    Windows verifies creation time and calls ``TerminateProcess`` through the
    same open handle. POSIX opens a pidfd, verifies the expected ``/proc`` start
    token, then signals through that pidfd. If either atomic identity mechanism
    is unavailable, this verified path fails closed.
    """
    if exit_timeout is not None:
        from zdd.diagnostics import terminate_pid_if_identity as terminate_native

        return dict(terminate_native(pid, expected_start_time, exit_timeout=exit_timeout))
    if pid <= 0 or not expected_start_time:
        return {
            "killed": False, "identity_verified": False,
            "method": "identity-unavailable",
        }
    if platform.system() == "Windows":
        return _terminate_windows_if_identity(pid, str(expected_start_time))
    return _terminate_posix_if_identity(pid, str(expected_start_time))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def terminate_pid(pid: int) -> bool:
    """Terminate a single process by pid. Best-effort; returns success.

    A dependency-free, platform-aware wrapper over the same terminators used by
    :func:`terminate_processes_under`, exposed for callers (e.g. the session
    reaper) that have already resolved an *exact* pid and must not re-scan by
    cwd. Never raises: an unopenable/already-gone pid returns ``False``.
    """
    try:
        if platform.system() == "Windows":
            try:
                k32 = _win_kernel32()
            except OSError:
                return False
            killed = _terminate_windows(k32, pid)
        else:
            killed = _terminate_posix(pid)
        try:
            from . import reap_audit
            reap_audit.record("pid", pid, reason="terminate_pid", killed=killed)
        except Exception:
            pass
        return killed
    except OSError:
        return False


def count_processes_named(name: str, *, exclude_pid: int | None = None) -> int:
    """Count live processes whose executable basename (stem) matches ``name``.

    Case-insensitive; strips a Windows ``.exe`` suffix before comparing.
    Best-effort and dependency-free like the rest of this module: any
    enumeration failure returns 0 rather than raising, so a safety check
    built on this degrades to "assume none" rather than crashing its caller.
    Excludes the current process (or an explicit ``exclude_pid``) so a
    caller checking "is any OTHER copilot process running" doesn't count
    itself.
    """
    exclude = exclude_pid if exclude_pid is not None else os.getpid()
    target = name.lower().removesuffix(".exe")
    count = 0
    try:
        if platform.system() == "Windows":
            try:
                k32 = _win_kernel32()
            except OSError:
                return 0
            for pid in _win_enum_pids():
                if pid == exclude:
                    continue
                try:
                    _cwd, exe_name = _win_read_cwd(k32, pid)
                except OSError:
                    continue
                if exe_name and exe_name.removesuffix(".exe") == target:
                    count += 1
        else:
            for pid, _cwd, proc_name in _iter_processes_posix():
                if pid == exclude:
                    continue
                if proc_name and proc_name.lower() == target:
                    count += 1
    except Exception:
        return 0
    return count


def processes_with_cwd_under(
    root: str, *, exclude_pids: set[int] | None = None, require_available: bool = False,
) -> list[dict[str, Any]]:
    """Find processes whose cwd is at or under ``root``."""
    system = platform.system()
    if require_available and system not in {"Windows", "Linux"}:
        raise OSError(f"cwd inspection unsupported on {system}")
    if require_available:
        root = _physical_path(root, strict=True)
    excluded = {os.getpid()}
    if exclude_pids:
        excluded |= exclude_pids
    hits: list[dict[str, Any]] = []

    if system == "Windows":
        try:
            k32 = _win_kernel32()
        except OSError:
            if require_available:
                raise
            return hits
        pids = _win_enum_pids(strict=True) if require_available else _win_enum_pids()
        if require_available and os.getpid() not in pids:
            raise OSError("process inspection unavailable: enumeration omits the inspecting process")
        for pid in pids:
            if pid in excluded:
                continue
            try:
                cwd, name = _win_read_cwd(k32, pid)
            except OSError:
                continue
            candidate = _physical_path(cwd) if require_available and cwd else cwd
            if _is_under(candidate, root):
                hits.append({"pid": pid, "name": name})
    else:
        processes = _iter_processes_posix(strict=True) if require_available else _iter_processes_posix()
        for pid, cwd, name in processes:
            if pid in excluded:
                continue
            candidate = _physical_path(cwd) if require_available and cwd else cwd
            if _is_under(candidate, root):
                hits.append({"pid": pid, "name": name})
    return hits


def checkout_retirement_blocker(root: str) -> str | None:
    """Keep unavailable cwd discovery distinct from a supported empty result."""
    try:
        root = _physical_path(root, strict=True)
        if _is_under(_physical_path(os.getcwd()), root):
            return f"live process still uses the checkout: current process({os.getpid()})"
        holders = processes_with_cwd_under(root, require_available=True)
    except OSError as exc:
        return f"cwd inspection unavailable: {exc}; checkout removal deferred"
    if holders:
        names = ", ".join(f"{p['name'] or '?'}({p['pid']})" for p in holders)
        return f"live process(es) still use the checkout: {names}"
    return None


_SACRED_PROCESS_STEMS = frozenset({"copilot", "session-host", "sshd"})
_SACRED_DAEMON_SERVICES = frozenset({"agent-bridge-session-host"})


def _is_sacred_process_name(raw_name: object) -> bool:
    if not isinstance(raw_name, str) or not raw_name.strip():
        return False
    stem = Path(raw_name.strip()).name.lower().removesuffix(".exe")
    return stem in _SACRED_PROCESS_STEMS


def _registered_sacred_daemon_pids() -> set[int]:
    """Return live PIDs registered as interpreter-backed sacred daemons (e.g. Session Host)."""
    sacred: set[int] = set()
    try:
        from agent_procutil import _daemon_instance_store as store
        from agent_procutil._daemon_instance_identity import identity_state
        from agent_procutil.daemon_instances import REGISTRY_ENV, default_registry_root
    except Exception:
        return sacred
    roots: list[Path] = []
    env_root = os.environ.get(REGISTRY_ENV, "").strip()
    if env_root:
        roots.append(Path(env_root))
    try:
        roots.append(default_registry_root())
    except Exception:
        pass
    seen_roots: set[str] = set()
    for root in roots:
        norm_r = _norm(str(root))
        if norm_r in seen_roots or not root.is_dir():
            continue
        seen_roots.add(norm_r)
        try:
            entries = list(root.glob("*.instance"))
        except OSError:
            continue
        for entry in entries:
            try:
                rec = store._read(entry)
                if rec.get("service") not in _SACRED_DAEMON_SERVICES:
                    continue
                if rec.get("state") not in {"bound", "running"}:
                    continue
                pid = int(rec.get("pid") or 0)
                birth = rec.get("birth") or ""
                if pid > 0 and birth and identity_state(pid, birth) == "matching":
                    sacred.add(pid)
            except Exception:
                continue
    return sacred


def terminate_processes_under(
    root: str, *, exclude_pids: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Terminate every non-sacred process whose cwd is at or under ``root``.

    Returns the list of ``{"pid", "name", "killed": bool}`` that were targeted.
    Sacred processes (``copilot``, ``session-host``, ``sshd``, and registered
    interpreter-backed ``agent-bridge-session-host`` instances) are never signaled.
    Only explicit process-owner teardown may use this API. Preservation-oriented
    finalize and cleanup inspect holders and defer instead.
    """
    targets = processes_with_cwd_under(root, exclude_pids=exclude_pids)
    if not targets:
        return []

    killer: Callable[[int], bool]
    if platform.system() == "Windows":
        try:
            k32 = _win_kernel32()
        except OSError:
            return [{**t, "killed": False} for t in targets]

        def _kill_win(pid: int) -> bool:
            return _terminate_windows(k32, pid)

        killer = _kill_win
    else:
        killer = _terminate_posix

    sacred_pids = _registered_sacred_daemon_pids()
    results: list[dict[str, Any]] = []
    for t in targets:
        if _is_sacred_process_name(t.get("name")) or int(t["pid"]) in sacred_pids:
            results.append({**t, "killed": False, "sacred_skipped": True})
            continue
        ok = False
        try:
            ok = killer(t["pid"])
        except OSError:
            ok = False
        try:
            from . import reap_audit
            reap_audit.record("cwd-proc", t["pid"],
                              reason="terminate_processes_under", killed=ok,
                              root=root, name=t.get("name"))
        except Exception:
            pass
        results.append({**t, "killed": ok})
    return results


def processes_with_executable_under(
    root: str, *, exclude: str | None = None, exclude_pids: set[int] | None = None,
    protect_ancestors: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Find processes whose resolved **executable** path is at or under
    ``root`` -- unlike :func:`processes_with_cwd_under`, which matches a
    process's *current working directory*, this matches the interpreter/binary
    image it was launched from (e.g. a ``versions/<v>/Scripts/python.exe``
    runtime slot). ``exclude``, when given, is itself a path prefix to skip
    (typically the CURRENT runtime slot nested under the same ``versions/``
    root) so a caller can find only *other*, non-current instances.

    Returns ``{"pid": int, "name": str, "executable": str}`` dicts.
    """
    excluded_pids = {os.getpid()}
    if exclude_pids:
        excluded_pids |= exclude_pids
    hits: list[dict[str, Any]] = []

    def _candidates() -> Iterator[tuple[int, str]]:
        if platform.system() == "Windows":
            try:
                k32 = _win_kernel32()
            except OSError:
                return
            for pid in _win_enum_pids():
                if pid in excluded_pids:
                    continue
                try:
                    _cwd, name = _win_read_cwd(k32, pid)
                except OSError:
                    name = ""
                yield pid, name
        else:
            for pid, _cwd, name in _iter_processes_posix():
                if pid in excluded_pids:
                    continue
                yield pid, name

    for pid, name in _candidates():
        try:
            exe = process_executable_path(pid)
        except OSError:
            continue
        if not exe or not _is_under(exe, root):
            continue
        if exclude and _is_under(exe, exclude):
            continue
        if protect_ancestors and is_descendant_of(pid, protect_ancestors):
            age = process_age_seconds(pid)
            # Protection only shields a candidate PROVEN to be recent: a
            # genuinely wedged descendant of an otherwise-live launcher (the
            # original #4268 case -- surviving for hours) must remain
            # reapable, or this exclusion would defeat the sweep's whole
            # purpose for that class of process. An unmeasurable age fails
            # CLOSED (no protection) -- protection is the exception path, so
            # failing to prove "still fresh" must not grant it.
            if age is not None and age <= _PROTECT_ANCESTOR_GRACE_SECONDS:
                continue
        hits.append({"pid": pid, "name": name, "executable": exe})
    return hits


def terminate_processes_under_executable(
    root: str, *, exclude: str | None = None, exclude_pids: set[int] | None = None,
    protect_ancestors: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Terminate every process whose resolved executable is at or under
    ``root`` (excluding ``exclude``, typically the current runtime slot).

    Returns the list of ``{"pid", "name", "executable", "killed": bool}`` that
    were targeted.
    """
    targets = processes_with_executable_under(
        root, exclude=exclude, exclude_pids=exclude_pids,
        protect_ancestors=protect_ancestors,
    )
    if not targets:
        return []

    killer: Callable[[int], bool]
    if platform.system() == "Windows":
        try:
            k32 = _win_kernel32()
        except OSError:
            return [{**t, "killed": False} for t in targets]

        def _kill_win_exe(pid: int) -> bool:
            return _terminate_windows(k32, pid)

        killer = _kill_win_exe
    else:
        killer = _terminate_posix

    results: list[dict[str, Any]] = []
    for t in targets:
        ok = False
        try:
            ok = killer(t["pid"])
        except OSError:
            ok = False
        try:
            from . import reap_audit
            reap_audit.record("stale-runtime-exe", t["pid"],
                              reason="terminate_processes_under_executable",
                              killed=ok, root=root, name=t.get("name"))
        except Exception:
            pass
        results.append({**t, "killed": ok})
    return results
