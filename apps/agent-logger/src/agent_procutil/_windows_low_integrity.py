"""Pure-ctypes Windows restricted low-integrity spawn with atomic Job custody.

Creates a privilege-reduced, Low Mandatory Level (``S-1-16-4096``) duplicate of
the caller's primary token without ``SANDBOX_INERT``, verifies user/session/
logon/elevation identity preservation before and after ``CreateProcessAsUserW``,
attaches the child atomically to a non-breakaway ``KILL_ON_JOB_CLOSE`` Job, and
exposes an ``asyncio.subprocess.Process``-compatible async pipe interface.
"""

from __future__ import annotations

import asyncio
import ctypes
import os
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from ctypes import wintypes
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, cast

from . import JobHandle, _build_job_extended_limit_info, _configure_job_api, _job_scopes
from ._windows_caller_owned import _environment_block, _ProcessInfo, _StartupInfoEx
from ._windows_low_integrity_io import AsyncLowIntegrityProcess

_CTYPES: Any = ctypes
_OS: Any = os

LOW_INTEGRITY_SID = "S-1-16-4096"
LOW_INTEGRITY_RID = 0x1000
_SYSTEM_SID = "S-1-5-18"
_STD_HANDLES = (0xFFFFFFF6, 0xFFFFFFF5, 0xFFFFFFF4)
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_DUPLICATE_SAME_ACCESS = 0x00000002
_ERROR_INVALID_HANDLE = 6

_TOKEN_ASSIGN_PRIMARY = 0x0001
_TOKEN_DUPLICATE = 0x0002
_TOKEN_QUERY = 0x0008
_TOKEN_ADJUST_DEFAULT = 0x0080
_TOKEN_LOW_INTEGRITY_ACCESS = (
    _TOKEN_DUPLICATE | _TOKEN_QUERY | _TOKEN_ASSIGN_PRIMARY | _TOKEN_ADJUST_DEFAULT
)

_TOKEN_USER = 1
_TOKEN_STATISTICS = 10
_TOKEN_SESSION_ID = 12
_TOKEN_ELEVATION = 20
_TOKEN_INTEGRITY_LEVEL = 25

_DISABLE_MAX_PRIVILEGE = 0x0001
_SE_GROUP_INTEGRITY = 0x00000020
_ERROR_INSUFFICIENT_BUFFER = 122
_ERROR_ALREADY_EXISTS = 183
_STILL_ACTIVE = 259

_CREATE_SUSPENDED = 0x00000004
_DETACHED_PROCESS = 0x00000008
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_CREATE_NO_WINDOW = 0x08000000
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_STARTF_USESTDHANDLES = 0x00000100
_STARTF_USESHOWWINDOW = 0x00000001
_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
_PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x0002000D
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_INFINITE = 0xFFFFFFFF


class _Luid(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("Sid", wintypes.LPVOID), ("Attributes", wintypes.DWORD)]


class _TokenUser(ctypes.Structure):
    _fields_ = [("User", _SidAndAttributes)]


class _TokenMandatoryLabel(ctypes.Structure):
    _fields_ = [("Label", _SidAndAttributes)]


