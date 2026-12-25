"""Atomic Job assignment for the opt-in synchronous caller-owned boundary."""

from __future__ import annotations

from contextlib import ExitStack
from collections.abc import Callable
from contextvars import ContextVar
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from functools import lru_cache, partial
import math
import os
import subprocess
import sys
import time
from typing import Any, TYPE_CHECKING, cast

from agent_procutil import JobHandle, _build_job_extended_limit_info, _configure_job_api, _kernel32
from agent_procutil.owned_budget import OwnedExecutionBudget

if TYPE_CHECKING:
    from agent_procutil.owned_process import OwnedCleanupError


_pre_resume_context: ContextVar[tuple[Any, ...] | None] = ContextVar("owned-pre-resume", default=None)


def require_pre_resume_admission(
    process: _Process, job: JobHandle, execution_deadline: float, cleanup_deadline: float,
) -> None:
    """Require this owner's active creation transaction, not a caller PID/flag."""
    bound = _pre_resume_context.get()
    if (
        bound is None or bound[0] is not process or bound[1] is not job
        or bound[2:] != (
            process._handle, process._thread_handle, job.handle,
            execution_deadline, cleanup_deadline,
        )
    ):
        raise RuntimeError("no matching native owner's active pre-resume admission")


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        *[(name, wintypes.DWORD) for name in (
            "dwX", "dwY", "dwXSize", "dwYSize", "dwXCountChars", "dwYCountChars",
            "dwFillAttribute", "dwFlags",
        )],
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
        ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _StartupInfoEx(ctypes.Structure):
    _fields_ = [("StartupInfo", _StartupInfo), ("lpAttributeList", wintypes.LPVOID)]


class _ProcessInfo(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
    ]


def _close_descriptor(descriptor: int) -> None:
    os.close(descriptor)


