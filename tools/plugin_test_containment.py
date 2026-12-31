#!/usr/bin/env python3
"""Cross-platform containment for repository plugin test processes.

Windows worker and command boundaries use the canonical no-window primitive
with explicit inherited stdio. Ordinary console descendants inherit that
launch state; intentional interactive child launches are not rewritten.
"""

from __future__ import annotations

import os as os
from math import isfinite
import shutil as shutil  # Retain the shared adapter seam for existing callers.
import signal as signal
import subprocess as subprocess
import sys as sys
import time as time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor as ThreadPoolExecutor, wait as wait
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import TYPE_CHECKING, Any, BinaryIO, Callable, Mapping, Sequence, TypeVar, cast
from weakref import finalize

if TYPE_CHECKING:
    from plugin_test_environment import (
        ALLOW_HOST_STATE_ENV as ALLOW_HOST_STATE_ENV,
        ALWAYS_SANDBOX_ENV_NAMES as ALWAYS_SANDBOX_ENV_NAMES,
        ALWAYS_SCRUB_NAMES as ALWAYS_SCRUB_NAMES, CONTAINED_ENV as CONTAINED_ENV,
        OPTIONAL_FILE_ENV_NAMES as OPTIONAL_FILE_ENV_NAMES, ROOT_ENV_NAMES as ROOT_ENV_NAMES,
        SANDBOX_ENV as SANDBOX_ENV, isolated_environment as isolated_environment,
        registry_environment_changes,
    )
    from native_qualification_contract import WORK_SECONDS, Boundary, Qualification, QualificationError
    from native_test_paths import NativeTemporaryDirectory, native_test_path as native_test_path
    from plugin_test_containment_posix import (
        GroupObservationChanged, _darwin_group_usage, _darwin_poll_group_usage, _ps_group_usage as _ps_group_usage,
    )
    from plugin_test_registry import (
        _WindowsEnvironmentSnapshot as _WindowsEnvironmentSnapshot,
        read_registry_environment as _registry_snapshot,
    )
elif __package__:
    from .plugin_test_environment import (
        ALLOW_HOST_STATE_ENV as ALLOW_HOST_STATE_ENV,
        ALWAYS_SANDBOX_ENV_NAMES as ALWAYS_SANDBOX_ENV_NAMES,
        ALWAYS_SCRUB_NAMES as ALWAYS_SCRUB_NAMES, CONTAINED_ENV as CONTAINED_ENV,
        OPTIONAL_FILE_ENV_NAMES as OPTIONAL_FILE_ENV_NAMES, ROOT_ENV_NAMES as ROOT_ENV_NAMES,
        SANDBOX_ENV as SANDBOX_ENV, isolated_environment as isolated_environment,
        registry_environment_changes,
    )
    from .native_qualification_contract import WORK_SECONDS, Boundary, Qualification, QualificationError
    from .native_test_paths import NativeTemporaryDirectory, native_test_path as native_test_path
    from .plugin_test_containment_posix import (
        GroupObservationChanged, _darwin_group_usage, _darwin_poll_group_usage, _ps_group_usage as _ps_group_usage,
    )
    from .plugin_test_registry import (
        _WindowsEnvironmentSnapshot as _WindowsEnvironmentSnapshot,
        read_registry_environment as _registry_snapshot,
    )
else:
    from plugin_test_environment import (
        ALLOW_HOST_STATE_ENV as ALLOW_HOST_STATE_ENV,
        ALWAYS_SANDBOX_ENV_NAMES as ALWAYS_SANDBOX_ENV_NAMES,
        ALWAYS_SCRUB_NAMES as ALWAYS_SCRUB_NAMES, CONTAINED_ENV as CONTAINED_ENV,
        OPTIONAL_FILE_ENV_NAMES as OPTIONAL_FILE_ENV_NAMES, ROOT_ENV_NAMES as ROOT_ENV_NAMES,
        SANDBOX_ENV as SANDBOX_ENV, isolated_environment as isolated_environment,
        registry_environment_changes,
    )
    from native_qualification_contract import WORK_SECONDS, Boundary, Qualification, QualificationError
    from native_test_paths import NativeTemporaryDirectory, native_test_path as native_test_path
    from plugin_test_containment_posix import (
        GroupObservationChanged, _darwin_group_usage, _darwin_poll_group_usage, _ps_group_usage as _ps_group_usage,
    )
    from plugin_test_registry import (
        _WindowsEnvironmentSnapshot as _WindowsEnvironmentSnapshot,
        read_registry_environment as _registry_snapshot,
    )

