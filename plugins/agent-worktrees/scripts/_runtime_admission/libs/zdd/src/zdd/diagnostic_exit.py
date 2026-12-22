"""Deadline-bounded exit evidence from the same native termination handle."""

from __future__ import annotations

import ctypes
import logging
import math
import select
import time
from typing import Any, cast

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
SYNCHRONIZE = 0x00100000
STILL_ACTIVE = 259
ERROR_ACCESS_DENIED = 5

log = logging.getLogger("zdd")


def validate_timeout(timeout: float | None) -> None:
    if timeout is not None and (
        type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 <= timeout <= 30
    ):
        log.error("Native exit timeout must be finite and between zero and 30 seconds")
        raise ValueError("exit_timeout must be finite and between zero and 30 seconds")


def wait_posix(fd: int, timeout: float) -> bool:
    poller = getattr(select, "poll")()
    pollin = getattr(select, "POLLIN")
    poller.register(fd, pollin)
    events = poller.poll(int(timeout * 1000))
    if any(flags & (getattr(select, "POLLERR") | getattr(select, "POLLNVAL")) for _, flags in events):
        raise OSError("native process exit wait failed")
    return any(flags & (pollin | getattr(select, "POLLHUP")) for _, flags in events)


def _windows_last_error() -> int:
    return int(getattr(ctypes, "get_last_error")())


def _windows_error(code: int) -> OSError:
    return cast(OSError, getattr(ctypes, "WinError")(code))


def wait_windows(kernel32: Any, handle: Any, timeout: float) -> bool:
    from ctypes import wintypes

    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    result = int(kernel32.WaitForSingleObject(handle, int(timeout * 1000)))
    if result not in (0, 0x102):
        raise OSError("native process exit wait failed")
    return result == 0


def wait_windows_query(kernel32: Any, handle: Any, timeout: float) -> bool:
    """Observe exit on a handle that lacks SYNCHRONIZE access."""
    from ctypes import wintypes

    deadline = time.monotonic() + timeout
    filetime_ptr = ctypes.POINTER(wintypes.FILETIME)
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [filetime_ptr] * 4
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    creation, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
    exit_code = wintypes.DWORD()
    while True:
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            raise _windows_error(_windows_last_error())
        if not kernel32.GetProcessTimes(
            handle, ctypes.byref(creation), ctypes.byref(exited),
            ctypes.byref(kernel), ctypes.byref(user),
        ):
            raise _windows_error(_windows_last_error())
        # A process can actually exit with code STILL_ACTIVE.
        if exited.dwHighDateTime or exited.dwLowDateTime or exit_code.value != STILL_ACTIVE:
            return True
        remaining = deadline - time.monotonic()
        if timeout <= 0 or remaining <= 0:
            return False
        time.sleep(min(0.05, remaining))


def pid_alive_windows(pid: int) -> bool:
    from ctypes import wintypes

    try:
        kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
        wait = wait_windows
        if not handle:
            error = _windows_last_error()
            if error == ERROR_ACCESS_DENIED:
                handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                wait = wait_windows_query
                if not handle:
                    error = _windows_last_error()
            if not handle:
                return error != 87  # ERROR_INVALID_PARAMETER proves no such PID.
        try:
            return not wait(kernel32, handle, 0)
        finally:
            kernel32.CloseHandle(handle)
    except (OSError, ctypes.ArgumentError):
        return True