class _TokenElevation(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


class _TokenStatistics(ctypes.Structure):
    _fields_ = [
        ("TokenId", _Luid),
        ("AuthenticationId", _Luid),
        ("ExpirationTime", ctypes.c_int64),
        ("TokenType", wintypes.DWORD),
        ("ImpersonationLevel", wintypes.DWORD),
        ("DynamicCharged", wintypes.DWORD),
        ("DynamicAvailable", wintypes.DWORD),
        ("GroupCount", wintypes.DWORD),
        ("PrivilegeCount", wintypes.DWORD),
        ("ModifiedId", _Luid),
    ]


@dataclass(frozen=True)
class TokenIdentity:
    """Identity facts that must remain invariant across token restriction."""

    user_sid: str
    session_id: int
    authentication_id: tuple[int, int]
    elevated: bool


def _win_error(code: int | None = None) -> OSError:
    last = _CTYPES.get_last_error() if code is None else code
    return cast(OSError, _CTYPES.WinError(last))


@lru_cache(maxsize=1)
def _win32() -> tuple[Any, Any]:
    if sys.platform != "win32":
        raise NotImplementedError("low_integrity spawn is only supported on Windows")
    kernel = _CTYPES.WinDLL("kernel32", use_last_error=True)
    advapi = _CTYPES.WinDLL("advapi32", use_last_error=True)
    _configure_job_api(kernel)
    kernel_sigs: dict[str, tuple[list[Any], Any]] = {
        "GetCurrentProcess": ([], wintypes.HANDLE),
        "GetStdHandle": ([wintypes.DWORD], wintypes.HANDLE),
        "DuplicateHandle": (
            [
                wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
                ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
            ],
            wintypes.BOOL,
        ),
        "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        "LocalFree": ([wintypes.LPVOID], wintypes.LPVOID),
        "InitializeProcThreadAttributeList": (
            [wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)],
            wintypes.BOOL,
        ),
        "UpdateProcThreadAttribute": (
            [
                wintypes.LPVOID, wintypes.DWORD, ctypes.c_size_t, wintypes.LPVOID,
                ctypes.c_size_t, wintypes.LPVOID, wintypes.LPVOID,
            ],
            wintypes.BOOL,
        ),
        "DeleteProcThreadAttributeList": ([wintypes.LPVOID], None),
        "IsProcessInJob": (
            [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)],
            wintypes.BOOL,
        ),
        "ResumeThread": ([wintypes.HANDLE], wintypes.DWORD),
        "WaitForSingleObject": ([wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
        "GetExitCodeProcess": (
            [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL,
        ),
        "TerminateProcess": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
    }
    advapi_sigs: dict[str, tuple[list[Any], Any]] = {
        "OpenProcessToken": (
            [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)],
            wintypes.BOOL,
        ),
        "GetTokenInformation": (
            [
                wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
            ],
            wintypes.BOOL,
        ),
        "SetTokenInformation": (
            [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD],
            wintypes.BOOL,
        ),
        "CreateRestrictedToken": (
            [
                wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID,
                ctypes.POINTER(wintypes.HANDLE),
            ],
            wintypes.BOOL,
        ),
        "ConvertStringSidToSidW": (
            [wintypes.LPCWSTR, ctypes.POINTER(wintypes.LPVOID)], wintypes.BOOL,
        ),
        "ConvertSidToStringSidW": (
            [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)], wintypes.BOOL,
        ),
        "GetSidSubAuthorityCount": ([wintypes.LPVOID], ctypes.POINTER(ctypes.c_ubyte)),
        "GetSidSubAuthority": (
            [wintypes.LPVOID, wintypes.DWORD], ctypes.POINTER(wintypes.DWORD),
        ),
        "GetLengthSid": ([wintypes.LPVOID], wintypes.DWORD),
        "CreateProcessAsUserW": (
            [
                wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.LPVOID,
                wintypes.LPVOID, wintypes.BOOL, wintypes.DWORD, wintypes.LPVOID,
                wintypes.LPCWSTR, ctypes.POINTER(_StartupInfoEx),
                ctypes.POINTER(_ProcessInfo),
            ],
            wintypes.BOOL,
        ),
    }
    for dll, sigs in ((kernel, kernel_sigs), (advapi, advapi_sigs)):
        for name, (argtypes, restype) in sigs.items():
            func = getattr(dll, name)
            func.argtypes = argtypes
            func.restype = restype
    return kernel, advapi


def _get_token_buffer(advapi: Any, token: Any, info_class: int) -> ctypes.Array[ctypes.c_char]:
    needed = wintypes.DWORD()
    if advapi.GetTokenInformation(token, info_class, None, 0, ctypes.byref(needed)):
        raise OSError("GetTokenInformation unexpectedly succeeded with zero-length buffer")
    error = _CTYPES.get_last_error()
    if error != _ERROR_INSUFFICIENT_BUFFER or not needed.value:
        raise _win_error(error)
    buf = ctypes.create_string_buffer(needed.value)
    if not advapi.GetTokenInformation(token, info_class, buf, needed.value, ctypes.byref(needed)):
        raise _win_error()
    return buf