if TYPE_CHECKING:
    import plugin_test_cleanup as plugin_test_cleanup
elif __package__:
    from . import plugin_test_cleanup
else:
    import plugin_test_cleanup

SandboxCleanupError = plugin_test_cleanup.SandboxCleanupError
cleanup_reaped_directory = plugin_test_cleanup.cleanup_reaped_directory

# Repository runners consume the canonical source without a plugin installation.
_previous_path = sys.path.copy()
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "libs" / "agent-procutil" / "src"))
try:
    from agent_procutil import JobHandle, no_window_kwargs as no_window_kwargs
    from agent_procutil.daemon_instances import DaemonLeasePolicy as DaemonLeasePolicy, daemon_test_lifecycle as daemon_test_lifecycle
finally:
    sys.path[:] = _previous_path

_T = TypeVar("_T")


@dataclass(frozen=True)
class Limits:
    """Resource limits for one plugin test process tree."""

    wall_seconds: float = 900.0
    max_processes: int = 128
    max_memory_mb: int = 4096
    max_temp_mb: int = 2048
    poll_seconds: float = 0.25
    absolute_deadline: float | None = None

    def validate(self) -> None:
        values = {
            "wall_seconds": self.wall_seconds,
            "max_processes": self.max_processes,
            "max_memory_mb": self.max_memory_mb,
            "max_temp_mb": self.max_temp_mb,
            "poll_seconds": self.poll_seconds,
        }
        invalid = [name for name, value in values.items() if value <= 0]
        if invalid:
            raise ValueError(f"containment limits must be positive: {', '.join(invalid)}")
        if self.absolute_deadline is not None and not isfinite(self.absolute_deadline):
            raise ValueError("absolute containment deadline must be finite")


class ContainmentError(RuntimeError):
    """Raised when the process tree cannot be contained safely."""


class UnreapedProcessError(ContainmentError):
    """Owned processes may still hold the sandbox; cleanup is unsafe."""

    def __init__(self, message: str, *, job: JobHandle | None = None):
        super().__init__(message)
        self.job = job

