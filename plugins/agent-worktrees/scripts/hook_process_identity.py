"""Standalone OS birth tokens for hook ownership checks, without runtime imports.

The OS implementation matches agent_worktrees.locks; unavailable tokens never
establish ownership. This module must remain importable with isolated Python.
"""

from __future__ import annotations

import atexit
import hashlib
import os
import signal
import socket
import sys
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import FrameType

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from typing import Any


def process_start_time(pid: int) -> str | None:
    """A stable, per-process **start-time identity token** for ``pid``, or None.

    The token only needs to be *stable for the life of the process* and *differ*
    when the pid is later reused -- it is compared for equality, never
    interpreted as a wall-clock. Returns None when the process is gone or its
    start-time can't be read; callers must not establish ownership from None.

    * Windows -- the process creation ``FILETIME`` (100 ns ticks since 1601) via
      ``GetProcessTimes``.
    * macOS -- microsecond birth time from ``proc_pidinfo(PROC_PIDTBSDINFO)``.
    * Linux -- field 22 (``starttime``, clock ticks since boot) of
      ``/proc/<pid>/stat``.
    """
    if pid <= 0:
        return None
    # sys.platform avoids platform.system(), which queries WMI on Windows.
    if sys.platform == "win32":
        return _start_time_windows(pid)
    if sys.platform == "darwin":
        return _start_time_darwin(pid)
    return _start_time_posix(pid)


def writer_lease_start(pid: int) -> str:
    """Return the common decimal fence lease token (Darwin: epoch microseconds)."""
    token = process_start_time(pid)
    if not token:
        return "-"
    if sys.platform == "darwin":
        seconds, microseconds = token.split(":")
        return str(int(seconds) * 1_000_000 + int(microseconds))
    return token


def writer_lease_domain() -> str | None:
    """Bind new lease evidence to the native boot and PID domain."""
    seed: tuple[str, ...]
    try:
        if sys.platform.startswith("linux") and os.readlink("/proc/self") == str(os.getpid()):
            seed = (Path("/proc/sys/kernel/random/boot_id").read_text("ascii").strip(),
                    os.readlink("/proc/self/ns/pid"))
        elif sys.platform == "darwin":
            import ctypes

            libc = ctypes.CDLL(None)
            query = libc.sysctlbyname
            query.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                              ctypes.c_void_p, ctypes.c_size_t]
            query.restype = ctypes.c_int
            value = ctypes.create_string_buffer(128)
            size = ctypes.c_size_t(len(value))
            if query(b"kern.bootsessionuuid", value, ctypes.byref(size), None, 0) != 0:
                return None
            seed = (value.value.decode("ascii"),)
        else:
            return None
        if not all(seed):
            return None
        return hashlib.sha256("\0".join((sys.platform, socket.gethostname(), *seed)).encode()).hexdigest()
    except (OSError, AttributeError, UnicodeError):
        return None


class _HookTermination:
    def __init__(self) -> None:
        self.depth = 0
        self.received = False
        self.unwinding = False
        self.exiting = False
        self.releases = ExitStack()
        self.writer_settlements: list[Callable[[], bool]] = []

    def register_writer_settlement(self, settle: Callable[[], bool]) -> None:
        self.writer_settlements.append(settle)

    def __call__(self, _signum: int, frame: FrameType | None) -> None:
        self.received = True
        # A signal at the wrapper's return/finally boundary must not abort
        # cleanup before the first instruction can set the exit flag.
        if frame is None or frame.f_code is not run_with_linux_writer_shutdown.__code__:
            self.deliver()

    def deliver(self) -> None:
        if self.received and self.depth == 0 and not self.unwinding and not self.exiting:
            self.unwinding = True
            raise SystemExit(128 + signal.SIGTERM)

    def restore_native_exit(self) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        if self.received:
            signal.raise_signal(signal.SIGTERM)

    @contextmanager
    def standalone_writer_guard(self) -> Iterator[None]:
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1
            self.deliver()


