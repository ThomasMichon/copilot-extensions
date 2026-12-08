"""Read-only process census for the footprint migration drain.

The migration never signals a process it finds: a command-line or executable
match under a state root is evidence that something may still write there, not
proof of ownership. Callers stop before copying while any holder remains.
"""

from __future__ import annotations

import ctypes as c
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    parent: int | None
    exe: str | None
    cmdline: str | None


Enumerator = Callable[[], list[ProcessInfo]]


def _windows_snapshot() -> dict[int, int]:
    from ctypes import wintypes as w

    from .windows_daemon_observation import _close, _native, _ProcessEntry

    native = _native()
    kernel = native.k
    kernel.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
    kernel.Process32FirstW.argtypes = [w.HANDLE, c.POINTER(_ProcessEntry)]
    kernel.Process32FirstW.restype = w.BOOL
    kernel.Process32NextW.argtypes = [w.HANDLE, c.POINTER(_ProcessEntry)]
    kernel.Process32NextW.restype = w.BOOL
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == c.c_void_p(-1).value:
        raise OSError("Native process census failed")
    try:
        entry = _ProcessEntry()
        entry.size = c.sizeof(entry)
        if not kernel.Process32FirstW(snapshot, c.byref(entry)):
            raise OSError("Native process census could not read its first entry")
        parents = {int(entry.pid): int(entry.parent)}
        while kernel.Process32NextW(snapshot, c.byref(entry)):
            parents[int(entry.pid)] = int(entry.parent)
        return parents
    finally:
        _close(native, snapshot)


def _windows_image(pid: int) -> str | None:
    from ctypes import wintypes as w

    from .windows_daemon_observation import _process

    try:
        with _process(pid) as (native, handle):
            query = native.k.QueryFullProcessImageNameW
            query.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD)]
            query.restype = w.BOOL
            size = w.DWORD(32768)
            buffer = c.create_unicode_buffer(size.value)
            if not query(handle, 0, buffer, c.byref(size)):
                return None
            return buffer.value or None
    except OSError:
        return None


def _windows_processes() -> list[ProcessInfo]:
    from .windows_daemon_observation import process_command_line

    result = []
    for pid, parent in _windows_snapshot().items():
        if pid in (0, 4):
            continue
        try:
            command: str | None = process_command_line(pid)
        except OSError:
            command = None
        result.append(ProcessInfo(pid, parent, _windows_image(pid), command))
    return result


