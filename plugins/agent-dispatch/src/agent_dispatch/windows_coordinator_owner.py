"""Windows token admission for an installation's selected coordinator."""

from __future__ import annotations

import ctypes
from pathlib import Path
from typing import Any

from .cutover_process import is_windows

_QUERY_LIMITED = 0x1000
_CONTROL_ACCESS = _QUERY_LIMITED | 0x00100000 | 0x0001
_ACCESS_DENIED = 5
_INVALID_PARAMETER = 87
_STILL_ACTIVE = 259


class CoordinatorTokenContextError(RuntimeError):
    """The selected coordinator cannot be managed in this token context."""


def _token(process: Any, kernel: Any, advapi: Any) -> tuple[bytes, bool]:
    from ctypes import wintypes

    token = wintypes.HANDLE()
    win: Any = ctypes
    if not advapi.OpenProcessToken(process, 0x0008, ctypes.byref(token)):
        raise win.WinError(win.get_last_error())
    try:
        size = wintypes.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        if not size.value:
            raise win.WinError(win.get_last_error())
        user = ctypes.create_string_buffer(size.value)
        if not advapi.GetTokenInformation(token, 1, user, size.value, ctypes.byref(size)):
            raise win.WinError(win.get_last_error())
        sid = ctypes.cast(user, ctypes.POINTER(ctypes.c_void_p)).contents.value
        if not sid or not (length := advapi.GetLengthSid(sid)):
            raise OSError("TokenUser SID is unavailable")
        elevated = wintypes.DWORD()
        if not advapi.GetTokenInformation(
            token, 20, ctypes.byref(elevated), ctypes.sizeof(elevated), ctypes.byref(size),
        ):
            raise win.WinError(win.get_last_error())
        return ctypes.string_at(sid, length), bool(elevated.value)
    finally:
        kernel.CloseHandle(token)


def _kernel() -> tuple[Any, Any]:
    from ctypes import wintypes

    win: Any = ctypes
    kernel = win.WinDLL("kernel32", use_last_error=True)
    advapi = win.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
    kernel.GetProcessTimes.restype = wintypes.BOOL
    advapi.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi.OpenProcessToken.restype = wintypes.BOOL
    advapi.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.GetTokenInformation.restype = wintypes.BOOL
    advapi.GetLengthSid.argtypes = [ctypes.c_void_p]
    advapi.GetLengthSid.restype = wintypes.DWORD
    return kernel, advapi


def _birth(kernel: Any, process: Any) -> str:
    from ctypes import wintypes

    win: Any = ctypes
    creation, exit_time, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
    if not kernel.GetProcessTimes(
        process, ctypes.byref(creation), ctypes.byref(exit_time),
        ctypes.byref(kernel_time), ctypes.byref(user_time),
    ):
        raise win.WinError(win.get_last_error())
    return str((creation.dwHighDateTime << 32) | creation.dwLowDateTime)


def _recorded_owner_gone(kernel: Any, pid: int, expected_birth: str) -> bool:
    from ctypes import wintypes

    win: Any = ctypes
    process = kernel.OpenProcess(_QUERY_LIMITED, False, pid)
    if not process:
        return bool(win.get_last_error() == _INVALID_PARAMETER)
    try:
        if _birth(kernel, process) != expected_birth:
            return True
        code = wintypes.DWORD()
        return bool(kernel.GetExitCodeProcess(process, ctypes.byref(code)) and code.value != _STILL_ACTIVE)
    finally:
        kernel.CloseHandle(process)


def _same_process_token(pid: int, expected_birth: str) -> bool | None:
    """Return None only for a positively absent, exited or replaced identity."""
    win: Any = ctypes
    kernel, advapi = _kernel()
    process = kernel.OpenProcess(_CONTROL_ACCESS, False, pid)
    if not process:
        error = win.get_last_error()
        if error == _INVALID_PARAMETER:
            return None
        # A query-only handle can disprove a recorded identity, never admit
        # control over a live matching one.
        if error == _ACCESS_DENIED and _recorded_owner_gone(kernel, pid, expected_birth):
            return None
        raise win.WinError(error)
    try:
        if _birth(kernel, process) != expected_birth:
            return None
        wait = kernel.WaitForSingleObject(process, 0)
        if wait == 0:
            return None
        if wait != 258:
            raise win.WinError(win.get_last_error())
        return _token(process, kernel, advapi) == _token(kernel.GetCurrentProcess(), kernel, advapi)
    finally:
        kernel.CloseHandle(process)


def require_same_owner(pid: int | None, birth: str | None, *, successor: bool = False) -> None:
    if not is_windows():
        return
    reason = "recorded birth identity is unavailable"
    if type(pid) is int and 0 < pid <= 0xFFFFFFFF and birth:
        try:
            same = _same_process_token(pid, birth)
        except OSError:
            reason = "process control or token inspection was denied or unavailable"
        else:
            if same is True or (same is None and not successor):
                return
            reason = "user or elevation differs" if same is False else "process identity changed"
    target = "replacement" if successor else "recorded owner"
    raise CoordinatorTokenContextError(
        f"Windows coordinator token-context refusal ({target}: {reason}); "
        "use the installation's existing update owner with the same Windows user "
        "and elevation context, rather than retrying from a different token"
    )


def require_routed_owner(routing_root: Path) -> dict[str, Any] | None:
    if not is_windows():
        return None
    from zdd import routing

    table = routing.read_table(routing_root, strict=True) or {}
    raw = table.get("active")
    if raw is not None:
        owner = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
        require_same_owner(owner.pid if owner else 0, owner.process_start_time if owner else None)
    return table