def _sid_to_string(kernel: Any, advapi: Any, sid: Any) -> str:
    text = wintypes.LPWSTR()
    if not sid or not advapi.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        raise _win_error()
    try:
        if not text.value:
            raise OSError("ConvertSidToStringSidW returned an empty SID")
        return str(text.value)
    finally:
        kernel.LocalFree(text)


def read_token_identity(token: Any) -> TokenIdentity:
    """Read (user SID, session id, logon LUID, elevation) from a Windows token."""
    kernel, advapi = _win32()
    user_buf = _get_token_buffer(advapi, token, _TOKEN_USER)
    user = _TokenUser.from_buffer(user_buf)
    user_sid = _sid_to_string(kernel, advapi, user.User.Sid)

    session = wintypes.DWORD()
    returned = wintypes.DWORD()
    if not advapi.GetTokenInformation(
        token, _TOKEN_SESSION_ID, ctypes.byref(session), ctypes.sizeof(session),
        ctypes.byref(returned),
    ):
        raise _win_error()

    stats = _TokenStatistics()
    if not advapi.GetTokenInformation(
        token, _TOKEN_STATISTICS, ctypes.byref(stats), ctypes.sizeof(stats),
        ctypes.byref(returned),
    ):
        raise _win_error()

    elevation = _TokenElevation()
    if not advapi.GetTokenInformation(
        token, _TOKEN_ELEVATION, ctypes.byref(elevation), ctypes.sizeof(elevation),
        ctypes.byref(returned),
    ):
        raise _win_error()

    return TokenIdentity(
        user_sid=user_sid,
        session_id=int(session.value),
        authentication_id=(
            int(stats.AuthenticationId.HighPart), int(stats.AuthenticationId.LowPart),
        ),
        elevated=bool(elevation.TokenIsElevated),
    )


def read_token_integrity_rid(token: Any) -> int:
    """Read the Mandatory Integrity Level RID (e.g. ``0x1000`` for Low) from a token."""
    _, advapi = _win32()
    buf = _get_token_buffer(advapi, token, _TOKEN_INTEGRITY_LEVEL)
    label = _TokenMandatoryLabel.from_buffer(buf)
    sid = label.Label.Sid
    if not sid:
        raise OSError("TokenIntegrityLevel returned a null SID")
    count_ptr = advapi.GetSidSubAuthorityCount(sid)
    if not count_ptr or count_ptr[0] == 0:
        raise _win_error()
    rid_ptr = advapi.GetSidSubAuthority(sid, count_ptr[0] - 1)
    if not rid_ptr:
        raise _win_error()
    return int(rid_ptr[0])


def current_process_token_info() -> tuple[TokenIdentity, int]:
    """Return ``(TokenIdentity, integrity_rid)`` for the current Windows process."""
    kernel, advapi = _win32()
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise _win_error()
    try:
        return read_token_identity(token), read_token_integrity_rid(token)
    finally:
        kernel.CloseHandle(token)