def run_with_linux_writer_shutdown(main: Callable[[], int]) -> int:
    """Settle owned leases before interpreter shutdown can join worker threads."""
    if sys.platform != "linux" or signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
        return main()
    termination = _HookTermination()
    signal.signal(signal.SIGTERM, termination)
    try:
        termination.deliver()
        return main()
    finally:
        termination.exiting = True
        try:
            termination.releases.close()
        finally:
            settled = True
            for settle in reversed(termination.writer_settlements):
                try:
                    settled = settle() and settled
                except Exception:
                    settled = False
            if settled:
                termination.restore_native_exit()
            else:
                # The writer thread still owns retirement. Let Python join it
                # rather than abandon an unconfirmed child on native exit.
                atexit.register(termination.restore_native_exit)


@contextmanager
def writer_termination_guard() -> Iterator[Callable[[Callable[[], None]], None]]:
    """Defer the CLI's SIGTERM until a newly published lease has exit custody."""
    handler = _standalone_writer_handler()
    if handler is None:
        yield register_writer_release
    else:
        with handler.standalone_writer_guard():
            yield register_writer_release


def _standalone_writer_handler() -> Any:
    if sys.platform != "linux" or threading.current_thread() is not threading.main_thread():
        return None
    handler = signal.getsignal(signal.SIGTERM)
    # This file can be loaded under different names by standalone fallback paths.
    return handler if callable(getattr(handler, "standalone_writer_guard", None)) else None


def register_writer_release(release: Callable[[], None]) -> None:
    """Keep normal interpreter exit from interrupting the existing owned release."""
    handler = _standalone_writer_handler()
    if handler is None:
        atexit.register(release)
        return

    def settle() -> None:
        release()

    handler.releases.callback(settle)


def _start_time_darwin(pid: int) -> str | None:
    import ctypes

    # Public proc_bsdinfo ABI from XNU bsd/sys/proc_info.h.
    fields: list[tuple[str, Any]] = [
        (name, ctypes.c_uint32) for name in (
            "flags", "status", "exit_status", "pid", "parent_pid",
            "uid", "gid", "real_uid", "real_gid", "saved_uid", "saved_gid", "reserved",
        )
    ]
    fields += [
        ("command", ctypes.c_char * 16), ("name", ctypes.c_char * 32),
        ("files", ctypes.c_uint32), ("group", ctypes.c_uint32),
        ("job_count", ctypes.c_uint32), ("tty_device", ctypes.c_uint32),
        ("tty_group", ctypes.c_uint32), ("nice", ctypes.c_int32),
        ("start_seconds", ctypes.c_uint64), ("start_microseconds", ctypes.c_uint64),
    ]

    class BsdInfo(ctypes.Structure):
        _fields_ = fields

    try:
        query = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidinfo
        query.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        query.restype = ctypes.c_int
        info = BsdInfo()
        size = ctypes.sizeof(info)
        if query(pid, 3, 0, ctypes.byref(info), size) != size:
            return None
    except (OSError, AttributeError):
        return None
    if info.pid != pid or not info.start_seconds or info.start_microseconds >= 1_000_000:
        return None
    return f"{info.start_seconds}:{info.start_microseconds}"


def process_is_alive(pid: int, birth: str) -> bool:
    """Require the original birth and native live state, not a retained dead PID."""
    if not isinstance(birth, str) or not birth:
        return False
    if sys.platform == "win32":
        return _start_time_windows(pid, require_live=True) == birth
    return process_start_time(pid) == birth


def _windows_kernel() -> Any:
    if TYPE_CHECKING and sys.platform != "win32":  # narrows mypy only; never runs
        raise AssertionError
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    k32.GetProcessTimes.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    return k32