class TestSandbox(NativeTemporaryDirectory):
    """Retain owned files whenever termination cannot be established."""

    _finalizer: finalize[..., object]
    def __init__(self, *args: Any, cleanup_deadline: float | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.retained = False
        self.cleanup_deadline = cleanup_deadline

    def retain(self, reason: str = "Unreaped process tree") -> None:
        if not self.retained:
            getattr(self, "_finalizer").detach()
            self.retained = True
            print(f"[KEEP] {reason}: sandbox retained at {self.name}", file=sys.stderr)

    def __exit__(self, exc_type: type[BaseException] | None,
                 exc_value: BaseException | None, traceback: TracebackType | None) -> None:
        if self.retained:
            return
        if isinstance(exc_value, UnreapedProcessError):
            self.retain()
            return
        if isinstance(exc_value, SandboxCleanupError):
            self.retain("Cleanup retry exhausted")
            return
        exit_sandbox = super().__exit__
        try:
            return plugin_test_cleanup._cleanup_with_windows_retry(
                lambda: exit_sandbox(exc_type, exc_value, traceback),
                **({"deadline": self.cleanup_deadline} if getattr(self, "cleanup_deadline", None) is not None else {}),
            )
        except OSError as cleanup_error:
            if isinstance(cleanup_error, SandboxCleanupError):
                self.retain("Cleanup retry exhausted")
            if not isinstance(exc_value, (KeyboardInterrupt, SystemExit)):
                raise
            print(f"[FAIL] Sandbox cleanup failed: {cleanup_error}", file=sys.stderr)
            return


def _read_registry_environment() -> _WindowsEnvironmentSnapshot | None:
    return _registry_snapshot(os.name)


def _registry_environment_drift(
    snapshot: _WindowsEnvironmentSnapshot | None,
) -> list[str]:
    if snapshot is None:
        return []
    current_snapshot = _read_registry_environment()
    if current_snapshot is None:
        raise ContainmentError("Windows environment registry became unavailable")
    return registry_environment_changes(
        "User", snapshot.user, current_snapshot.user,
    ) + registry_environment_changes(
        "Machine",
        snapshot.machine,
        current_snapshot.machine,
    )


def partition(items: list[_T], size: int) -> list[list[_T]]:
    """Split ``items`` into stable sequential groups of at most ``size``."""
    if size <= 0:
        raise ValueError("partition size must be positive")
    return [items[index : index + size] for index in range(0, len(items), size)]


def _directory_sizes(directories: Sequence[str | Path]) -> tuple[int, list[str]]:
    total = 0
    nested: list[str] = []
    for directory in directories:
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            nested.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total, nested


def _tree_size_parallel(path: Path) -> int:
    total = 0
    pending: list[str | Path] = [path]
    active: set[Future[tuple[int, list[str]]]] = set()
    with ThreadPoolExecutor(max_workers=2) as pool:
        while pending or active:
            while pending and len(active) < 2:
                slots = 2 - len(active)
                count = min(32, (len(pending) + slots - 1) // slots)
                batch = [pending.pop() for _ in range(count)]
                active.add(pool.submit(_directory_sizes, batch))
            done, active = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                size, nested = future.result()
                total += size
                pending.extend(nested)
    return total


def _tree_size(path: Path) -> int:
    if os.name == "nt":
        return _tree_size_parallel(path)
    total = 0
    pending: list[str | Path] = [path]
    while pending:
        size, nested = _directory_sizes([pending.pop()])
        total += size
        pending.extend(nested)
    return total


def _temp_storage_violation(used_bytes: int, max_mb: int) -> str | None:
    if used_bytes > max_mb * 1024 * 1024:
        return f"temporary-storage limit exceeded ({max_mb} MiB)"
    return None


def _linux_group_usage(pgid: int, *, live_only: bool = False) -> tuple[int, int] | None:
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return None
    page_size = cast(Callable[[str], int], getattr(os, "sysconf"))("SC_PAGE_SIZE")
    count = 0
    rss = 0
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_bytes()
            fields = stat[stat.rfind(b")") + 2 :].split()
            if int(fields[2]) != pgid or (live_only and fields[0] == b"Z"):
                continue
            count += 1
            if live_only:
                continue
            statm = (entry / "statm").read_text(encoding="ascii").split()
            rss += int(statm[1]) * page_size
        except (FileNotFoundError, ProcessLookupError):
            continue
        except (OSError, ValueError, IndexError):
            if live_only:
                raise
            continue
    return count, rss


def _posix_group_usage(pgid: int) -> tuple[int, int] | None:
    if sys.platform == "darwin":
        return _darwin_group_usage(pgid)
    return _linux_group_usage(pgid) or _ps_group_usage(pgid)


def _posix_live_group_usage(pgid: int, *, deadline: float | None = None) -> tuple[int, int] | None:
    if sys.platform == "darwin":
        if deadline is not None:
            return _darwin_group_usage(pgid, live_only=True, deadline=deadline)
        return _darwin_group_usage(pgid, live_only=True)
    return _linux_group_usage(pgid, live_only=True) or _ps_group_usage(pgid, live_only=True)


def _posix_exit_code(result_fd: int) -> int | None:
    try:
        result = os.read(result_fd, 64)
    except BlockingIOError:
        return None
    if not result:
        raise ContainmentError("POSIX controller exited without reporting its command status")
    try:
        return int(result.decode("ascii").strip())
    except (UnicodeError, ValueError) as exc:
        raise ContainmentError("POSIX controller reported an invalid command status") from exc


def _posix_group_identity(pid: int) -> tuple[int, int]:
    return cast(Callable[[int], int], getattr(os, "getpgid"))(pid), cast(Callable[[int], int], getattr(os, "getsid"))(pid)


def _terminate_posix_group(pgid: int, identity: tuple[int, int], *, deadline: float | None = None) -> None:
    def verify_identity() -> None:
        try:
            current = _posix_group_identity(pgid)
        except OSError as exc:
            raise UnreapedProcessError("Cannot verify owned POSIX process-group identity") from exc
        if current != identity or identity != (pgid, pgid):
            raise UnreapedProcessError("Refusing stale or reused POSIX process-group identity")

    def wait_until_empty(seconds: float, *, remaining: int = 0) -> bool:
        until = min(time.monotonic() + seconds, deadline) if deadline is not None else time.monotonic() + seconds
        while True:
            try:
                usage = _posix_live_group_usage(pgid, **({"deadline": until} if deadline is not None else {}))
            except GroupObservationChanged as exc:
                if sys.platform != "darwin":
                    raise UnreapedProcessError("Cannot verify POSIX process-group termination") from exc
                if time.monotonic() >= until:
                    if remaining:
                        return False
                    raise UnreapedProcessError(
                        "Darwin process-group termination remained unknown after observation churn"
                    ) from exc
                time.sleep(max(0.0, min(0.05, until - time.monotonic())) if deadline is not None else 0.05)
                continue
            except (OSError, ValueError, IndexError, subprocess.TimeoutExpired) as exc:
                raise UnreapedProcessError(
                    "Cannot verify POSIX process-group termination"
                ) from exc
            if usage is None:
                raise UnreapedProcessError("Cannot verify POSIX process-group termination")
            if usage[0] <= remaining:
                return True
            if time.monotonic() >= until:
                return False
            time.sleep(max(0.0, min(0.05, until - time.monotonic())) if deadline is not None else 0.05)

    verify_identity()
    try:
        getattr(os, "killpg")(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError as exc:
        raise UnreapedProcessError(f"Cannot terminate POSIX process group: {exc}") from exc
    # The live controller remains the abandonment reaper through TERM.
    # A racy census cannot exclude a newly forked child, so always send KILL.
    wait_until_empty(2.0, remaining=1)
    verify_identity()
    try:
        getattr(os, "killpg")(pgid, getattr(signal, "SIGKILL"))
    except ProcessLookupError:
        return
    except OSError as exc:
        raise UnreapedProcessError(f"Cannot kill POSIX process group: {exc}") from exc
    if not wait_until_empty(2.0):
        raise UnreapedProcessError("POSIX process group remains live after SIGKILL")


def _retire_windows_job(owner: JobHandle, timeout: float) -> None:
    from agent_procutil._windows_caller_owned import _retire_job

    _retire_job(owner, timeout)


class _WindowsJob:
    """A kill-on-close Job Object for a signalled worker process."""

    _JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
    _JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
    _JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001

    def __init__(self, limits: Limits, *, native_application: bool = False) -> None:
        import ctypes
        from ctypes import wintypes
        from agent_procutil import _JobBasicAccountingInformation

        class _BasicLimit(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
                ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class _ExtendedLimit(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimit),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = cast(Any, ctypes).WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.QueryInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.LPVOID,
        ]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise ContainmentError(
                f"CreateJobObjectW failed with error {cast(Any, ctypes).get_last_error()}"
            )
        extended = _ExtendedLimit()
        extended.BasicLimitInformation.LimitFlags = (
            self._JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            | self._JOB_OBJECT_LIMIT_JOB_MEMORY
            | self._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        if native_application:
            extended.BasicLimitInformation.LimitFlags |= self._JOB_OBJECT_LIMIT_BREAKAWAY_OK
        emergency_processes = max(
            limits.max_processes * 2, limits.max_processes + 16
        )
        extended.BasicLimitInformation.ActiveProcessLimit = emergency_processes + 1
        hard_memory_mb = max(
            limits.max_memory_mb * 2, limits.max_memory_mb + 256
        )
        extended.JobMemoryLimit = hard_memory_mb * 1024 * 1024
        if not kernel32.SetInformationJobObject(
            job,
            self._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(extended),
            ctypes.sizeof(extended),
        ):
            error = cast(Any, ctypes).get_last_error()
            kernel32.CloseHandle(job)
            raise ContainmentError(
                f"SetInformationJobObject failed with error {error}"
            )
        self._kernel32 = kernel32
        self._handle = job
        self._BasicAccounting = _JobBasicAccountingInformation
        self._ExtendedLimit = _ExtendedLimit

    def assign(self, pid: int) -> None:
        ctypes: Any = __import__("ctypes")

        process = self._kernel32.OpenProcess(
            self._PROCESS_SET_QUOTA | self._PROCESS_TERMINATE, False, pid
        )
        if not process:
            raise ContainmentError(
                f"OpenProcess({pid}) failed with error {getattr(ctypes, 'get_last_error')()}"
            )
        try:
            if not self._kernel32.AssignProcessToJobObject(self._handle, process):
                raise ContainmentError(
                    "AssignProcessToJobObject failed with error "
                    f"{getattr(ctypes, 'get_last_error')()}"
                )
        finally:
            self._kernel32.CloseHandle(process)

    def close(self, *, qualification: Qualification | None = None, deadline: float | None = None) -> None:
        owner = getattr(self, "_retirement_owner", None)
        if owner is None:
            if not self._handle:
                return
            owner = self._retirement_owner = JobHandle(self._handle)
        elif not owner.handle and not getattr(owner, "_native_retirement", None):
            return
        selected_deadline = (
            min(time.monotonic() + 5.0, qualification.boundary.whole_deadline)
            if qualification is not None else time.monotonic() + 5.0
        )
        deadline = min(selected_deadline, deadline) if deadline is not None else selected_deadline
        accounting_error = None
        try:
            try:
                if qualification is not None and self._handle and self.active_processes():
                    qualification.forced_termination = True
            except (Exception, KeyboardInterrupt) as error:
                accounting_error = error
                if qualification is not None:
                    qualification.forced_termination = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if qualification is not None:
                    qualification.forced_termination = True
                handle = owner.handle or getattr(getattr(owner, "_native_retirement", None), "duplicate", None)
                if not handle or not self._kernel32.TerminateJobObject(handle, 124):
                    raise OSError("Owned Windows Job termination request could not be issued")
                raise TimeoutError("Windows Job native retirement budget expired")
            _retire_windows_job(owner, remaining)
            if owner.handle or getattr(owner, "_native_retirement", None):
                raise OSError("Windows Job native retirement retained unconfirmed witnesses")
            if accounting_error is not None:
                raise OSError("Preliminary Windows Job accounting was unavailable") from accounting_error
        except (Exception, KeyboardInterrupt) as exc:
            raise UnreapedProcessError(
                f"Windows Job native member exit could not be verified: {exc}", job=owner,
            ) from exc
        finally:
            self._handle = owner.handle
        if qualification is not None:
            qualification.boundary.require(time.monotonic)
            qualification.job_zero_observed = True
            qualification.job_handle_closed = True

    def active_processes(self) -> int:
        ctypes: Any = __import__("ctypes")

        accounting = self._BasicAccounting()
        if not self._kernel32.QueryInformationJobObject(
            self._handle,
            1,
            ctypes.byref(accounting),
            ctypes.sizeof(accounting),
            None,
        ):
            raise ContainmentError(
                "QueryInformationJobObject(accounting) failed with error "
                f"{getattr(ctypes, 'get_last_error')()}"
            )
        return int(accounting.ActiveProcesses)

    def usage(self) -> tuple[int, int]:
        ctypes: Any = __import__("ctypes")

        active = self.active_processes()
        extended = self._ExtendedLimit()
        if not self._kernel32.QueryInformationJobObject(
            self._handle,
            self._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(extended),
            ctypes.sizeof(extended),
            None,
        ):
            raise ContainmentError(
                "QueryInformationJobObject(limits) failed with error "
                f"{getattr(ctypes, 'get_last_error')()}"
            )
        return max(0, active - 1), int(
            extended.PeakJobMemoryUsed
        )


def _worker_command(
    command: Sequence[str], ready: Path, *, boundary: Boundary | None = None,
) -> list[str]:
    if boundary is not None:
        return [
            sys.executable, str(Path(__file__).resolve()), "_worker-qualification",
            repr(boundary.start), boundary.utc, str(ready), *command,
        ]
    return [sys.executable, str(Path(__file__).resolve()), "_worker", str(ready), *command]


def _windows_stdio_kwargs() -> dict[str, Any]:
    # CREATE_NO_WINDOW has no console from which to recover default handles.
    # Forward native streams explicitly, including when the caller uses pipes.
    if os.name == "nt":
        return {
            "stdin": sys.__stdin__, "stdout": sys.__stdout__, "stderr": sys.__stderr__,
        }
    return {}


def _worker_main(argv: Sequence[str], *, boundary: Boundary | None = None) -> int:
    if len(argv) < 2:
        raise SystemExit("worker requires a ready path and command")
    ready = Path(argv[0])
    command = list(argv[1:])
    result_fd = os.environ.pop("COPILOT_EXTENSIONS_CONTAINMENT_RESULT_FD", None)
    owner_fd = os.environ.pop("COPILOT_EXTENSIONS_CONTAINMENT_OWNER_FD", None)
    if owner_fd is not None:
        if result_fd is None:
            raise ContainmentError("POSIX controller status pipe is missing")
        return _posix_worker(command, ready, int(result_fd), int(owner_fd))
    deadline = time.monotonic() + 30.0
    if boundary is not None:
        boundary.require(time.monotonic, work=True)
        deadline = min(deadline, boundary.start + WORK_SECONDS)
    while not ready.exists():
        if time.monotonic() >= deadline:
            print("containment worker was not assigned before launch", file=sys.stderr)
            return 126
        time.sleep(max(0, min(0.01, deadline - time.monotonic())))
    if boundary is not None:
        boundary.require(time.monotonic, work=True)
        process = subprocess.Popen(
            command, **no_window_kwargs(), **_windows_stdio_kwargs(),
        )
        return process.wait(timeout=boundary.remaining(clock=time.monotonic))
    return subprocess.run(
        command, check=False, **no_window_kwargs(), **_windows_stdio_kwargs(),
    ).returncode


def _terminate_abandoned_posix_group() -> None:
    pid = os.getpid()
    if _posix_group_identity(pid) != (pid, pid):
        raise ContainmentError("Abandoned controller no longer owns its process group")
    # Stay allocated through escalation, even if a descendant ignores TERM.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    getattr(os, "killpg")(pid, signal.SIGTERM)
    time.sleep(2)
    if _posix_group_identity(pid) != (pid, pid):
        raise ContainmentError("Abandoned controller process-group identity changed")
    getattr(os, "killpg")(pid, getattr(signal, "SIGKILL"))


def _posix_worker(command: list[str], ready: Path, result_fd: int, owner_fd: int) -> int:
    # A caught handler resets on exec; unlike SIG_IGN it is not inherited by
    # the command. Stay live to reap if the owner dies during TERM grace.
    signal.signal(signal.SIGTERM, lambda *_: None)
    getattr(os, "set_blocking")(owner_fd, False)
    command_proc = None
    deadline = time.monotonic() + 30.0
    reported = False
    while True:
        try:
            owner_status = os.read(owner_fd, 1)
        except BlockingIOError:
            owner_status = None
        if owner_status == b"":
            _terminate_abandoned_posix_group()
            raise ContainmentError("Abandoned process-group termination returned unexpectedly")
        if command_proc is None:
            if ready.exists():
                command_proc = subprocess.Popen(command, **no_window_kwargs())
            elif time.monotonic() >= deadline:
                raise ContainmentError("POSIX controller was not assigned before launch")
        if command_proc is not None and not reported:
            returncode = command_proc.poll()
            if returncode is not None:
                try:
                    os.write(result_fd, f"{returncode}\n".encode("ascii"))
                except BrokenPipeError:
                    _terminate_abandoned_posix_group()
                    raise ContainmentError(
                        "Abandoned process-group termination returned unexpectedly"
                    )
                os.close(result_fd)
                reported = True
        # Keep the owning PID allocated until normal teardown, but not after
        # abrupt owner death. The owner pipe cannot be reused as a PID can.
        time.sleep(0.05)


def _reap_controller(
    proc: subprocess.Popen[bytes], *, qualification: Qualification | None = None, deadline: float | None = None,
) -> None:
    plugin_test_cleanup.reap_controller(SimpleNamespace(**globals()), proc, qualification=qualification, deadline=deadline)


def _run_contained_process(
    command: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    sandbox: Path,
    limits: Limits,
    qualification: Qualification | None = None,
    native_application: bool = False,
    native_observer: Callable[[], None] | None = None,
    job_observation: bool = False,
) -> int:
    """Run ``command`` in an owned process tree and return its exit code."""
    limits.validate()
    absolute = limits.absolute_deadline
    origin = time.monotonic() if absolute is not None else 0.0
    work_deadline = (
        min(origin + limits.wall_seconds, absolute - min(5.0, max(0.0, absolute - origin) / 2))
        if absolute is not None else None
    )
    if work_deadline is not None and origin >= work_deadline:
        return 124
    if qualification is not None:
        if os.name != "nt":
            raise QualificationError("Absolute native qualification requires the original Windows Job owner.")
        qualification.boundary.require(time.monotonic, work=True)
    sandbox.mkdir(parents=True, exist_ok=True)
    ready = sandbox / ".containment-ready"
    ready.unlink(missing_ok=True)
    worker_env = dict(env)
    worker_env.pop("COPILOT_EXTENSIONS_CONTAINMENT_RESULT_FD", None)
    worker_env.pop("COPILOT_EXTENSIONS_CONTAINMENT_OWNER_FD", None)
    result_read = result_write = None
    owner_read = owner_write = None
    kwargs: dict[str, Any] = {}
    try:
        if os.name != "nt":
            result_read, result_write = os.pipe()
            owner_read, owner_write = os.pipe()
            getattr(os, "set_blocking")(result_read, False)
            worker_env["COPILOT_EXTENSIONS_CONTAINMENT_RESULT_FD"] = str(result_write)
            worker_env["COPILOT_EXTENSIONS_CONTAINMENT_OWNER_FD"] = str(owner_read)
            kwargs["pass_fds"] = (result_write, owner_read)
        worker_command = (
            _worker_command(command, ready, boundary=qualification.boundary)
            if qualification is not None else _worker_command(command, ready)
        )
        if qualification is not None:
            qualification.boundary.require(time.monotonic, work=True)
        proc = subprocess.Popen(
            worker_command,
            cwd=str(cwd),
            env=worker_env,
            start_new_session=os.name != "nt",
            **no_window_kwargs(),
            **(
                {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE,
                 "stderr": subprocess.PIPE, "bufsize": 0}
                if qualification is not None else _windows_stdio_kwargs()
            ),
            **kwargs,
        )
    except BaseException:
        if result_read is not None:
            os.close(result_read)
        if owner_write is not None:
            os.close(owner_write)
        raise
    finally:
        if result_write is not None:
            os.close(result_write)
        if owner_read is not None:
            os.close(owner_read)
    job = None
    observation = None
    posix_identity = None
    try:
        if qualification is not None:
            qualification.boundary.require(time.monotonic, work=True)
            assert proc.stdout is not None and proc.stderr is not None
            qualification.capture.start((cast(BinaryIO, proc.stdout), cast(BinaryIO, proc.stderr)))
        if os.name == "nt":
            try:
                job = (
                    _WindowsJob(limits, native_application=True)
                    if native_application else _WindowsJob(limits)
                )
                job.assign(proc.pid)
                if job_observation:
                    if TYPE_CHECKING:
                        from plugin_test_job_observation import JobObservation
                    elif __package__:
                        from .plugin_test_job_observation import JobObservation
                    else:
                        from plugin_test_job_observation import JobObservation
                    observation = JobObservation(job._handle, limits.max_processes)
            except BaseException:
                try:
                    proc.terminate()
                except OSError as exc:
                    raise UnreapedProcessError(
                        "Unassigned controller could not be terminated"
                    ) from exc
                if qualification is not None:
                    _reap_controller(proc, qualification=qualification)
                elif absolute is not None:
                    _reap_controller(proc, deadline=absolute)
                else:
                    _reap_controller(proc)
                raise
        else:
            posix_identity = _posix_group_identity(proc.pid)
        if work_deadline is not None and time.monotonic() >= work_deadline:
            return 124
        if qualification is not None:
            qualification.boundary.require(time.monotonic, work=True)
        ready.write_text("assigned\n", encoding="ascii")
        started = qualification.boundary.start if qualification is not None else time.monotonic()
        if qualification is not None:
            qualification.boundary.require(time.monotonic, work=True)
        next_temp_check = started
        next_usage_check = started
        while True:
            if native_observer is not None:
                native_observer()
            if os.name == "nt":
                returncode = proc.poll()
            else:
                assert result_read is not None
                returncode = _posix_exit_code(result_read)
            now = time.monotonic()
            remaining = (
                qualification.phase_remaining(time.monotonic) if qualification is not None
                else (work_deadline if work_deadline is not None else started + limits.wall_seconds) - now
            )
            cycle_deadline = min(now + limits.poll_seconds, now + remaining)
            if qualification is None and (
                remaining <= 0 if absolute is not None else now - started > limits.wall_seconds
            ):
                print(
                    f"[LIMIT] wall-clock limit exceeded ({limits.wall_seconds:g}s)",
                    file=sys.stderr,
                )
                return 124
            if returncode is not None:
                if qualification is not None:
                    qualification.native_exit = returncode
                    if returncode == 0 and not qualification.work_completed:
                        raise QualificationError("Native receiver exited without qualified work-completion evidence.")
                return returncode
            violation = None
            if sys.platform != "darwin" and now >= next_temp_check:
                violation = _temp_storage_violation(_tree_size(sandbox), limits.max_temp_mb)
                next_temp_check = now + max(2.0, limits.poll_seconds)
            if violation is None and now >= next_usage_check:
                usage = (
                    job.usage()
                    if os.name == "nt" and job is not None
                    else _darwin_poll_group_usage(proc.pid, deadline=cycle_deadline)
                    if sys.platform == "darwin"
                    else _posix_group_usage(proc.pid)
                )
                if usage is None:
                    violation = "cannot measure POSIX process-tree resource usage"
                else:
                    process_count, rss_bytes = usage
                    if os.name != "nt":
                        process_count = max(0, process_count - 1)
                    if process_count > limits.max_processes:
                        violation = (
                            f"process-count limit exceeded ({limits.max_processes})"
                        )
                    elif rss_bytes > limits.max_memory_mb * 1024 * 1024:
                        violation = f"memory limit exceeded ({limits.max_memory_mb} MiB)"
                next_usage_check = now + limits.poll_seconds
            # Due Darwin resource sampling precedes synchronous directory traversal.
            if sys.platform == "darwin" and violation is None and now >= next_temp_check:
                violation = _temp_storage_violation(_tree_size(sandbox), limits.max_temp_mb)
                next_temp_check = now + max(2.0, limits.poll_seconds)
            if violation is not None:
                print(f"[LIMIT] {violation}", file=sys.stderr)
                return 124
            if observation is not None:
                observation.sample(min(cycle_deadline, time.monotonic() + 0.02))
            if qualification is not None or absolute is not None or sys.platform == "darwin":
                time.sleep(max(0.0, cycle_deadline - time.monotonic()))
            else:
                time.sleep(limits.poll_seconds)
    except KeyboardInterrupt:
        print("[LIMIT] interrupted; reaping contained process tree", file=sys.stderr)
        return 130
    finally:
        try:
            try:
                if os.name == "nt":
                    if job is not None:
                        if qualification is not None:
                            job.close(qualification=qualification)
                        elif absolute is not None:
                            job.close(deadline=absolute)
                        else:
                            job.close()
                else:
                    if posix_identity is None:
                        raise UnreapedProcessError("POSIX ownership identity was not captured")
                    _terminate_posix_group(
                        proc.pid, posix_identity,
                        **({"deadline": absolute} if absolute is not None else {}),
                    )
            except (OSError, KeyboardInterrupt) as exc:
                raise UnreapedProcessError("Process-tree teardown could not be verified") from exc
            finally:
                try:
                    if owner_write is not None:
                        os.close(owner_write)
                    if result_read is not None:
                        os.close(result_read)
                except OSError as exc:
                    raise UnreapedProcessError("Controller pipes could not be released") from exc
                finally:
                    if qualification is not None:
                        _reap_controller(proc, qualification=qualification)
                    elif absolute is not None:
                        _reap_controller(proc, deadline=absolute)
                    else:
                        _reap_controller(proc)
            ready.unlink(missing_ok=True)
            if qualification is not None:
                assert proc.stdout is not None and proc.stderr is not None
                qualification.capture.finish(
                    (cast(BinaryIO, proc.stdout), cast(BinaryIO, proc.stderr)),
                    qualification.boundary, time.monotonic,
                )
                qualification.observe_receiver(time.monotonic)
        finally:
            if observation is not None:
                teardown_error = sys.exc_info()[1]
                try:
                    observation.finish(sys.stderr)
                except OSError as exc:
                    raise UnreapedProcessError(
                        "CI Job observation handle closure could not be verified",
                        job=getattr(teardown_error, "job", None),
                    ) from (teardown_error if teardown_error is not None else exc)


def run_contained(
    command: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    sandbox: Path,
    limits: Limits,
    daemon_purpose: str = "unattended-test",
    daemon_lease: DaemonLeasePolicy | None = None,
    qualification: Qualification | None = None,
    native_application: bool = False,
) -> int:
    """Run an owned test tree; interactive tests require an explicit lease policy."""
    if TYPE_CHECKING:
        from plugin_test_lifecycle import run_contained as run
    elif __package__:
        from .plugin_test_lifecycle import run_contained as run
    else:
        from plugin_test_lifecycle import run_contained as run
    return run(
        sys.modules[__name__], command, cwd=cwd, env=env, sandbox=sandbox, limits=limits,
        daemon_purpose=daemon_purpose, daemon_lease=daemon_lease,
        qualification=qualification, native_application=native_application,
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "_worker":
        return _worker_main(args[1:])
    if args and args[0] == "_worker-qualification":
        if len(args) < 5:
            raise SystemExit("qualification worker requires the original origin, ready path and command")
        boundary = Boundary.supplied(float(args[1]), args[2])
        return _worker_main(args[3:], boundary=boundary)
    raise SystemExit("plugin_test_containment is an internal runner module")


if __name__ == "__main__":
    raise SystemExit(main())
