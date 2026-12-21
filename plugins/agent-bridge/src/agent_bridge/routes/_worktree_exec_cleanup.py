"""Windows-safe owned process spawn and identity-bound tree cleanup for worktree routes."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)
_TH32CS_SNAPPROCESS = 0x00000002


async def spawn_exec_process(
    cmd: list[str],
) -> tuple[asyncio.subprocess.Process, Any]:
    """Spawn *cmd* inside a Windows kill-on-close Job Object when on Windows."""
    if sys.platform == "win32":
        from agent_procutil import no_window_kwargs, spawn_in_kill_on_close_job

        return await spawn_in_kill_on_close_job(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            **no_window_kwargs(),
        )
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    return proc, None


def _windows_ppid_snapshot() -> dict[int, int]:
    """Snapshot ``{pid: ppid}`` via Win32 ``CreateToolhelp32Snapshot`` (no subprocesses)."""
    if sys.platform != "win32":
        return {}
    import ctypes
    from ctypes import wintypes

    class _ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    windll = getattr(ctypes, "WinDLL", None)
    if windll is None:
        return {}
    k32 = windll("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    snap = int(k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0) or 0)
    invalid = ctypes.c_void_p(-1).value
    if not snap or snap == invalid:
        return {}
    result: dict[int, int] = {}
    try:
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
        ok = bool(k32.Process32FirstW(snap, ctypes.byref(entry)))
        while ok:
            result[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            ok = bool(k32.Process32NextW(snap, ctypes.byref(entry)))
    finally:
        k32.CloseHandle(snap)
    return result


def collect_verified_descendants(
    root_pid: int,
    ppid_map: dict[int, int],
    get_start_time: Callable[[int], str | None],
) -> list[tuple[int, str]]:
    """Return ``(pid, start_time)`` descendants in leaf-first order with birth proof.

    Only follows ``parent -> child`` edges where both endpoints have numeric
    start tokens and ``int(child_start) >= int(parent_start)``, rejecting
    older unrelated processes whose original parent PID was recycled.
    """
    root_birth = get_start_time(root_pid)
    if not root_birth or not root_birth.isdigit():
        return []
    children: dict[int, list[int]] = {}
    for pid, ppid in ppid_map.items():
        if pid != root_pid:
            children.setdefault(ppid, []).append(pid)

    ordered: list[tuple[int, str]] = []
    seen: set[int] = {root_pid}

    def _walk(parent_pid: int, parent_birth_int: int) -> None:
        for child_pid in children.get(parent_pid, ()):
            if child_pid in seen:
                continue
            child_birth = get_start_time(child_pid)
            if not child_birth or not child_birth.isdigit():
                continue
            child_birth_int = int(child_birth)
            if child_birth_int < parent_birth_int:
                continue
            seen.add(child_pid)
            _walk(child_pid, child_birth_int)
            ordered.append((child_pid, child_birth))

    _walk(root_pid, int(root_birth))
    return ordered


def kill_windows_process_tree(root_pid: int) -> None:
    """Terminate verified Windows descendants of *root_pid* leaf-first. Never raises."""
    if sys.platform != "win32" or root_pid <= 0:
        return
    try:
        from zdd.diagnostics import process_start_time, terminate_pid_if_identity

        ppid_map = _windows_ppid_snapshot()
        if not ppid_map:
            return
        for desc_pid, desc_birth in collect_verified_descendants(
            root_pid, ppid_map, process_start_time,
        ):
            terminate_pid_if_identity(desc_pid, desc_birth)
    except Exception:
        log.debug("Windows process-tree cleanup failed for pid %s", root_pid, exc_info=True)