def create_low_integrity_token(
    *, require_interactive_non_elevated: bool = False,
) -> tuple[wintypes.HANDLE, TokenIdentity]:
    """Create a privilege-reduced Low Integrity primary token from the current process.

    Never passes ``SANDBOX_INERT`` so software restriction / AppLocker policies
    remain active. Verifies that user SID, session id, logon LUID, and elevation
    status are preserved and that the resulting token integrity RID is ``0x1000``.
    """
    kernel, advapi = _win32()
    caller = wintypes.HANDLE()
    if not advapi.OpenProcessToken(
        kernel.GetCurrentProcess(), _TOKEN_LOW_INTEGRITY_ACCESS, ctypes.byref(caller),
    ):
        raise _win_error()
    restricted = wintypes.HANDLE()
    low_sid = wintypes.LPVOID()
    try:
        before = read_token_identity(caller)
        if require_interactive_non_elevated and (
            before.user_sid == _SYSTEM_SID or before.session_id <= 0 or before.elevated
        ):
            raise PermissionError(
                "low_integrity spawn requires a non-elevated interactive user token"
            )
        if not advapi.CreateRestrictedToken(
            caller, _DISABLE_MAX_PRIVILEGE, 0, None, 0, None, 0, None,
            ctypes.byref(restricted),
        ):
            raise _win_error()
        if not advapi.ConvertStringSidToSidW(LOW_INTEGRITY_SID, ctypes.byref(low_sid)):
            raise _win_error()
        low_sid_addr = low_sid.value
        if not low_sid_addr:
            raise _win_error()
        sid_length = int(advapi.GetLengthSid(low_sid_addr))
        if sid_length <= 0:
            raise _win_error()
        label_size = ctypes.sizeof(_TokenMandatoryLabel)
        payload = ctypes.create_string_buffer(label_size + sid_length)
        sid_dest = ctypes.addressof(payload) + label_size
        ctypes.memmove(sid_dest, low_sid_addr, sid_length)
        label = _TokenMandatoryLabel.from_buffer(payload)
        label.Label.Sid = sid_dest
        label.Label.Attributes = _SE_GROUP_INTEGRITY
        if not advapi.SetTokenInformation(
            restricted, _TOKEN_INTEGRITY_LEVEL, payload, ctypes.sizeof(payload),
        ):
            raise _win_error()
        after = read_token_identity(restricted)
        integrity = read_token_integrity_rid(restricted)
        if after != before or integrity != LOW_INTEGRITY_RID:
            raise PermissionError(
                "restricted token failed identity or low-integrity verification"
            )
        result = wintypes.HANDLE(restricted.value)
        restricted.value = None
        return result, before
    finally:
        if low_sid.value:
            kernel.LocalFree(low_sid)
        if restricted.value:
            kernel.CloseHandle(restricted)
        kernel.CloseHandle(caller)


def _open_devnull_handle(
    index: int, child_resources: ExitStack, msvcrt_mod: Any,
) -> int:
    mode = (os.O_RDONLY if index == 0 else os.O_WRONLY) | getattr(os, "O_BINARY", 0)
    child_fd = os.open(os.devnull, mode)
    child_resources.callback(os.close, child_fd)
    handle = int(msvcrt_mod.get_osfhandle(child_fd))
    _OS.set_handle_inheritable(handle, True)
    return handle


def _inherit_std_handle(
    index: int, kernel: Any, child_resources: ExitStack, msvcrt_mod: Any,
) -> int:
    std_handle = kernel.GetStdHandle(_STD_HANDLES[index])
    if not std_handle or std_handle == _INVALID_HANDLE_VALUE:
        return _open_devnull_handle(index, child_resources, msvcrt_mod)
    current = kernel.GetCurrentProcess()
    dup = wintypes.HANDLE()
    if not kernel.DuplicateHandle(
        current, std_handle, current, ctypes.byref(dup), 0, True, _DUPLICATE_SAME_ACCESS,
    ):
        error = _CTYPES.get_last_error()
        if error == _ERROR_INVALID_HANDLE:
            return _open_devnull_handle(index, child_resources, msvcrt_mod)
        raise _win_error(error)
    if dup.value is None:
        raise _win_error()
    dup_value = int(dup.value)
    child_resources.callback(kernel.CloseHandle, dup_value)
    return dup_value