@lru_cache(maxsize=1)
def _api() -> Any:
    kernel = _kernel32()
    _configure_job_api(kernel)
    signatures = {
        "InitializeProcThreadAttributeList": (
            [wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)],
            wintypes.BOOL,
        ),
        "UpdateProcThreadAttribute": (
            [wintypes.LPVOID, wintypes.DWORD, ctypes.c_size_t, wintypes.LPVOID,
             ctypes.c_size_t, wintypes.LPVOID, wintypes.LPVOID], wintypes.BOOL,
        ),
        "DeleteProcThreadAttributeList": ([wintypes.LPVOID], None),
        "CreateProcessW": (
            [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.LPVOID, wintypes.LPVOID,
             wintypes.BOOL, wintypes.DWORD, wintypes.LPVOID, wintypes.LPCWSTR,
             ctypes.POINTER(_StartupInfoEx), ctypes.POINTER(_ProcessInfo)], wintypes.BOOL,
        ),
        "ResumeThread": ([wintypes.HANDLE], wintypes.DWORD),
        "WaitForSingleObject": ([wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
        "GetExitCodeProcess": (
            [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL,
        ),
        "GetConsoleMode": (
            [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL,
        ),
        "GetConsoleProcessList": (
            [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD], wintypes.DWORD,
        ),
        "TerminateProcess": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(kernel, name)
        function.argtypes = arguments
        function.restype = result
    return kernel


def _job_pids(handle: Any, *, kernel: Any = None) -> set[int]:
    kernel = _api() if kernel is None else kernel
    kernel.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.QueryInformationJobObject.restype = wintypes.BOOL
    capacity = 64
    for _ in range(3):
        if capacity > 65536:
            raise OSError("Job membership exceeds its read budget")
        data = ctypes.create_string_buffer(8 + capacity * ctypes.sizeof(ctypes.c_size_t))
        success = kernel.QueryInformationJobObject(handle, 3, data, ctypes.sizeof(data), None)
        assigned = ctypes.c_uint32.from_buffer(data, 0).value
        count = ctypes.c_uint32.from_buffer(data, 4).value
        if success:
            if count > capacity or count > assigned:
                raise OSError("Job returned invalid membership")
            if count == assigned:
                members = set((ctypes.c_size_t * count).from_buffer(data, 8))
                if len(members) != count or any(pid <= 0 or pid > 0xFFFFFFFF for pid in members):
                    raise OSError("Job returned invalid membership")
                return members
        else:
            error = getattr(ctypes, "get_last_error")()
            if error != 234:
                raise getattr(ctypes, "WinError")(error)
        capacity = max(capacity * 2, assigned)
    raise OSError("Job membership changed during its bounded read")


def _job_total(kernel: Any, handle: Any) -> int:
    import agent_procutil as pu

    accounting = pu._JobBasicAccountingInformation()
    returned = wintypes.DWORD()
    if not kernel.QueryInformationJobObject(
        handle, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), ctypes.byref(returned),
    ):
        raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
    if returned.value != ctypes.sizeof(accounting):
        raise OSError("Job accounting returned an unexpected structure size")
    return cast(int, accounting.TotalProcesses)


@dataclass
class _Retirement:
    duplicate: wintypes.HANDLE = field(default_factory=wintypes.HANDLE)
    handles: list[wintypes.HANDLE | int] = field(default_factory=list)
    pinned: dict[int, wintypes.HANDLE | int] = field(default_factory=dict)
    stable_total: int | None = None
    error: BaseException | None = None
    censused: bool = False
    confirmed: bool = False

    def close(self, kernel: Any) -> None:
        error = None
        for handle in reversed(tuple(self.handles)):
            try:
                if not kernel.CloseHandle(handle):
                    raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
            except OSError as failure:
                error = failure
            else:
                self.handles.remove(handle)
        if error is not None:
            raise error


def _retire_job(job: Any, timeout: float) -> None:
    """Pin current members before termination, then await their actual exit."""
    import agent_procutil as pu

    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Job retirement timeout must be finite and positive")
    retirement: _Retirement | None = getattr(job, "_native_retirement", None)
    if retirement is None and not job.handle:
        raise RuntimeError("closed Job cannot attest retirement")
    kernel = _api()
    pu._configure_job_teardown_api(kernel)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.DuplicateHandle.argtypes = [
        wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.HANDLE),
        wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
    ]
    kernel.DuplicateHandle.restype = wintypes.BOOL
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.IsProcessInJob.argtypes = [
        wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL),
    ]
    kernel.IsProcessInJob.restype = wintypes.BOOL
    deadline = time.monotonic() + timeout
    if retirement is None:
        retirement = job._native_retirement = _Retirement()
    if retirement.confirmed:
        retirement.close(kernel)
        del job._native_retirement
        return
    if not retirement.censused:
        duplicate = retirement.duplicate
        current = kernel.GetCurrentProcess()
        try:
            if not kernel.DuplicateHandle(
                current, job.handle, current, ctypes.byref(duplicate), 0, False, 2,
            ):
                raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
            if not duplicate.value:
                raise OSError("Job duplicate identity is unavailable")
            retirement.handles.append(duplicate)
            for _ in range(3):
                if time.monotonic() >= deadline:
                    raise TimeoutError("Job member census exceeded its retirement budget")
                before = _job_total(kernel, job.handle)
                for pid in _job_pids(job.handle, kernel=kernel):
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Job member census exceeded its retirement budget")
                    if pid in retirement.pinned:
                        continue
                    handle = kernel.OpenProcess(0x1000 | 0x100000, False, pid)
                    if not handle:
                        if getattr(ctypes, "get_last_error")() == 87:
                            continue
                        raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
                    retirement.handles.append(handle)
                    inside = wintypes.BOOL()
                    if not kernel.IsProcessInJob(handle, job.handle, ctypes.byref(inside)):
                        raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
                    if inside.value:
                        retirement.pinned[pid] = handle
                after = _job_total(kernel, job.handle)
                if before == after:
                    if after < len(retirement.pinned):
                        raise OSError("Job accounting omitted pinned members")
                    retirement.stable_total = after
                    break
            if retirement.stable_total is None:
                raise OSError("Job membership did not stabilize before retirement")
        except BaseException as failure:
            retirement.error = failure
        finally:
            retirement.censused = True
    remaining = deadline - time.monotonic()
    if retirement.error is not None or remaining <= 0:
        handle = job.handle or retirement.duplicate
        if not kernel.TerminateJobObject(handle, 1):
            raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
        if retirement.error is not None:
            raise retirement.error
        raise TimeoutError("Job retirement budget expired before exit confirmation")
    if job.handle:
        job.terminate_and_wait(remaining)
    for handle in retirement.pinned.values():
        status = kernel.WaitForSingleObject(handle, 0)
        if status == 0:
            continue
        if status != 0x102:
            raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Job member exit was not confirmed")
        status = kernel.WaitForSingleObject(handle, math.ceil(remaining * 1000))
        if status == 0x102:
            raise TimeoutError("Job member exit was not confirmed")
        if status != 0:
            raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
    if _job_total(kernel, retirement.duplicate) != retirement.stable_total:
        retirement.error = OSError("Job gained an unpinned process during retirement")
        raise retirement.error
    retirement.confirmed = True
    retirement.close(kernel)
    del job._native_retirement


class _Process:
    _observation_pending: bool

    def __init__(self, argv: list[str], info: _ProcessInfo, streams: list[Any]) -> None:
        self.args = argv
        self.pid = info.dwProcessId
        self._handle = info.hProcess
        self._thread_handle = info.hThread
        self.stdin, self.stdout, self.stderr = streams
        self.returncode: int | None = None

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is not None:
            return self.returncode
        milliseconds = 0xFFFFFFFF if timeout is None else min(
            0xFFFFFFFE, max(0, int(timeout * 1000)),
        )
        status = _api().WaitForSingleObject(self._handle, milliseconds)
        if status == 0x102:
            raise subprocess.TimeoutExpired(self.args, cast(float, timeout))
        if status != 0:
            raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
        code = wintypes.DWORD()
        if not _api().GetExitCodeProcess(self._handle, ctypes.byref(code)):
            raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
        self.returncode = code.value
        return self.returncode

    def poll(self) -> int | None:
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None

    def kill(self) -> None:
        if self.poll() is None and not _api().TerminateProcess(self._handle, 1):
            raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())

    def close_thread(self) -> None:
        if self._thread_handle:
            if not _api().CloseHandle(self._thread_handle):
                raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
            self._thread_handle = None

    def close(self) -> None:
        self.close_thread()
        if self._handle:
            if not _api().CloseHandle(self._handle):
                raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
            self._handle = None

    def retire_job(self, job: JobHandle, timeout: float) -> None:
        _retire_job(job, timeout)


