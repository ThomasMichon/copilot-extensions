"""Read-only OS process environment, CWD, and start-time observation for footprint migration."""

from __future__ import annotations

import ctypes as _ctypes
import ntpath
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath

from .footprint_migration_processes import ProcessInfo

_PEB_PROCESS_PARAMETERS_OFFSET_64 = 0x20
_PARAMS_CWD_OFFSET_64 = 0x38
_PARAMS_ENVIRONMENT_OFFSET_64 = 0x80
_PARAMS_ENVIRONMENT_SIZE_OFFSET_64 = 0x3F0
_MAX_CWD_BYTES = 65536
_MAX_ENVIRONMENT_BYTES = 512 * 1024
_WINDOWS_EPOCH_OFFSET_100NS = 116_444_736_000_000_000

ProcessContext = tuple[Mapping[str, str], int, Path | None]


class _UnicodeString(_ctypes.Structure):
    _fields_ = [
        ("length", _ctypes.c_uint16),
        ("maximum", _ctypes.c_uint16),
        ("buffer", _ctypes.c_void_p),
    ]


class _ProcessBasicInformation(_ctypes.Structure):
    _fields_ = [
        ("exit_status", _ctypes.c_void_p),
        ("peb_base_address", _ctypes.c_void_p),
        ("affinity_mask", _ctypes.c_size_t),
        ("base_priority", _ctypes.c_void_p),
        ("unique_process_id", _ctypes.c_size_t),
        ("inherited_from_unique_process_id", _ctypes.c_size_t),
    ]


def _decode_windows_cwd(raw: bytes, *, length: int, maximum: int) -> str | None:
    """Validate and decode a Windows PEB ``CurrentDirectory.DosPath`` UTF-16LE buffer."""
    if (
        length <= 0
        or length > _MAX_CWD_BYTES
        or length % 2 != 0
        or length > maximum
        or len(raw) < length
    ):
        return None
    try:
        text = raw[:length].decode("utf-16-le")
    except UnicodeError:
        return None
    if not text or "\x00" in text:
        return None
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    if not PureWindowsPath(text).is_absolute():
        return None
    return ntpath.normpath(text)


def _read_windows_process_context(
    pid: int, *, expected_start: int | None,
) -> ProcessContext | None:
    if sys.platform != "win32" or _ctypes.sizeof(_ctypes.c_void_p) != 8:
        return None
    from ctypes import wintypes as _wintypes

    from .windows_daemon_observation import _close, _native

    try:
        native = _native()
    except OSError:
        return None
    kernel = native.k
    handle = kernel.OpenProcess(0x1010, False, pid)
    if not handle:
        return None
    try:
        try:
            filetime = int(native.identity(handle, pid).start_time)
        except Exception:  # noqa: BLE001 - fail closed on identity mismatch/error
            return None
        if expected_start is not None and filetime != expected_start:
            return None
        started_epoch_ns = (filetime - _WINDOWS_EPOCH_OFFSET_100NS) * 100
        is_wow64 = _wintypes.BOOL(False)
        kernel.IsWow64Process.argtypes = [_wintypes.HANDLE, _ctypes.POINTER(_wintypes.BOOL)]
        kernel.IsWow64Process.restype = _wintypes.BOOL
        if not kernel.IsWow64Process(handle, _ctypes.byref(is_wow64)) or is_wow64.value:
            return None
        query = _ctypes.WinDLL("ntdll").NtQueryInformationProcess
        query.argtypes = [
            _ctypes.c_void_p, _ctypes.c_uint32, _ctypes.c_void_p,
            _ctypes.c_uint32, _ctypes.POINTER(_ctypes.c_uint32),
        ]
        query.restype = _ctypes.c_int32
        pbi = _ProcessBasicInformation()
        returned = _ctypes.c_uint32()
        if query(handle, 0, _ctypes.byref(pbi), _ctypes.sizeof(pbi), _ctypes.byref(returned)) != 0:
            return None
        if not pbi.peb_base_address:
            return None
        kernel.ReadProcessMemory.argtypes = [
            _wintypes.HANDLE, _ctypes.c_void_p, _ctypes.c_void_p,
            _ctypes.c_size_t, _ctypes.POINTER(_ctypes.c_size_t),
        ]
        kernel.ReadProcessMemory.restype = _wintypes.BOOL
        params_ptr = _ctypes.c_void_p()
        read = _ctypes.c_size_t()
        if not kernel.ReadProcessMemory(
            handle, pbi.peb_base_address + _PEB_PROCESS_PARAMETERS_OFFSET_64,
            _ctypes.byref(params_ptr), _ctypes.sizeof(params_ptr), _ctypes.byref(read),
        ) or not params_ptr.value:
            return None
        cwd: Path | None = None
        dos = _UnicodeString()
        if (
            kernel.ReadProcessMemory(
                handle, params_ptr.value + _PARAMS_CWD_OFFSET_64,
                _ctypes.byref(dos), _ctypes.sizeof(dos), _ctypes.byref(read),
            )
            and int(read.value) == _ctypes.sizeof(dos)
            and 0 < dos.length <= _MAX_CWD_BYTES
            and dos.length % 2 == 0
            and dos.length <= dos.maximum
            and dos.buffer
        ):
            cwd_buf = _ctypes.create_string_buffer(dos.length)
            if (
                kernel.ReadProcessMemory(
                    handle, dos.buffer, cwd_buf, dos.length, _ctypes.byref(read),
                )
                and int(read.value) == dos.length
            ):
                decoded = _decode_windows_cwd(
                    cwd_buf.raw, length=dos.length, maximum=dos.maximum,
                )
                if decoded is not None:
                    cwd = Path(decoded)
        env_ptr = _ctypes.c_void_p()
        env_size = _ctypes.c_size_t()
        if not kernel.ReadProcessMemory(
            handle, params_ptr.value + _PARAMS_ENVIRONMENT_OFFSET_64,
            _ctypes.byref(env_ptr), _ctypes.sizeof(env_ptr), _ctypes.byref(read),
        ) or not env_ptr.value:
            return None
        if not kernel.ReadProcessMemory(
            handle, params_ptr.value + _PARAMS_ENVIRONMENT_SIZE_OFFSET_64,
            _ctypes.byref(env_size), _ctypes.sizeof(env_size), _ctypes.byref(read),
        ):
            return None
        byte_count = int(env_size.value)
        if byte_count <= 0 or byte_count > _MAX_ENVIRONMENT_BYTES or byte_count % 2:
            return None
        buffer = _ctypes.create_string_buffer(byte_count)
        if not kernel.ReadProcessMemory(
            handle, env_ptr.value, buffer, byte_count, _ctypes.byref(read),
        ) or int(read.value) != byte_count:
            return None
        try:
            text = buffer.raw[:byte_count].decode("utf-16-le")
        except UnicodeError:
            return None
        end = text.find("\x00\x00")
        if end == -1:
            return None
        text = text[:end]
        result: dict[str, str] = {}
        for item in text.split("\x00"):
            if "=" in item and not item.startswith("="):
                key, value = item.split("=", 1)
                result[key] = value
        return result, started_epoch_ns, cwd
    finally:
        try:
            _close(native, handle)
        except OSError:
            pass