def _spawn_low_integrity_sync(
    argv: Sequence[str],
    *,
    stdin: Any = None,
    stdout: Any = None,
    stderr: Any = None,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    executable: str | os.PathLike[str] | None = None,
    creationflags: int = 0,
    require_interactive_non_elevated: bool = False,
) -> tuple[int, int, tuple[int | None, int | None, int | None], JobHandle]:
    """Create a low-integrity child atomically inside a non-breakaway Job."""
    import msvcrt

    msvcrt_mod: Any = msvcrt
    if not argv:
        raise ValueError("low_integrity spawn requires a non-empty command")
    argv_list = [os.fspath(item) for item in argv]
    if any(not isinstance(item, str) or "\0" in item for item in argv_list):
        raise ValueError("native child arguments must be NUL-free text")
    executable_text = os.fspath(executable) if executable is not None else None
    if executable_text is not None and (
        not isinstance(executable_text, str) or "\0" in executable_text
    ):
        raise ValueError("native child executable must be NUL-free text")
    if creationflags & _CREATE_BREAKAWAY_FROM_JOB:
        raise ValueError("low_integrity spawn forbids CREATE_BREAKAWAY_FROM_JOB")

    kernel, advapi = _win32()
    token, parent_identity = create_low_integrity_token(
        require_interactive_non_elevated=require_interactive_non_elevated,
    )
    job_name = _job_scopes.new_name()
    job_handle_raw = kernel.CreateJobObjectW(None, job_name)
    if not job_handle_raw:
        kernel.CloseHandle(token)
        raise _win_error()
    if _CTYPES.get_last_error() == _ERROR_ALREADY_EXISTS:
        kernel.CloseHandle(job_handle_raw)
        kernel.CloseHandle(token)
        raise OSError("owned Job identity already exists")
    job = JobHandle(job_handle_raw, name=job_name)

    info = _ProcessInfo()
    parent_fds: list[int | None] = [None, None, None]
    try:
        limit = _build_job_extended_limit_info()()
        limit.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(
            job_handle_raw, 9, ctypes.byref(limit), ctypes.sizeof(limit),
        ):
            raise _win_error()

        environment = _environment_block(
            _job_scopes.child_environment(env, append=job_name),
        )
        cwd_text = os.fspath(cwd) if cwd is not None else None
        if cwd_text is not None and (not isinstance(cwd_text, str) or "\0" in cwd_text):
            raise ValueError("native child working directory must be NUL-free text")

        with ExitStack() as child_resources:
            stdio: list[int] = []
            specs = (stdin, stdout, stderr)
            for index, spec in enumerate(specs):
                if spec == subprocess.PIPE:
                    reader_fd, writer_fd = os.pipe()
                    child_fd, parent_fd = (
                        (reader_fd, writer_fd) if index == 0 else (writer_fd, reader_fd)
                    )
                    child_resources.callback(os.close, child_fd)
                    parent_fds[index] = parent_fd
                    handle = int(msvcrt_mod.get_osfhandle(child_fd))
                    _OS.set_handle_inheritable(handle, True)
                elif index == 2 and spec == subprocess.STDOUT:
                    handle = stdio[1]
                elif spec == subprocess.DEVNULL:
                    handle = _open_devnull_handle(index, child_resources, msvcrt_mod)
                elif spec is None:
                    handle = _inherit_std_handle(index, kernel, child_resources, msvcrt_mod)
                else:
                    raw = spec if isinstance(spec, int) else spec.fileno()
                    child_fd = os.dup(raw)
                    child_resources.callback(os.close, child_fd)
                    handle = int(msvcrt_mod.get_osfhandle(child_fd))
                    _OS.set_handle_inheritable(handle, True)
                stdio.append(handle)

            inherited = list(dict.fromkeys(stdio))
            handles_arr = (wintypes.HANDLE * len(inherited))(*inherited)
            jobs_arr = (wintypes.HANDLE * 1)(job_handle_raw)

            attr_size = ctypes.c_size_t()
            kernel.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(attr_size))
            if not attr_size.value:
                raise _win_error()
            attr_buf = ctypes.create_string_buffer(attr_size.value)
            if not kernel.InitializeProcThreadAttributeList(
                attr_buf, 2, 0, ctypes.byref(attr_size),
            ):
                raise _win_error()
            child_resources.callback(kernel.DeleteProcThreadAttributeList, attr_buf)

            for attr_key, attr_val in (
                (_PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handles_arr),
                (_PROC_THREAD_ATTRIBUTE_JOB_LIST, jobs_arr),
            ):
                if not kernel.UpdateProcThreadAttribute(
                    attr_buf, 0, attr_key, attr_val, ctypes.sizeof(attr_val), None, None,
                ):
                    raise _win_error()

            startup = _StartupInfoEx()
            startup.StartupInfo.cb = ctypes.sizeof(startup)
            startup.StartupInfo.dwFlags = _STARTF_USESTDHANDLES | _STARTF_USESHOWWINDOW
            startup.StartupInfo.hStdInput, startup.StartupInfo.hStdOutput, \
                startup.StartupInfo.hStdError = stdio
            startup.lpAttributeList = ctypes.cast(attr_buf, wintypes.LPVOID)

            command = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv_list))
            if executable_text is not None:
                application: str | None = executable_text
            else:
                first = argv_list[0]
                is_abs_exe = os.path.isabs(first) and bool(os.path.splitext(first)[1])
                application = first if is_abs_exe else None

            base_flags = int(creationflags)
            has_window_mode = bool(base_flags & (_DETACHED_PROCESS | _CREATE_NO_WINDOW))
            window_flag = 0 if has_window_mode else _CREATE_NO_WINDOW
            flags = (
                base_flags
                | window_flag
                | _CREATE_SUSPENDED
                | _EXTENDED_STARTUPINFO_PRESENT
                | (_CREATE_UNICODE_ENVIRONMENT if environment is not None else 0)
            )
            sys.audit("subprocess.Popen", application, argv_list, cwd_text, env)
            if not advapi.CreateProcessAsUserW(
                token, application, command, None, None, True, flags,
                environment, cwd_text, ctypes.byref(startup), ctypes.byref(info),
            ):
                raise _win_error()

            in_job = wintypes.BOOL()
            assigned = kernel.IsProcessInJob(info.hProcess, job_handle_raw, ctypes.byref(in_job))
            if not assigned or not in_job.value:
                raise PermissionError("low-integrity child Job ownership verification failed")

            child_token = wintypes.HANDLE()
            if not advapi.OpenProcessToken(info.hProcess, _TOKEN_QUERY, ctypes.byref(child_token)):
                raise _win_error()
            try:
                child_identity = read_token_identity(child_token)
                child_integrity = read_token_integrity_rid(child_token)
                if child_identity != parent_identity or child_integrity != LOW_INTEGRITY_RID:
                    raise PermissionError(
                        "low-integrity child failed identity or integrity verification"
                    )
            finally:
                kernel.CloseHandle(child_token)

            if kernel.ResumeThread(info.hThread) != 1:
                raise OSError("low-integrity child was not suspended before resume")

        kernel.CloseHandle(info.hThread)
        info.hThread = 0
        return (
            int(info.hProcess),
            int(info.dwProcessId),
            (parent_fds[0], parent_fds[1], parent_fds[2]),
            job,
        )
    except BaseException:
        if info.hProcess:
            kernel.TerminateProcess(info.hProcess, 1)
            kernel.WaitForSingleObject(info.hProcess, 5000)
            kernel.CloseHandle(info.hProcess)
        if info.hThread:
            kernel.CloseHandle(info.hThread)
        for close_fd in parent_fds:
            if close_fd is not None:
                try:
                    os.close(close_fd)
                except OSError:
                    pass
        job.close()
        raise
    finally:
        kernel.CloseHandle(token)


