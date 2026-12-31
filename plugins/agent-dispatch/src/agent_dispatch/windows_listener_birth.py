"""Read a Windows listener's birth identity without acquiring process control."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Any


_native: Any = ctypes


class _UnicodeString(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.USHORT),
        ("maximum_length", wintypes.USHORT),
        ("buffer", ctypes.c_void_p),
    ]


class _SystemProcessInformation(ctypes.Structure):
    _fields_ = [
        ("next_offset", wintypes.ULONG), ("threads", wintypes.ULONG),
        ("working_set", ctypes.c_longlong), ("faults", wintypes.ULONG),
        ("thread_watermark", wintypes.ULONG), ("cycles", ctypes.c_ulonglong),
        ("created", ctypes.c_longlong), ("user_time", ctypes.c_longlong),
        ("kernel_time", ctypes.c_longlong), ("image", _UnicodeString),
        ("base_priority", wintypes.LONG), ("pid", ctypes.c_void_p),
    ]


def _snapshot_birth(pid: int) -> str | None:
    query = _native.WinDLL("ntdll").NtQuerySystemInformation
    query.argtypes = [
        ctypes.c_int, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG),
    ]
    query.restype = wintypes.LONG
    size, limit = 1 << 20, 1 << 24
    header = ctypes.sizeof(_SystemProcessInformation)
    while size <= limit:
        buffer = ctypes.create_string_buffer(size)
        used = wintypes.ULONG()
        status = query(5, buffer, size, ctypes.byref(used))  # SystemProcessInformation
        if status == 0:
            if not header <= used.value <= size:
                return None
            break
        if status & 0xFFFFFFFF != 0xC0000004:
            return None
        size = max(size * 2, used.value)
    else:
        return None
    offset = 0
    while offset + header <= used.value:
        entry = _SystemProcessInformation.from_buffer(buffer, offset)
        step = entry.next_offset
        if step and (step < header or offset + step + header > used.value):
            return None
        if entry.pid == pid:
            return str(entry.created) if entry.created > 0 else None
        if not step:
            break
        offset += step
    return None


def restricted_listener_birth(pid: int) -> str | None:
    """Use a bounded kernel snapshot only when querying this PID is denied."""
    kernel = _native.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)
    if handle:
        kernel.CloseHandle(handle)
        return None
    if _native.get_last_error() != 5:
        return None
    return _snapshot_birth(pid)