def _parse_linux_stat_starttime(stat_text: str) -> int | None:
    try:
        return int(stat_text[stat_text.rindex(")") + 2 :].split()[19])
    except (ValueError, IndexError):
        return None


def _linux_boot_time_seconds(proc_root: Path = Path("/proc")) -> int | None:
    try:
        for line in (proc_root / "stat").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("btime "):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def _parse_linux_cwd(raw_target: str) -> Path | None:
    if not raw_target or "\x00" in raw_target or raw_target.endswith(" (deleted)"):
        return None
    if not PurePosixPath(raw_target).is_absolute():
        return None
    return Path(raw_target)


def _read_linux_process_context(
    pid: int,
    *,
    expected_start: int | None,
    proc_root: Path = Path("/proc"),
    ticks_per_second: int | None = None,
    readlink: Callable[[Path], str] = os.readlink,
) -> ProcessContext | None:
    proc_dir = proc_root / str(pid)
    try:
        before = _parse_linux_stat_starttime(
            (proc_dir / "stat").read_text(encoding="utf-8", errors="replace"),
        )
        if before is None or (expected_start is not None and before != expected_start):
            return None
        btime = _linux_boot_time_seconds(proc_root)
        sysconf_fn = getattr(os, "sysconf", None)
        if ticks_per_second is not None:
            tck = ticks_per_second
        elif callable(sysconf_fn):
            tck = int(sysconf_fn("SC_CLK_TCK"))
        else:
            return None
        if btime is None or tck <= 0:
            return None
        started_epoch_ns = (btime * tck + before) * (1_000_000_000 // tck)
        raw = (proc_dir / "environ").read_bytes()
        try:
            cwd = _parse_linux_cwd(readlink(proc_dir / "cwd"))
        except OSError:
            cwd = None
        # Re-verify PID start time after reading environ/cwd so PID reuse fails closed.
        after = _parse_linux_stat_starttime(
            (proc_dir / "stat").read_text(encoding="utf-8", errors="replace"),
        )
        if after != before:
            return None
    except (OSError, ValueError, IndexError, AttributeError):
        return None
    env: dict[str, str] = {}
    for item in raw.split(b"\0"):
        if b"=" not in item:
            continue
        key, value = item.split(b"=", 1)
        env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env, started_epoch_ns, cwd


def read_process_context(process: ProcessInfo) -> ProcessContext | None:
    """Read a live process's ``(environment, started_epoch_ns, cwd)``; ``None`` if unavailable."""
    if sys.platform == "win32":
        return _read_windows_process_context(process.pid, expected_start=process.started)
    if sys.platform.startswith("linux"):
        return _read_linux_process_context(process.pid, expected_start=process.started)
    return None


def read_process_env(process: ProcessInfo) -> Mapping[str, str] | None:
    """Read a live process's environment block; ``None`` when unavailable or mismatched."""
    context = read_process_context(process)
    return context[0] if context is not None else None