def _cleanup_spawned_handles(
    process_handle: int,
    fds: tuple[int | None, int | None, int | None],
    job: JobHandle,
    *,
    join_threads: Sequence[threading.Thread] = (),
) -> None:
    """Terminate an unreturned low-integrity child and release all native handles."""
    kernel, _ = _win32()
    try:
        if process_handle:
            kernel.TerminateProcess(process_handle, 1)
            kernel.WaitForSingleObject(process_handle, 5000)
            kernel.CloseHandle(process_handle)
    finally:
        for fd in fds:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        job.close()
        for worker in join_threads:
            worker.join(timeout=2.0)


async def _run_cleanup_off_loop(
    loop: asyncio.AbstractEventLoop,
    process_handle: int,
    fds: tuple[int | None, int | None, int | None],
    job: JobHandle,
    *,
    join_threads: Sequence[threading.Thread] = (),
) -> None:
    """Run native cleanup off the event loop while guaranteeing execution on shutdown."""
    lock = threading.Lock()
    started = False

    def _do_cleanup() -> None:
        nonlocal started
        with lock:
            if started:
                return
            started = True
        if join_threads:
            _cleanup_spawned_handles(process_handle, fds, job, join_threads=join_threads)
        else:
            _cleanup_spawned_handles(process_handle, fds, job)

    if loop.is_closed():
        _do_cleanup()
        return
    future = loop.run_in_executor(None, _do_cleanup)
    try:
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                continue
    finally:
        if future.cancelled():
            _do_cleanup()