def _environment_block(environment: dict[str, str] | None) -> Any:
    if environment is None:
        return None
    entries = []
    for key, value in sorted(environment.items(), key=lambda item: str(item[0]).upper()):
        if not isinstance(key, str) or not isinstance(value, str):
            raise TypeError("native child environment must contain text keys and values")
        if not key or "\0" in key or "\0" in value or "=" in key[1:]:
            raise ValueError("native child environment contains an invalid key or NUL")
        entries.append(key + "=" + value)
    return ctypes.create_unicode_buffer("\0".join(entries) + "\0\0")


def spawn(
    argv: list[str], *, budget: OwnedExecutionBudget | None = None,
    command_deadline: float | None = None, on_settled: Callable[[], None] | None = None,
    cleanup_deadline: float | None = None,
    before_resume: Callable[[_Process, JobHandle, float, float], None] | None = None, **kwargs: Any,
) -> tuple[_Process, JobHandle]:
    """Create the target in its caller-owned Job atomically, before it can run."""
    import msvcrt
    from agent_procutil.owned_process import OwnedCleanupError

    from . import _job_scopes

    if command_deadline is not None and (
        type(command_deadline) not in (int, float) or not math.isfinite(command_deadline)
    ):
        raise ValueError("native execution deadline must be finite")
    if budget is not None:
        command_deadline = (
            budget.execution_deadline if command_deadline is None
            else min(command_deadline, budget.execution_deadline)
        )
    allow_breakaway = kwargs.get("allow_breakaway", False)
    if type(allow_breakaway) is not bool:
        raise ValueError("allow_breakaway must be a boolean")
    def remaining(deadline: float) -> float:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise subprocess.TimeoutExpired(argv, 0)
        return seconds

    if cleanup_deadline is not None:
        if type(cleanup_deadline) not in (int, float) or not math.isfinite(cleanup_deadline):
            raise ValueError("cleanup_deadline must be a finite monotonic instant")
        remaining(cleanup_deadline)
    if command_deadline is not None and cleanup_deadline is not None and command_deadline > cleanup_deadline:
        raise ValueError("command_deadline must not exceed the cleanup deadline")
    launch_deadline = command_deadline if command_deadline is not None else cleanup_deadline
    if before_resume is not None and (
        not callable(before_resume) or command_deadline is None or cleanup_deadline is None
        or allow_breakaway
    ):
        raise ValueError(
            "observer admission requires a callback, execution/cleanup deadlines and no breakaway",
        )
    if cleanup_deadline is not None and launch_deadline is not None:
        remaining(launch_deadline)
    job: Any = None
    process: _Process | None = None
    creation_attempted = False
    info = _ProcessInfo()
    streams: list[Any] = []
    failed_preparation: list[tuple[tuple[str, Any], BaseException]] = []
    cleanup_phase = "unknown"
    process_settlement = job_settlement = output_settlement = "unknown"

    def release(kind: str, resource: Any, close: Callable[[], None]) -> None:
        try:
            close()
        except BaseException as error:
            failed_preparation.append(((kind, resource), error))

    def cleanup_error(
        cause: BaseException | None = None, *, phase: str | None = None,
    ) -> OwnedCleanupError:
        return OwnedCleanupError(
            process, job, cleanup_resources=[resource for resource, _ in failed_preparation],
            phase=cleanup_phase if phase is None else phase, cause=cause,
            process_settlement=process_settlement, job_settlement=job_settlement,
            output_settlement=output_settlement,
        )

    try:
        job_name = _job_scopes.new_name()
        publish_job_scopes = kwargs.get("publish_job_scopes", True)
        if type(publish_job_scopes) is not bool:
            raise ValueError("publish_job_scopes must be a boolean")
        environment = _environment_block(
            _job_scopes.child_environment(
                kwargs.get("env"), append=job_name,
                inherit_current=kwargs.get("inherit_job_scopes", True),
            ) if publish_job_scopes else kwargs.get("env"),
        )
        cwd = os.fspath(kwargs["cwd"]) if kwargs.get("cwd") is not None else None
        if cwd is not None and (not isinstance(cwd, str) or "\0" in cwd):
            raise ValueError("native child working directory must be NUL-free text")
        kernel = _api()
        handle = kernel.CreateJobObjectW(None, job_name)
        if not handle:
            raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
        job = JobHandle(handle, name=job_name)
        if getattr(ctypes, "get_last_error")() == 183:
            raise OSError("owned Job identity already exists")
        limit = _build_job_extended_limit_info()()
        limit.BasicLimitInformation.LimitFlags = 0x2000
        if allow_breakaway:
            limit.BasicLimitInformation.LimitFlags |= 0x0800
        if not kernel.SetInformationJobObject(
            handle, 9, ctypes.byref(limit), ctypes.sizeof(limit),
        ):
            raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
        with ExitStack() as resources, ExitStack() as parent_streams:
            child_fds: list[int] = []
            inherit_console = False
            for index, name in enumerate(("stdin", "stdout", "stderr")):
                if kwargs[name] == subprocess.PIPE:
                    reader, writer = os.pipe()
                    child, parent = (reader, writer) if index == 0 else (writer, reader)
                    resources.callback(release, "descriptor", child, partial(_close_descriptor, child))
                    try:
                        stream = os.fdopen(parent, "wb" if index == 0 else "rb", buffering=0)
                    except BaseException:
                        release("descriptor", parent, lambda: os.close(parent))
                        raise
                    parent_streams.callback(release, "stream", stream, stream.close)
                elif name == "stderr" and kwargs[name] == subprocess.STDOUT:
                    child = child_fds[1]
                    stream = None
                elif kwargs[name] not in (subprocess.DEVNULL, None):
                    raw_target = kwargs[name]
                    child = os.dup(raw_target if isinstance(raw_target, int) else raw_target.fileno())
                    resources.callback(release, "descriptor", child, partial(_close_descriptor, child))
                    mode = wintypes.DWORD()
                    inherit_console |= bool(kernel.GetConsoleMode(
                        getattr(msvcrt, "get_osfhandle")(child), ctypes.byref(mode),
                    ))
                    stream = None
                else:
                    child = os.open(
                        os.devnull, (os.O_RDONLY if index == 0 else os.O_WRONLY) | getattr(os, "O_BINARY"),
                    )
                    resources.callback(release, "descriptor", child, partial(_close_descriptor, child))
                    stream = None
                child_fds.append(child)
                streams.append(stream)
            if inherit_console and not kernel.GetConsoleProcessList(
                (wintypes.DWORD * 1)(), 1,
            ):
                raise OSError("borrowed console streams require an attached caller console")
            stdio = [getattr(msvcrt, "get_osfhandle")(fd) for fd in child_fds]
            inherited = list(dict.fromkeys(stdio))
            handles = (wintypes.HANDLE * len(inherited))(*inherited)
            jobs = (wintypes.HANDLE * 1)(handle)
            size = ctypes.c_size_t()
            kernel.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
            if not size.value:
                raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
            attributes = ctypes.create_string_buffer(size.value)
            if not kernel.InitializeProcThreadAttributeList(
                attributes, 2, 0, ctypes.byref(size),
            ):
                raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
            resources.callback(
                release, "attributes", attributes, lambda: kernel.DeleteProcThreadAttributeList(attributes),
            )
            for key, value in ((0x20002, handles), (0x2000D, jobs)):
                if not kernel.UpdateProcThreadAttribute(
                    attributes, 0, key, value, ctypes.sizeof(value), None, None,
                ):
                    raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
            startup = _StartupInfoEx()
            startup.StartupInfo.cb = ctypes.sizeof(startup)
            startup.StartupInfo.dwFlags = 0x100 | (0 if inherit_console else 1)
            startup.StartupInfo.hStdInput, startup.StartupInfo.hStdOutput, \
                startup.StartupInfo.hStdError = stdio
            startup.lpAttributeList = ctypes.cast(attributes, wintypes.LPVOID)
            command = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
            application = (
                argv[0] if os.path.isabs(argv[0]) and os.path.splitext(argv[0])[1] else None
            )
            try:
                for fd in child_fds:
                    getattr(os, "set_handle_inheritable")(getattr(msvcrt, "get_osfhandle")(fd), True)
                if launch_deadline is not None:
                    remaining(launch_deadline)
                sys.audit("subprocess.Popen", application, argv, cwd, kwargs.get("env"))
                creation_attempted = True
                # Borrow the attached console, never allocate or hide another one.
                window_flags = 0 if inherit_console else 0x8000000
                if not kernel.CreateProcessW(
                    application, command, None, None, True,
                    0x80000 | window_flags | 4 | (0x400 if environment is not None else 0),
                    environment, cwd, ctypes.byref(startup), ctypes.byref(info),
                ):
                    creation_attempted = False
                    raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
                process = _Process(argv, info, streams)
                if launch_deadline is not None:
                    remaining(launch_deadline)
                if before_resume is not None:
                    process._observation_pending = True
                    admission = _pre_resume_context.set((
                        process, job, process._handle, process._thread_handle, job.handle,
                        launch_deadline, cleanup_deadline,
                    ))
                    try:
                        if before_resume(
                            process, job, cast(float, launch_deadline), cast(float, cleanup_deadline),
                        ) is not None:
                            raise ValueError("observer admission must acknowledge without a replacement")
                    finally:
                        _pre_resume_context.reset(admission)
                        process._observation_pending = False
                    remaining(cast(float, launch_deadline))
                if kernel.ResumeThread(info.hThread) == 0xFFFFFFFF:
                    raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
            finally:
                if cleanup_deadline is not None and info.hProcess:
                    # Preserve R1a reader custody through post-creation failures.
                    parent_streams.pop_all()
                if process is not None:
                    process.close_thread()
                elif info.hThread:
                    if not kernel.CloseHandle(info.hThread):
                        raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
                    info.hThread = None
            resources.close()
            if failed_preparation:
                raise cleanup_error(
                    failed_preparation[0][1], phase="spawn-release",
                ) from failed_preparation[0][1]
            # Transfer only parent streams and native custody, never inheritable child handles.
            parent_streams.pop_all()
            return process, job
    except BaseException as operation_error:
        if process is None and info.hProcess:
            process = _Process(argv, info, streams)
        if process is not None:
            if cleanup_deadline is not None:
                job_empty_confirmed = False
                try:
                    cleanup_phase = "job-retire"
                    seconds = cleanup_deadline - time.monotonic()
                    if seconds > 0:
                        job.terminate_and_wait(seconds)
                        job_empty_confirmed = True
                        job_settlement = "confirmed"
                    else:
                        if not kernel.TerminateJobObject(job.handle, 1):
                            raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
                        raise TimeoutError(
                            "owned Job termination requested after deadline; exit unconfirmed",
                        )
                    cleanup_phase = "process-wait"
                    process.wait(max(0.0, cleanup_deadline - time.monotonic()))
                    process_settlement = "confirmed"
                    if failed_preparation or process._thread_handle:
                        raise cleanup_error(
                            failed_preparation[0][1] if failed_preparation else operation_error,
                            phase="spawn-release" if failed_preparation else "spawn-thread-close",
                        ) from operation_error
                    cleanup_phase = "stream-close"
                    for stream in (process.stdin, process.stdout, process.stderr):
                        if stream is not None:
                            stream.close()
                    output_settlement, cleanup_phase = "confirmed", "process-handle-close"
                    process.close()
                except BaseException as cleanup:
                    failure = cleanup_error(
                        cleanup, phase=(
                            cleanup.diagnostics.phase
                            if isinstance(cleanup, OwnedCleanupError) else cleanup_phase
                        ),
                    )
                    failure.operation_error = operation_error
                    failure.cleanup_error = cleanup
                    failure._job_empty_confirmed = job_empty_confirmed
                    raise failure from operation_error
                if on_settled is not None:
                    on_settled()
                raise
            try:
                cleanup_phase = "job-retire"
                if budget is None:
                    job.terminate_and_wait(2.0)
                else:
                    process.retire_job(job, budget.cleanup_timeout())
                job_settlement, cleanup_phase = "confirmed", "process-wait"
                process.wait(budget.cleanup_timeout() if budget else 2.0)
                process_settlement = "confirmed"
            except BaseException as cleanup:
                raise cleanup_error(cleanup) from cleanup
            if failed_preparation:
                raise cleanup_error(
                    failed_preparation[0][1], phase="spawn-release",
                ) from failed_preparation[0][1]
            try:
                cleanup_phase = "stream-close"
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()
                output_settlement = "confirmed"
            except BaseException as cleanup:
                raise cleanup_error(cleanup) from cleanup
            if process._thread_handle or failed_preparation:
                # Keep the failed native handle, rather than retrying an uncertain close.
                raise cleanup_error(operation_error, phase="spawn-thread-close") from operation_error
            try:
                cleanup_phase = "process-handle-close"
                process.close()
            except BaseException as cleanup:
                raise cleanup_error(cleanup) from cleanup
        elif failed_preparation:
            raise cleanup_error(
                failed_preparation[0][1], phase="spawn-release",
            ) from failed_preparation[0][1]
        elif job is not None:
            if not kernel.CloseHandle(job.handle):
                close_error = getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
                raise cleanup_error(close_error, phase="spawn-job-close") from close_error
            job._handle = None
        if on_settled is not None and (process is not None or not creation_attempted):
            on_settled()
        raise
