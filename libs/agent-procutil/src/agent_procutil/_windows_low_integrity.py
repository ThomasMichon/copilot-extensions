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
import signal
import subprocess
import sys
import threading
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from contextlib import ExitStack
from ctypes import wintypes
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, cast

from . import JobHandle, _build_job_extended_limit_info, _configure_job_api, _job_scopes
from ._windows_caller_owned import _environment_block, _ProcessInfo, _StartupInfoEx

_CTYPES: Any = ctypes
_OS: Any = os

LOW_INTEGRITY_SID = "S-1-16-4096"
LOW_INTEGRITY_RID = 0x1000
_SYSTEM_SID = "S-1-5-18"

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


class _AsyncPipeTransport:
    """Minimal transport shim matching ``StreamWriter.transport`` teardown hooks."""

    def __init__(self, writer: _AsyncPipeWriter) -> None:
        self._writer = writer

    def close(self) -> None:
        self._writer.close()

    def abort(self) -> None:
        self._writer._abort()

    def is_closing(self) -> bool:
        return self._writer.is_closing()


class _AsyncPipeWriter:
    """Thread-backed async writer for a native OS pipe file descriptor."""

    def __init__(self, fd: int, loop: asyncio.AbstractEventLoop) -> None:
        self._fd: int | None = fd
        self._loop = loop
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._queue: deque[bytes | None] = deque()
        self._closing = False
        self._closed = False
        self._aborted = False
        self._error: OSError | None = None
        self._drain_waiters: list[asyncio.Future[None]] = []
        self._closed_waiters: list[asyncio.Future[None]] = []
        self.transport = _AsyncPipeTransport(self)
        self._thread = threading.Thread(
            target=self._run, name="agent-procutil-low-stdin", daemon=True,
        )
        self._thread.start()

    def _notify_waiters(
        self, waiters: list[asyncio.Future[None]], error: OSError | None,
    ) -> None:
        for future in waiters:
            def _resolve(fut: asyncio.Future[None] = future, err: OSError | None = error) -> None:
                if not fut.done():
                    if err is not None:
                        fut.set_exception(err)
                    else:
                        fut.set_result(None)

            try:
                self._loop.call_soon_threadsafe(_resolve)
            except RuntimeError:
                pass

    def _close_fd(self) -> None:
        with self._lock:
            fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def _run(self) -> None:
        try:
            while True:
                with self._condition:
                    while not self._queue and not self._aborted:
                        self._condition.wait()
                    if self._aborted:
                        break
                    chunk = self._queue.popleft()
                if chunk is None:
                    break
                fd = self._fd
                if fd is None:
                    break
                view = memoryview(chunk)
                try:
                    while view:
                        written = os.write(fd, view)
                        if written <= 0:
                            raise BrokenPipeError("pipe closed during write")
                        view = view[written:]
                except OSError as exc:
                    with self._lock:
                        self._error = exc
                        self._closing = True
                        waiters = list(self._drain_waiters)
                        self._drain_waiters.clear()
                    self._notify_waiters(waiters, exc)
                    break
                with self._lock:
                    if not self._queue:
                        waiters = list(self._drain_waiters)
                        self._drain_waiters.clear()
                    else:
                        waiters = []
                if waiters:
                    self._notify_waiters(waiters, None)
        finally:
            self._close_fd()
            with self._lock:
                self._closing = True
                self._closed = True
                drain_waiters = list(self._drain_waiters)
                self._drain_waiters.clear()
                closed_waiters = list(self._closed_waiters)
                self._closed_waiters.clear()
                error = self._error
            self._notify_waiters(drain_waiters, error)
            self._notify_waiters(closed_waiters, None)

    def write(self, data: bytes | bytearray | memoryview) -> None:
        raw = bytes(data)
        if not raw:
            return
        with self._condition:
            if self._closing or self._closed:
                return
            self._queue.append(raw)
            self._condition.notify()

    def writelines(self, lines: Iterable[bytes | bytearray | memoryview]) -> None:
        for line in lines:
            self.write(line)

    def can_write_eof(self) -> bool:
        return True

    def write_eof(self) -> None:
        self.close()

    def is_closing(self) -> bool:
        with self._lock:
            return self._closing or self._closed

    def close(self) -> None:
        with self._condition:
            if self._closing:
                return
            self._closing = True
            self._queue.append(None)
            self._condition.notify()

    def _abort(self) -> None:
        with self._condition:
            self._closing = True
            self._aborted = True
            self._queue.clear()
            self._condition.notify()
        self._close_fd()

    async def drain(self) -> None:
        with self._lock:
            if self._error is not None:
                raise self._error
            if not self._queue or self._closed:
                return
            future: asyncio.Future[None] = self._loop.create_future()
            self._drain_waiters.append(future)
        await future

    async def wait_closed(self) -> None:
        with self._lock:
            if self._closed:
                return
            future: asyncio.Future[None] = self._loop.create_future()
            self._closed_waiters.append(future)
        await future


def _start_pipe_reader(
    fd: int, loop: asyncio.AbstractEventLoop, *, limit: int,
) -> asyncio.StreamReader:
    reader = asyncio.StreamReader(limit=limit, loop=loop)

    def _pump() -> None:
        try:
            while True:
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                try:
                    loop.call_soon_threadsafe(reader.feed_data, chunk)
                except RuntimeError:
                    break
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                loop.call_soon_threadsafe(reader.feed_eof)
            except RuntimeError:
                pass

    threading.Thread(target=_pump, name="agent-procutil-low-pipe", daemon=True).start()
    return reader


class _ProcessCloseShim:
    def __init__(self, process: AsyncLowIntegrityProcess) -> None:
        self._process = process

    def close(self) -> None:
        if self._process.stdin is not None:
            self._process.stdin._abort()