async def spawn_async(
    *args: str,
    stdin: Any = None,
    stdout: Any = None,
    stderr: Any = None,
    limit: int = 65536,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    executable: str | os.PathLike[str] | None = None,
    creationflags: int = 0,
    require_interactive_non_elevated: bool = False,
    **extra: Any,
) -> tuple[asyncio.subprocess.Process, JobHandle]:
    """Spawn a Windows low-integrity async subprocess inside a kill-on-close Job."""
    if sys.platform != "win32":
        raise NotImplementedError("low_integrity spawn is only supported on Windows")
    if extra:
        unsupported = ", ".join(sorted(extra))
        raise TypeError(f"unsupported kwargs for low_integrity spawn: {unsupported}")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("limit must be a positive integer")
    loop = asyncio.get_running_loop()
    owner_lock = threading.Lock()
    abandoned = False
    spawned_result: list[
        tuple[int, int, tuple[int | None, int | None, int | None], JobHandle]
    ] = []

    def _run_owned_spawn() -> tuple[
        int, int, tuple[int | None, int | None, int | None], JobHandle,
    ]:
        nonlocal abandoned
        result = _spawn_low_integrity_sync(
            args,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            cwd=cwd,
            env=env,
            executable=executable,
            creationflags=creationflags,
            require_interactive_non_elevated=require_interactive_non_elevated,
        )
        with owner_lock:
            if abandoned:
                should_cleanup = True
            else:
                spawned_result.append(result)
                should_cleanup = False
        if should_cleanup:
            _cleanup_spawned_handles(result[0], result[2], result[3])
        return result

    spawn_future = loop.run_in_executor(None, _run_owned_spawn)
    try:
        await asyncio.shield(spawn_future)
    except BaseException:
        with owner_lock:
            abandoned = True
            owned = spawned_result.pop() if spawned_result else None
        # Wait for the executor worker to settle (including its abandoned cleanup)
        # before propagating cancellation so callers like _ProxyBroker.close()
        # never observe an in-flight native launch outliving cancellation.
        while not spawn_future.done():
            try:
                await asyncio.shield(spawn_future)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        if owned is None:
            with owner_lock:
                owned = spawned_result.pop() if spawned_result else None
        if owned is not None:
            await _run_cleanup_off_loop(loop, owned[0], owned[2], owned[3])
        raise

    with owner_lock:
        process_handle, pid, fds, job = spawned_result.pop()
    stdin_fd, stdout_fd, stderr_fd = fds
    rollback_threads: list[threading.Thread] = []
    try:
        proc = AsyncLowIntegrityProcess(
            process_handle,
            pid,
            loop,
            stdin_fd=stdin_fd,
            stdout_fd=stdout_fd,
            stderr_fd=stderr_fd,
            win32_provider=_win32,
            win_error=_win_error,
            limit=limit,
            rollback_threads=rollback_threads,
        )
    except BaseException:
        # AsyncLowIntegrityProcess.__init__ transactionally signals any started
        # pipe workers and closes any unowned fds; join workers and release
        # process/Job off the event loop.
        await _run_cleanup_off_loop(
            loop, process_handle, (None, None, None), job, join_threads=rollback_threads,
        )
        raise
    return cast(asyncio.subprocess.Process, proc), job
