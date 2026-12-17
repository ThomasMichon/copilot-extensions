"""Private, atomic manager state and an exec-preserving Linux ownership lease."""

from __future__ import annotations

import errno
import json
import math
import os
import stat
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

LEASE_ENV = "ZDD_SINGLETON_LEASE_FD"


def _mkdir_private(path: Path, *, parents: bool = False, exist_ok: bool = False) -> None:
    """Create a private directory pinning explicit TokenUser ACL on Windows."""
    if sys.platform != "win32":
        path.mkdir(mode=0o700, parents=parents, exist_ok=exist_ok)
        return
    import ctypes
    from ctypes import wintypes as w

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [("length", w.DWORD), ("descriptor", w.LPVOID), ("inherit", w.BOOL)]

    if parents:
        path.parent.mkdir(parents=True, exist_ok=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.LocalFree.argtypes = [w.LPVOID]
    kernel.LocalFree.restype = w.LPVOID
    kernel.CreateDirectoryW.argtypes = [w.LPCWSTR, ctypes.POINTER(_SecurityAttributes)]
    kernel.CreateDirectoryW.restype = w.BOOL
    advapi.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    advapi.OpenProcessToken.restype = w.BOOL
    advapi.GetTokenInformation.argtypes = [
        w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD),
    ]
    advapi.GetTokenInformation.restype = w.BOOL
    advapi.ConvertSidToStringSidW.argtypes = [w.LPVOID, ctypes.POINTER(w.LPWSTR)]
    advapi.ConvertSidToStringSidW.restype = w.BOOL
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        w.LPCWSTR, w.DWORD, ctypes.POINTER(w.LPVOID), w.LPVOID,
    ]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = w.BOOL
    token, text, descriptor, needed = w.HANDLE(), w.LPWSTR(), w.LPVOID(), w.DWORD()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        if not needed.value:
            raise ctypes.WinError(ctypes.get_last_error())
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(token, 1, buf, needed, ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        user_ptr = ctypes.cast(buf, ctypes.POINTER(w.LPVOID)).contents.value
        if not advapi.ConvertSidToStringSidW(user_ptr, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        sid = text.value or ""
        sddl = f"O:{sid}D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
        if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), None,
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        attrs = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
        created = kernel.CreateDirectoryW(str(path), ctypes.byref(attrs))
        err = 0 if created else ctypes.get_last_error()
    finally:
        for ptr in (descriptor, ctypes.cast(text, w.LPVOID) if text else None):
            if ptr:
                kernel.LocalFree(ptr)
        kernel.CloseHandle(token)
    if not created:
        if err in (80, 183):
            if exist_ok:
                info = path.lstat()
                if (
                    stat.S_ISDIR(info.st_mode)
                    and not (getattr(info, "st_file_attributes", 0) & 0x400)
                ):
                    return
            raise FileExistsError(errno.EEXIST, "Private directory already exists", str(path))
        if err in (2, 3):
            raise FileNotFoundError(errno.ENOENT, "Private directory parent is missing", str(path))
        if err == 5:
            raise PermissionError(errno.EACCES, "Private directory creation denied", str(path))
        raise ctypes.WinError(err)


class ManagerAlreadyRunning(RuntimeError):
    """The manager state directory already has an exclusive live owner."""


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    start_time: str
    boot_id: str

    @classmethod
    def parse(cls, value: object) -> ProcessIdentity:
        if not isinstance(value, dict):
            raise ValueError("process identity must be an object")
        pid, token, boot = value.get("pid"), value.get("start_time"), value.get("boot_id")
        if type(pid) is not int or pid <= 0:
            raise ValueError("process identity requires a positive integer pid")
        if not isinstance(token, str) or not token.isascii() or not token.isdigit():
            raise ValueError("process identity requires a numeric start token")
        if not isinstance(boot, str) or not boot.strip():
            raise ValueError("process identity requires a boot identifier")
        return cls(pid, token, boot)


@dataclass(frozen=True)
class ManagerState:
    owner: ProcessIdentity
    watched: ProcessIdentity
    phase: Literal["watching", "discovering"] = "watching"
    deadline: float | None = None
    exit_code: int = 1
    schema_version: int = 1

    @classmethod
    def parse(cls, value: object) -> ManagerState:
        if not isinstance(value, dict) or type(value.get("schema_version")) is not int:
            raise ValueError("manager state must have an integer schema_version")
        if value["schema_version"] != 1:
            raise ValueError("unsupported manager state schema")
        phase = value.get("phase")
        if phase not in ("watching", "discovering"):
            raise ValueError("unknown manager phase")
        deadline = value.get("deadline")
        if phase == "discovering":
            if (
                not isinstance(deadline, (int, float)) or isinstance(deadline, bool)
                or not math.isfinite(deadline)
            ):
                raise ValueError("discovery requires a finite monotonic deadline")
        elif deadline is not None:
            raise ValueError("watching state cannot have a discovery deadline")
        code = value.get("exit_code")
        if type(code) is not int:
            raise ValueError("manager state requires an integer exit code")
        return cls(
            ProcessIdentity.parse(value.get("owner")),
            ProcessIdentity.parse(value.get("watched")), phase, deadline, code,
        )


class StateStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path = directory / "manager.json"

    def read(self) -> ManagerState | None:
        try:
            contents = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        return ManagerState.parse(json.loads(contents))

    def write(self, state: ManagerState) -> None:
        ManagerState.parse(asdict(state))
        _mkdir_private(self.directory, parents=True, exist_ok=True)
        fd, filename = tempfile.mkstemp(prefix=".manager-", dir=self.directory)
        temporary = Path(filename)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(asdict(state), handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            if sys.platform == "linux":
                directory_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)


class ManagerLease:
    """Take ownership of the exec-transferred descriptor, including on failure."""

    fd: int

    def __init__(self, directory: Path) -> None:
        if sys.platform != "linux":
            raise NotImplementedError("singleton manager lease currently requires Linux")
        import fcntl

        inherited = os.environ.pop(LEASE_ENV, None)
        fd: int | None = None
        try:
            if inherited is not None:
                candidate_fd = int(inherited)
                os.fstat(candidate_fd)
                fd = candidate_fd
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            stat = directory.stat()
            if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
                raise PermissionError("manager state directory must be private to its owner")
            path = directory / "manager.lock"
            if fd is None:
                fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            else:
                descriptor, expected = os.fstat(fd), path.stat()
                if (descriptor.st_dev, descriptor.st_ino) != (expected.st_dev, expected.st_ino):
                    raise ValueError("inherited singleton lease does not match manager state")
                from .diagnostics import process_start_time

                saved = StateStore(directory).read()
                boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
                if (
                    saved is None or saved.owner.pid != os.getpid()
                    or saved.owner.start_time != process_start_time(os.getpid())
                    or saved.owner.boot_id != boot_id
                ):
                    raise ValueError("inherited singleton lease requires same-process exec state")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.set_inheritable(fd, False)
            self.fd = fd
        except BaseException as exc:
            if fd is not None:
                os.close(fd)
            if isinstance(exc, BlockingIOError):
                raise ManagerAlreadyRunning(f"singleton manager already owns {directory}") from exc
            raise

    def close(self) -> None:
        os.close(self.fd)

    def prepare_exec(self) -> None:
        os.set_inheritable(self.fd, True)