def _windows_handle_birth(k32: Any, handle: Any) -> str:
    if TYPE_CHECKING and sys.platform != "win32":  # narrows mypy only; never runs
        raise AssertionError
    import ctypes
    from ctypes import wintypes

    creation, exit_, kernel, user = (wintypes.FILETIME() for _ in range(4))
    if not k32.GetProcessTimes(
        handle, ctypes.byref(creation), ctypes.byref(exit_),
        ctypes.byref(kernel), ctypes.byref(user),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    return str((creation.dwHighDateTime << 32) | creation.dwLowDateTime)


def _start_time_windows(pid: int, *, require_live: bool = False) -> str | None:
    k32 = _windows_kernel()
    access = 0x1000 | (0x100000 if require_live else 0)
    handle = k32.OpenProcess(access, False, pid)
    if not handle:
        return None
    try:
        birth = _windows_handle_birth(k32, handle)
        if require_live and k32.WaitForSingleObject(handle, 0) != 0x102:
            return None
        return birth
    except OSError:
        return None
    finally:
        k32.CloseHandle(handle)


def open_windows_caller_lifetime() -> tuple[Callable[[], bool], Callable[[], None]]:
    """Pin the original caller across only the selected, known venv redirector.

    CPython's redirector waits for the real interpreter after its own caller
    exits. Match its actual image to the selected venv before crossing that
    one link; retain both native objects and reject reused-parent birth order.
    This observation never assigns a Job or attests descendant settlement.
    """
    import ctypes
    import os
    import sys
    from ctypes import wintypes

    if TYPE_CHECKING and sys.platform != "win32":  # narrows mypy only; never runs
        raise AssertionError
    k32 = _windows_kernel()
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    handles: list[Any] = []

    def close() -> None:
        errors: list[OSError] = []
        while handles:
            if not k32.CloseHandle(handles.pop()):
                errors.append(ctypes.WinError(ctypes.get_last_error()))
        if errors:
            raise errors[0]

    def pin(pid: int) -> Any:
        if pid <= 1 or pid == os.getpid():
            raise ProcessLookupError("original caller identity unavailable")
        handle = k32.OpenProcess(0x1000 | 0x100000, False, pid)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        handles.append(handle)
        return handle

    def image(handle: Any) -> str:
        value, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
        if not k32.QueryFullProcessImageNameW(handle, 0, value, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return str(value.value)

    def live() -> bool:
        return bool(handles) and all(k32.WaitForSingleObject(handle, 0) == 0x102 for handle in handles)

    try:
        parent_pid = os.getppid()
        parent = pin(parent_pid)
        parent_birth = int(_windows_handle_birth(k32, parent))
        current = k32.GetCurrentProcess()
        if parent_birth > int(_windows_handle_birth(k32, current)) or not live():
            raise ProcessLookupError("original parent identity changed")
        selected = Path(sys.executable)
        if os.path.samefile(image(parent), selected) and not os.path.samefile(image(current), selected):
            base = sys._base_executable  # type: ignore[attr-defined,unused-ignore]  # win32 stubs
            if not (selected.parent.parent / "pyvenv.cfg").is_file() or not os.path.samefile(image(current), base):
                raise ProcessLookupError("selected venv interpreter identity changed")

            class ProcessBasicInformation(ctypes.Structure):
                _fields_ = [
                    ("reserved", ctypes.c_void_p), ("peb", ctypes.c_void_p),
                    ("reserved2", ctypes.c_void_p * 2), ("pid", ctypes.c_size_t),
                    ("parent_pid", ctypes.c_size_t),
                ]
            query = ctypes.WinDLL("ntdll").NtQueryInformationProcess
            query.argtypes = [wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p,
                              wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
            query.restype = wintypes.LONG
            info, size = ProcessBasicInformation(), wintypes.ULONG()
            if query(parent, 0, ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(size)) < 0 or info.pid != parent_pid:
                raise ProcessLookupError("venv redirector caller identity unavailable")
            caller = pin(info.parent_pid)
            if int(_windows_handle_birth(k32, caller)) > parent_birth or not live():
                raise ProcessLookupError("venv redirector caller identity changed")
        return live, close
    except BaseException:
        close()
        raise


def _start_time_posix(pid: int) -> str | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(errors="ignore")
    except OSError:
        return None
    # comm (field 2) may contain spaces/parens -- split on the LAST ')'.
    rparen = stat.rfind(")")
    if rparen == -1:
        return None
    rest = stat[rparen + 1:].split()
    # After comm, `rest` holds fields from state (field 3) onward, so starttime
    # (field 22) is rest[19]: state=0, ppid=1, ... starttime=19.
    if len(rest) < 20:
        return None
    token = rest[19]
    return token if token.isdigit() else None