class AsyncLowIntegrityProcess:
    """``asyncio.subprocess.Process``-compatible handle for a low-integrity child."""

    def __init__(
        self,
        process_handle: int,
        pid: int,
        loop: asyncio.AbstractEventLoop,
        *,
        stdin_fd: int | None,
        stdout_fd: int | None,
        stderr_fd: int | None,
        limit: int = 65536,
    ) -> None:
        self._handle_lock = threading.Lock()
        self._process_handle: int | None = process_handle
        self.pid = pid
        self.returncode: int | None = None
        self._loop = loop
        self._exit_future: asyncio.Future[int] = loop.create_future()
        self.stdin: _AsyncPipeWriter | None = (
            _AsyncPipeWriter(stdin_fd, loop) if stdin_fd is not None else None
        )
        self.stdout: asyncio.StreamReader | None = (
            _start_pipe_reader(stdout_fd, loop, limit=limit) if stdout_fd is not None else None
        )
        self.stderr: asyncio.StreamReader | None = (
            _start_pipe_reader(stderr_fd, loop, limit=limit) if stderr_fd is not None else None
        )
        self._transport = _ProcessCloseShim(self)
        threading.Thread(
            target=self._wait_native, name="agent-procutil-low-wait", daemon=True,
        ).start()

    def _wait_native(self) -> None:
        kernel, _ = _win32()
        handle = self._process_handle
        code = wintypes.DWORD(1)
        try:
            if handle:
                kernel.WaitForSingleObject(handle, _INFINITE)
                kernel.GetExitCodeProcess(handle, ctypes.byref(code))
        finally:
            with self._handle_lock:
                closing, self._process_handle = self._process_handle, None
                self.returncode = int(code.value)
            if closing:
                kernel.CloseHandle(closing)

            def _complete(exit_code: int = int(code.value)) -> None:
                if not self._exit_future.done():
                    self._exit_future.set_result(exit_code)

            try:
                self._loop.call_soon_threadsafe(_complete)
            except RuntimeError:
                pass

    async def wait(self) -> int:
        if self.returncode is not None:
            return self.returncode
        return await asyncio.shield(self._exit_future)

    def _terminate_native(self) -> None:
        kernel, _ = _win32()
        with self._handle_lock:
            if self.returncode is not None or self._process_handle is None:
                raise ProcessLookupError("process has already exited")
            if kernel.TerminateProcess(self._process_handle, 1):
                return
            error = _CTYPES.get_last_error()
            code = wintypes.DWORD()
            if (
                kernel.GetExitCodeProcess(self._process_handle, ctypes.byref(code))
                and code.value != _STILL_ACTIVE
            ):
                raise ProcessLookupError("process has already exited")
            raise _win_error(error)

    def terminate(self) -> None:
        self._terminate_native()

    def kill(self) -> None:
        self._terminate_native()

    def send_signal(self, sig: int) -> None:
        if sig == signal.SIGTERM:
            self.terminate()
            return
        raise ValueError(f"unsupported signal on Windows low-integrity process: {sig}")

    async def communicate(
        self, input: bytes | bytearray | memoryview | None = None,  # noqa: A002
    ) -> tuple[bytes, bytes]:
        async def _feed_stdin() -> None:
            if self.stdin is None:
                return
            try:
                if input is not None:
                    self.stdin.write(input)
                    await self.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                self.stdin.close()
                await self.stdin.wait_closed()

        async def _read(stream: asyncio.StreamReader | None) -> bytes | None:
            if stream is None:
                return None
            return await stream.read()

        _, out, err, _ = await asyncio.gather(
            _feed_stdin(), _read(self.stdout), _read(self.stderr), self.wait(),
        )
        return cast(tuple[bytes, bytes], (out, err))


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
            child_fds: list[int] = []
            specs = (stdin, stdout, stderr)
            for index, spec in enumerate(specs):
                if spec == subprocess.PIPE:
                    reader_fd, writer_fd = os.pipe()
                    child_fd, parent_fd = (
                        (reader_fd, writer_fd) if index == 0 else (writer_fd, reader_fd)
                    )
                    child_resources.callback(os.close, child_fd)
                    parent_fds[index] = parent_fd
                elif index == 2 and spec == subprocess.STDOUT:
                    child_fd = child_fds[1]
                elif spec not in (subprocess.DEVNULL, None):
                    raw = spec if isinstance(spec, int) else spec.fileno()
                    child_fd = os.dup(raw)
                    child_resources.callback(os.close, child_fd)
                else:
                    mode = (os.O_RDONLY if index == 0 else os.O_WRONLY) | getattr(
                        os, "O_BINARY", 0,
                    )
                    child_fd = os.open(os.devnull, mode)
                    child_resources.callback(os.close, child_fd)
                child_fds.append(child_fd)

            stdio = [msvcrt_mod.get_osfhandle(fd) for fd in child_fds]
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

            argv_list = [os.fspath(item) for item in argv]
            command = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv_list))
            if executable is not None:
                application: str | None = os.fspath(executable)
            else:
                first = argv_list[0]
                is_abs_exe = os.path.isabs(first) and bool(os.path.splitext(first)[1])
                application = first if is_abs_exe else None

            for fd in child_fds:
                _OS.set_handle_inheritable(msvcrt_mod.get_osfhandle(fd), True)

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
    loop = asyncio.get_running_loop()
    process_handle, pid, (stdin_fd, stdout_fd, stderr_fd), job = _spawn_low_integrity_sync(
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
    proc = AsyncLowIntegrityProcess(
        process_handle,
        pid,
        loop,
        stdin_fd=stdin_fd,
        stdout_fd=stdout_fd,
        stderr_fd=stderr_fd,
        limit=limit,
    )
    return cast(asyncio.subprocess.Process, proc), job