def _linux_processes() -> list[ProcessInfo]:
    result = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            parent = int(stat_text[stat_text.rindex(")") + 2:].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        try:
            exe: str | None = os.readlink(entry / "exe")
        except OSError:
            exe = None
        try:
            raw = (entry / "cmdline").read_bytes()
            command: str | None = raw.replace(b"\0", b" ").decode("utf-8", "replace").strip() or None
        except OSError:
            command = None
        result.append(ProcessInfo(pid, parent, exe, command))
    return result


def _ps_processes() -> list[ProcessInfo]:
    completed = subprocess.run(
        ["ps", "-axww", "-o", "pid=,ppid=,command="],
        capture_output=True, text=True, check=True, timeout=30,
    )
    result = []
    for line in completed.stdout.splitlines():
        fields = line.split(None, 2)
        if len(fields) < 2 or not fields[0].isdigit() or not fields[1].isdigit():
            continue
        command = fields[2] if len(fields) > 2 else None
        result.append(ProcessInfo(int(fields[0]), int(fields[1]), None, command))
    return result


def enumerate_processes() -> list[ProcessInfo]:
    """Every observable process with its parent, image path and command line."""
    if os.name == "nt":
        return _windows_processes()
    if sys.platform.startswith("linux") and Path("/proc/self/stat").exists():
        return _linux_processes()
    return _ps_processes()


def _normalize(text: str) -> str:
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    return text.replace("\\", "/").casefold() if os.name == "nt" else text


def _root_pattern(root: Path) -> re.Pattern[str]:
    text = _normalize(str(root)).rstrip("/")
    # A root must end at a path boundary: ~/.agent-index is not ~/.agent-index-service.
    return re.compile(re.escape(text) + r"(?=$|[/\"'\s;,:=])")


def _under(value: str | None, patterns: Iterable[re.Pattern[str]]) -> bool:
    if not value:
        return False
    text = _normalize(value)
    return any(pattern.search(text) for pattern in patterns)


def _family(processes: list[ProcessInfo], pid: int) -> tuple[set[int], set[int]]:
    parents = {process.pid: process.parent for process in processes}
    ancestors: set[int] = set()
    current = parents.get(pid)
    while current and current not in ancestors and current != pid:
        ancestors.add(current)
        current = parents.get(current)
    descendants = {pid}
    changed = True
    while changed:
        changed = False
        for process in processes:
            if process.parent in descendants and process.pid not in descendants:
                descendants.add(process.pid)
                changed = True
    return ancestors, descendants


@dataclass(frozen=True)
class Census:
    holders: tuple[ProcessInfo, ...]
    excluded: tuple[tuple[str, ProcessInfo], ...]

    def report(self) -> dict[str, object]:
        return {
            "holders": [asdict(process) for process in self.holders],
            "excluded": [{"reason": reason, **asdict(process)} for reason, process in self.excluded],
        }


def census(
    roots: Iterable[Path], *, protected: Iterable[Path] = (), session_hosts: Iterable[Path] = (),
    manager_daemon_roots: Iterable[Path] = (), enumerator: Enumerator = enumerate_processes,
    self_pid: int | None = None,
) -> Census:
    """Processes whose image or command line is under ``roots``.

    This process, its descendants and its ancestors (the hosting session) are
    excluded, as are protected SSH carriers, terminal-multiplexer session hosts
    (they host sessions and write no migrated state) and the Manager's own mux
    daemon, which the switch step retires. Each exclusion is reported.
    """
    from .mux_daemon_cutover import _is_mux_daemon_cmdline

    patterns = [_root_pattern(root) for root in roots]
    carrier = [_root_pattern(root) for root in protected]
    hosts = [_root_pattern(root) for root in session_hosts]
    managers = [_root_pattern(root) for root in manager_daemon_roots]
    processes = enumerator()
    me = os.getpid() if self_pid is None else self_pid
    ancestors, descendants = _family(processes, me)
    holders: list[ProcessInfo] = []
    excluded: list[tuple[str, ProcessInfo]] = []
    for process in processes:
        if not (_under(process.exe, patterns) or _under(process.cmdline, patterns)):
            continue
        if process.pid in descendants:
            reason = "migration"
        elif process.pid in ancestors:
            reason = "hosting-session"
        elif _under(process.exe, carrier) or _under(process.cmdline, carrier):
            reason = "protected-ssh-carrier"
        elif _under(process.exe, hosts):
            reason = "session-host"
        elif _is_mux_daemon_cmdline(process.cmdline or "") and (
            _under(process.exe, managers) or _under(process.cmdline, managers)
        ):
            reason = "manager-daemon"
        else:
            holders.append(process)
            continue
        excluded.append((reason, process))
    return Census(tuple(holders), tuple(excluded))


def drain(
    roots: Iterable[Path], *, timeout: float, protected: Iterable[Path] = (),
    session_hosts: Iterable[Path] = (), manager_daemon_roots: Iterable[Path] = (),
    enumerator: Enumerator = enumerate_processes, interval: float = 0.5,
    sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
) -> Census:
    """Wait up to ``timeout`` seconds for every holder of ``roots`` to exit."""
    roots, protected = tuple(roots), tuple(protected)
    session_hosts, manager_daemon_roots = tuple(session_hosts), tuple(manager_daemon_roots)
    deadline = monotonic() + max(0.0, timeout)
    while True:
        result = census(
            roots, protected=protected, session_hosts=session_hosts,
            manager_daemon_roots=manager_daemon_roots, enumerator=enumerator,
        )
        if not result.holders or monotonic() >= deadline:
            return result
        sleep(min(interval, max(0.0, deadline - monotonic())))
