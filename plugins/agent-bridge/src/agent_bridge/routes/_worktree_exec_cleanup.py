"""Windows-safe owned process spawn and identity-bound tree cleanup for worktree routes."""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Any

log = logging.getLogger(__name__)
_NT_SYSTEM_PROCESS_INFO = 5
_NT_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
_NT_INITIAL_BUF_SIZE = 1 << 20
_NT_MAX_BUF_SIZE = 1 << 26


async def spawn_exec_process(
    cmd: list[str],
) -> tuple[asyncio.subprocess.Process, Any]:
    """Spawn *cmd* inside a Windows kill-on-close Job Object (plain exec on POSIX)."""
    from agent_procutil import no_window_kwargs, spawn_in_kill_on_close_job

    return await spawn_in_kill_on_close_job(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
        **no_window_kwargs(),
    )


def _windows_process_census() -> dict[int, tuple[int, str]]:
    """Atomically snapshot ``{pid: (ppid, creation_filetime)}`` via ``NtQuerySystemInformation``.

    Capturing parent links and creation FILETIME together in one kernel snapshot
    eliminates any TOCTOU PID-reuse window between enumeration and identity lookup.
    """
    if sys.platform != "win32":
        return {}
    import ctypes
    from ctypes import wintypes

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

    windll = getattr(ctypes, "WinDLL", None)
    if windll is None:
        return {}
    query = windll("ntdll", use_last_error=True).NtQuerySystemInformation
    query.argtypes = [
        ctypes.c_int, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG),
    ]
    query.restype = ctypes.c_long

    size = _NT_INITIAL_BUF_SIZE
    while True:
        buf = ctypes.create_string_buffer(size)
        needed = wintypes.ULONG()
        status = int(query(_NT_SYSTEM_PROCESS_INFO, buf, size, ctypes.byref(needed)))
        if status == 0:
            break
        if (status & 0xFFFFFFFF) != _NT_STATUS_INFO_LENGTH_MISMATCH or size >= _NT_MAX_BUF_SIZE:
            return {}
        size = max(size * 2, int(needed.value) + 65536)

    struct_size = ctypes.sizeof(_SystemProcessInfo)
    table: dict[int, tuple[int, str]] = {}
    offset = 0
    while offset + struct_size <= size:
        entry = _SystemProcessInfo.from_buffer(buf, offset)
        pid = int(entry.pid or 0)
        ppid = int(entry.ppid or 0)
        created = int(entry.created or 0)
        if pid > 0 and created > 0:
            table[pid] = (ppid, str(created))
        if not entry.next:
            break
        offset += int(entry.next)
    return table


def collect_verified_descendants(
    root_pid: int,
    census: dict[int, tuple[int, str]],
) -> list[tuple[int, str]]:
    """Return ``(pid, snapshot_birth)`` descendants in leaf-first order from *census*.

    Only follows ``parent -> child`` edges present in the same atomic snapshot
    where both endpoints have numeric birth tokens and
    ``int(child_birth) >= int(parent_birth)``, rejecting older unrelated
    processes whose original parent PID was recycled.
    """
    root_entry = census.get(root_pid)
    if root_entry is None or not root_entry[1].isdigit():
        return []
    children: dict[int, list[tuple[int, str]]] = {}
    for pid, (ppid, birth) in census.items():
        if pid != root_pid and birth.isdigit():
            children.setdefault(ppid, []).append((pid, birth))

    ordered: list[tuple[int, str]] = []
    seen: set[int] = {root_pid}

    def _walk(parent_pid: int, parent_birth_int: int) -> None:
        for child_pid, child_birth in children.get(parent_pid, ()):
            if child_pid in seen:
                continue
            child_birth_int = int(child_birth)
            if child_birth_int < parent_birth_int:
                continue
            seen.add(child_pid)
            _walk(child_pid, child_birth_int)
            ordered.append((child_pid, child_birth))

    _walk(root_pid, int(root_entry[1]))
    return ordered


def kill_windows_process_tree(root_pid: int) -> None:
    """Terminate verified Windows descendants of *root_pid* leaf-first. Never raises."""
    if sys.platform != "win32" or root_pid <= 0:
        return
    try:
        from zdd.diagnostics import terminate_pid_if_identity

        census = _windows_process_census()
        if not census:
            return
        for desc_pid, snapshot_birth in collect_verified_descendants(root_pid, census):
            terminate_pid_if_identity(desc_pid, snapshot_birth)
    except Exception:
        log.debug("Windows process-tree cleanup failed for pid %s", root_pid, exc_info=True)
