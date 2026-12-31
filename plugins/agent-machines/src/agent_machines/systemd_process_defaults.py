"""Read inherited execution defaults from the addressed manager, never this process."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import platform
import re
import stat
import sys

from .systemd_manager_reader import ManagerObservation, ManagerReadError

_PROC = Path("/proc")
_ELF_ARCHITECTURES = {
    (2, 1, 62): "x86-64",
    (2, 1, 183): "arm64",
}


@dataclass(frozen=True)
class ProcessDefaults:
    """PID/start identity and inherited values observed through a pinned proc directory."""

    pid: int
    start_ticks: int
    architecture: str
    word_bits: int
    coredump_filter: int
    nice: int
    io_scheduling_class: int
    io_scheduling_priority: int
    cpu_scheduling_policy: int
    cpu_scheduling_priority: int
    executable_identity: tuple[int, ...]
    umask: int


def _read_at(directory: int, name: str, limit: int) -> bytes:
    if sys.platform != "linux":
        raise ManagerReadError("unsupported-platform")
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    fd = os.open(name, flags, dir_fd=directory)
    try:
        value = os.read(fd, limit + 1)
        if len(value) > limit:
            raise ManagerReadError("manager-process-field-too-large")
        return value[:limit]
    finally:
        os.close(fd)


def _identity(directory: int, expected: ManagerObservation) -> tuple[int, int]:
    info = os.fstat(directory)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != expected.account_uid:
        raise ManagerReadError("manager-process-account-mismatch")
    status = _read_at(directory, "status", 65536).decode("ascii")
    users = re.findall(r"^Uid:\s+([0-9]+)\s+([0-9]+)\s+([0-9]+)\s+([0-9]+)$", status, re.M)
    if len(users) != 1 or any(int(uid) != expected.account_uid for uid in users[0]):
        raise ManagerReadError("manager-process-account-mismatch")
    masks = re.findall(r"^Umask:\s+(0[0-7]{3})$", status, re.M)
    if len(masks) != 1:
        raise ManagerReadError("invalid-manager-process-umask")
    value = _read_at(directory, "stat", 8192).decode("ascii")
    prefix, separator, tail = value.rpartition(") ")
    if not separator or not prefix.startswith(f"{expected.manager_pid} ("):
        raise ManagerReadError("invalid-manager-process-identity")
    fields = tail.split()
    if len(fields) < 20 or not fields[19].isdigit() or int(fields[19]) <= 0:
        raise ManagerReadError("invalid-manager-process-identity")
    return int(fields[19]), int(masks[0], 8)


def _executable(directory: int) -> tuple[str, tuple[int, ...]]:
    if sys.platform != "linux":
        raise ManagerReadError("unsupported-platform")
    fd = os.open("exe", os.O_RDONLY | os.O_CLOEXEC, dir_fd=directory)
    try:
        before = os.fstat(fd)
        header = os.read(fd, 20)
        after = os.fstat(fd)
        identity = (
            before.st_dev, before.st_ino, before.st_mode, before.st_size,
            before.st_mtime_ns, before.st_ctime_ns,
        )
        if (
            not stat.S_ISREG(before.st_mode)
            or identity != (
                after.st_dev, after.st_ino, after.st_mode, after.st_size,
                after.st_mtime_ns, after.st_ctime_ns,
            )
            or len(header) != 20 or header[:4] != b"\x7fELF" or header[6] != 1
        ):
            raise ManagerReadError("unsupported-manager-executable")
        architecture = _ELF_ARCHITECTURES.get(
            (header[4], header[5], int.from_bytes(header[18:20], "little")),
        )
        if architecture is None:
            raise ManagerReadError("unsupported-manager-executable")
        return architecture, identity
    finally:
        os.close(fd)


def _ioprio(pid: int) -> tuple[int, int]:
    # syscall numbers follow the caller ABI, not the manager executable's ELF.
    number = {("x86_64", 8): 252, ("aarch64", 8): 31}.get(
        (platform.machine(), ctypes.sizeof(ctypes.c_void_p)),
    )
    if number is None:
        raise ManagerReadError("unsupported-manager-process-reader-abi")
    syscall = ctypes.CDLL(None, use_errno=True).syscall
    syscall.restype = ctypes.c_long
    value = syscall(ctypes.c_long(number), ctypes.c_int(1), ctypes.c_int(pid))
    if value < 0:
        raise ManagerReadError("manager-process-ioprio-unavailable")
    cls, priority = value >> 13, value & 0x1FFF
    if cls == 0:
        return 2, 4
    if cls not in (1, 2, 3) or priority > 7:
        raise ManagerReadError("invalid-manager-process-ioprio")
    return cls, priority


def read_process_defaults(manager: ManagerObservation) -> ProcessDefaults:
    """Read Linux defaults with matching account and process identity on both sides.

    Only explicitly supported 64-bit little-endian ELF/reader ABIs qualify.
    Failed reads refuse; defaults are never copied from the unit being compared.
    No process, manager, file or scheduler is changed.
    """
    if sys.platform != "linux":
        raise ManagerReadError("unsupported-platform")
    directory: int | None = None
    try:
        directory = os.open(
            _PROC / str(manager.manager_pid), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
        )
        start, umask = _identity(directory, manager)
        architecture, executable = _executable(directory)
        coredump = _read_at(directory, "coredump_filter", 64).decode("ascii").strip()
        if re.fullmatch(r"[a-fA-F0-9]{1,16}", coredump) is None:
            raise ManagerReadError("invalid-manager-coredump-filter")
        io_class, io_priority = _ioprio(manager.manager_pid)
        result = ProcessDefaults(
            manager.manager_pid, start, architecture, 64, int(coredump, 16),
            os.getpriority(os.PRIO_PROCESS, manager.manager_pid), io_class, io_priority,
            os.sched_getscheduler(manager.manager_pid),
            os.sched_getparam(manager.manager_pid).sched_priority,
            executable, umask,
        )
        if (
            _identity(directory, manager) != (start, umask)
            or _executable(directory) != (architecture, executable)
        ):
            raise ManagerReadError("manager-process-changed")
        return result
    except (OSError, UnicodeError, ValueError, AttributeError) as exc:
        raise ManagerReadError("manager-process-defaults-unavailable") from exc
    finally:
        if directory is not None:
            os.close(directory)
