"""Periodic in-place rotation for agent-bridge native capture and watchdog logs."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from agent_procutil.log_rotation import rotate_live_log

from . import elevated, install_paths

PRIMARY_CAPTURE_LOG_NAMES = (
    "agent-bridge.log",
    "agent-bridge-err.log",
)
ELEVATED_CAPTURE_LOG_NAME = "elevated-daemon.log"
WATCHDOG_LOG_NAME = "agent-bridge-watchdog.log"
DEFAULT_ROTATION_INTERVAL_SECONDS = 300.0

log = logging.getLogger("agent-bridge")

_throttle_lock = threading.Lock()
_last_sweep_at: float | None = None


def _owned_capture_log_paths() -> list[Path]:
    """Return capture logs belonging strictly to this process's daemon role."""
    if elevated.is_subdaemon():
        return [install_paths.effective_config_dir().resolve() / ELEVATED_CAPTURE_LOG_NAME]
    root = install_paths.install_dir().resolve()
    return [root / name for name in PRIMARY_CAPTURE_LOG_NAMES]


def _owned_watchdog_log_path() -> Path:
    return install_paths.effective_config_dir().resolve() / WATCHDOG_LOG_NAME


def rotate_native_logs(
    *,
    max_bytes: int | None = None,
    backup_count: int | None = None,
    streams: Iterable[Any] | None = None,
    rotate_capture: bool = True,
) -> list[Path]:
    """Rotate oversized native logs owned by this daemon role; return rotated paths.

    Capture logs (``agent-bridge.log``, ``agent-bridge-err.log``, or the
    elevated daemon's ``elevated-daemon.log``) are only rotated when
    ``rotate_capture`` is True (no retiring legacy predecessor overlapping on
    the shared capture file) and one of this process's own ``streams``
    descriptors matches the file's inode (``require_stream_match=True``).
    """
    rotated: list[Path] = []
    stream_tuple = None if streams is None else tuple(streams)
    if rotate_capture:
        for path in _owned_capture_log_paths():
            try:
                if rotate_live_log(
                    path,
                    max_bytes=max_bytes,
                    backup_count=backup_count,
                    streams=stream_tuple,
                    require_stream_match=True,
                ):
                    rotated.append(path)
            except OSError:
                continue

    watchdog_path = _owned_watchdog_log_path()
    try:
        if rotate_live_log(
            watchdog_path,
            max_bytes=max_bytes,
            backup_count=backup_count,
            streams=(),
        ):
            rotated.append(watchdog_path)
    except OSError:
        pass
    return rotated


def maybe_rotate_native_logs(
    *,
    min_interval_seconds: float = DEFAULT_ROTATION_INTERVAL_SECONDS,
    now: float | None = None,
    max_bytes: int | None = None,
    backup_count: int | None = None,
    streams: Iterable[Any] | None = None,
    rotate_capture: bool = True,
) -> list[Path]:
    """Run ``rotate_native_logs`` at most once per ``min_interval_seconds``."""
    global _last_sweep_at
    current = time.monotonic() if now is None else now
    with _throttle_lock:
        if _last_sweep_at is not None and (current - _last_sweep_at) < min_interval_seconds:
            return []
        _last_sweep_at = current
    return rotate_native_logs(
        max_bytes=max_bytes,
        backup_count=backup_count,
        streams=streams,
        rotate_capture=rotate_capture,
    )


def _pid_confirmed_absent(pid: int) -> bool:
    """Conservative read-only liveness check for legacy routing entries lacking birth metadata.

    Returns True only when the OS affirmatively reports the PID does not exist
    (or has already exited). Live, permission-denied, or unobservable PIDs
    return False.
    """
    if pid <= 0:
        return True
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel: Any = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        # SYNCHRONIZE (0x100000) | PROCESS_QUERY_LIMITED_INFORMATION (0x1000)
        handle = kernel.OpenProcess(0x00101000, False, pid)
        if not handle:
            # ERROR_INVALID_PARAMETER (87) means no process with this PID exists.
            return int(ctypes.get_last_error()) == 87
        try:
            # WAIT_OBJECT_0 (0) means the process has already exited.
            return int(kernel.WaitForSingleObject(handle, 0)) == 0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def capture_rotation_safe(
    config_root: Path | None = None,
    *,
    pid: int | None = None,
    bound_port: int | None = None,
) -> bool:
    """True when this process owns serving and no predecessor daemon remains alive.

    Works uniformly for normal starts, promoted ``--passive`` successors (whose
    startup ``app.state.passive`` flag remains True after routing flips), and
    source starts, while blocking capture-log truncation whenever a retiring
    predecessor has not yet confirmed exit (protecting legacy Windows writers).
    """
    if elevated.is_subdaemon():
        return True
    from zdd import process_exit, routing

    root = install_paths.effective_config_dir() if config_root is None else config_root
    table = routing.read_table(root)
    if not isinstance(table, dict):
        return True
    own_pid = os.getpid() if pid is None else pid
    active = table.get("active")
    if isinstance(active, dict):
        if active.get("pid") != own_pid:
            return False
        if bound_port and active.get("port") != bound_port:
            return False
    previous = table.get("previous")
    if isinstance(previous, dict):
        prev_pid = previous.get("pid")
        prev_start = previous.get("process_start_time")
        if isinstance(prev_pid, int) and prev_pid > 0 and prev_pid != own_pid:
            if isinstance(prev_start, str) and prev_start:
                if not process_exit.observe_original_exit(prev_pid, prev_start):
                    return False
            elif not _pid_confirmed_absent(prev_pid):
                return False
    return True


def run_periodic_log_rotation_step(
    *,
    rotate_capture: bool = True,
    can_rotate_capture: Callable[[], bool] | None = None,
) -> list[Path]:
    """Isolated periodic sweep entry point; never raises into caller loops."""
    try:
        allow_capture = (
            rotate_capture if can_rotate_capture is None else bool(can_rotate_capture())
        )
        return maybe_rotate_native_logs(rotate_capture=allow_capture)
    except Exception:
        log.warning("Periodic native log rotation failed", exc_info=True)
        return []


async def run_periodic_log_rotation_loop(
    *,
    interval: float = DEFAULT_ROTATION_INTERVAL_SECONDS,
    can_rotate_capture: Callable[[], bool] | None = None,
) -> None:
    """Run periodic off-loop log rotation independently of session maintenance."""
    poll = max(1.0, float(interval))
    while True:
        await asyncio.sleep(poll)
        await asyncio.to_thread(
            run_periodic_log_rotation_step, can_rotate_capture=can_rotate_capture,
        )
