"""Stdlib-only Windows wait for verified inner Copilot CLI descendants.

When ``session-host --mode headed`` launches an outer Windows Copilot shim or
self-updating launcher (for example WinGet Links / WindowsApps alias or a
``--prefer-version`` re-exec), that outer process can exit while the real inner
``copilot.exe`` holding the same session's ``inuse.<pid>.lock`` continues
running. Waiting on verified inner survivors keeps the headed coordinator,
pane wrapper, and PSMux server alive instead of triggering ``EXIT_EMPTY`` and
stranding the conversation without a mux host.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import os
from pathlib import Path
import re
import stat
import sys
import time

_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_BIRTH_TOLERANCE_100NS = 20_000_000  # 2 seconds in 100ns FILETIME ticks
_WINDOWS_EPOCH_DIFF_100NS = 116_444_736_000_000_000
_LOCK_BIRTH_TOLERANCE_SECONDS = 5.0
_MAX_LOCK_ENTRIES = 128
_SAFE_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_COPILOT_CLI_IMAGES = frozenset({"copilot.exe", "copilot"})


def _is_copilot_cli_image(image_path: str) -> bool:
    """Confirm a Windows executable path is Copilot CLI, never Copilot Desktop."""
    normalized = image_path.replace("\\", "/")
    lower_path = normalized.casefold()
    exe_name = lower_path.rsplit("/", 1)[-1]
    if "/microsoft/copilot/" in lower_path or "/windowsapps/microsoft.copilot" in lower_path:
        return False
    return (
        exe_name in _COPILOT_CLI_IMAGES
        or exe_name == "copilot.exe.old"
        or exe_name.startswith("copilot.exe.old-")
    )


def _is_reparse_or_link(info: os.stat_result) -> bool:
    return bool(
        stat.S_ISLNK(info.st_mode)
        or (getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)
    )


def _env_value(env: Mapping[str, str], name: str) -> str:
    direct = env.get(name)
    if direct is not None:
        return direct.strip()
    folded = name.casefold()
    for key, value in env.items():
        if key.casefold() == folded:
            return value.strip()
    return ""


def session_state_root_from_env(env: Mapping[str, str] | None = None) -> Path | None:
    """Resolve the session-state root from the child's effective environment."""
    source: Mapping[str, str] = os.environ if env is None else env
    copilot_home = _env_value(source, "COPILOT_HOME")
    if copilot_home:
        candidate = Path(copilot_home)
        if candidate.is_absolute():
            return candidate / "session-state"
    home = _env_value(source, "USERPROFILE") or _env_value(source, "HOME")
    if not home:
        return None
    candidate = Path(home)
    return candidate / ".copilot" / "session-state" if candidate.is_absolute() else None


def _default_session_state_root() -> Path | None:
    return session_state_root_from_env(None)


def _session_dir(session_id: str, session_state_root: Path | None = None) -> Path | None:
    if not isinstance(session_id, str) or not _SAFE_SESSION_ID.fullmatch(session_id):
        return None
    root = session_state_root if session_state_root is not None else _default_session_state_root()
    if root is None:
        return None
    target = root / session_id
    try:
        info = target.lstat()
    except OSError:
        return None
    if _is_reparse_or_link(info) or not stat.S_ISDIR(info.st_mode):
        return None
    return target


def _lock_entries(session_dir: Path) -> list[tuple[int, Path]]:
    found: list[tuple[int, Path]] = []
    try:
        with os.scandir(session_dir) as entries:
            for count, entry in enumerate(entries):
                if count >= _MAX_LOCK_ENTRIES:
                    break
                folded = entry.name.casefold()
                if not (folded.startswith("inuse.") and folded.endswith(".lock")):
                    continue
                stem_parts = entry.name[:-5].split(".")
                if len(stem_parts) == 2 and stem_parts[1].isascii() and stem_parts[1].isdigit():
                    pid = int(stem_parts[1])
                    if pid > 0:
                        found.append((pid, Path(entry.path)))
    except OSError:
        return []
    return found


def _lock_birth_matches(lock_path: Path, creation_ft: int) -> bool:
    """Reject stale locks whose PID was later reused by a newer Copilot process."""
    if creation_ft < _WINDOWS_EPOCH_DIFF_100NS:
        return False
    try:
        lock_stat = lock_path.stat()
    except OSError:
        return False
    proc_created_s = (creation_ft - _WINDOWS_EPOCH_DIFF_100NS) / 10_000_000.0
    return proc_created_s <= lock_stat.st_mtime + _LOCK_BIRTH_TOLERANCE_SECONDS


def _inspect_windows_process(pid: int) -> tuple[bool, int | None, str | None]:
    """Return ``(alive, creation_filetime, image_path)`` for one Windows PID."""
    if sys.platform != "win32" or pid <= 0:
        return False, None, None
    import ctypes
    from ctypes import wintypes

    kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False, None, None
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
            return False, None, None
        created = wintypes.FILETIME()
        exited = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        creation_ft: int | None = None
        if kernel32.GetProcessTimes(
            handle, ctypes.byref(created), ctypes.byref(exited),
            ctypes.byref(kernel), ctypes.byref(user),
        ):
            value = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
            if value > 0:
                creation_ft = value
        buf_len = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(buf_len.value)
        image_path: str | None = None
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            image_path = buf.value
        return True, creation_ft, image_path
    finally:
        kernel32.CloseHandle(handle)


def _parse_birth_ticks(value: str | None) -> int | None:
    if isinstance(value, str) and value.isascii() and value.isdigit():
        parsed = int(value)
        return parsed if parsed > 0 else None
    return None


def verify_session_copilot_pid(
    session_id: str,
    pid: int,
    *,
    min_birth_filetime: int | None = None,
    session_state_root: Path | None = None,
    inspect_process: Callable[[int], tuple[bool, int | None, str | None]] | None = None,
) -> int | None:
    """Confirm one exact PID holds ``session_id``'s lock and is a live Copilot CLI."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    target_dir = _session_dir(session_id, session_state_root=session_state_root)
    if target_dir is None:
        return None
    lock_path = next((path for lock_pid, path in _lock_entries(target_dir) if lock_pid == pid), None)
    if lock_path is None:
        return None
    inspector = _inspect_windows_process if inspect_process is None else inspect_process
    alive, creation_ft, image_path = inspector(pid)
    if not alive or creation_ft is None or not image_path:
        return None
    if not _is_copilot_cli_image(image_path):
        return None
    if not _lock_birth_matches(lock_path, creation_ft):
        return None
    if min_birth_filetime is not None:
        floor = max(0, min_birth_filetime - _BIRTH_TOLERANCE_100NS)
        if creation_ft < floor:
            return None
    return creation_ft


def find_live_session_copilot(
    session_id: str,
    *,
    exclude_pid: int | None = None,
    min_birth_filetime: int | None = None,
    session_state_root: Path | None = None,
    inspect_process: Callable[[int], tuple[bool, int | None, str | None]] | None = None,
) -> tuple[int, int] | None:
    """Find a verified live inner Copilot CLI process holding ``session_id``'s lock."""
    target_dir = _session_dir(session_id, session_state_root=session_state_root)
    if target_dir is None:
        return None
    inspector = _inspect_windows_process if inspect_process is None else inspect_process
    floor = (
        max(0, min_birth_filetime - _BIRTH_TOLERANCE_100NS)
        if min_birth_filetime is not None
        else None
    )
    for pid, lock_path in _lock_entries(target_dir):
        if exclude_pid is not None and pid == exclude_pid:
            continue
        alive, creation_ft, image_path = inspector(pid)
        if not alive or creation_ft is None or not image_path:
            continue
        if not _is_copilot_cli_image(image_path):
            continue
        if not _lock_birth_matches(lock_path, creation_ft):
            continue
        if floor is not None and creation_ft < floor:
            continue
        return pid, creation_ft
    return None


def _open_verified_windows_handle(pid: int, expected_birth: int) -> int | None:
    """Open and verify a Win32 process handle bound to ``(pid, expected_birth)``."""
    if sys.platform != "win32" or pid <= 0 or expected_birth <= 0:
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = int(kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid) or 0)
    if not handle:
        return None
    created = wintypes.FILETIME()
    exited = wintypes.FILETIME()
    kernel = wintypes.FILETIME()
    user = wintypes.FILETIME()
    ok = bool(kernel32.GetProcessTimes(
        handle, ctypes.byref(created), ctypes.byref(exited),
        ctypes.byref(kernel), ctypes.byref(user),
    ))
    birth = ((int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)) if ok else 0
    if birth != expected_birth:
        kernel32.CloseHandle(handle)
        return None
    return handle


def _poll_windows_handle_exit_code(handle: int) -> int | None:
    """Return process exit code once exited, or None while still running."""
    import ctypes
    from ctypes import wintypes

    kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    code = wintypes.DWORD()
    if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
        return None
    if code.value == _STILL_ACTIVE:
        return None
    return int(code.value)


def _close_windows_handle(handle: int | None) -> None:
    if not handle or sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle(handle)


async def wait_for_session_survivors(
    session_id: str,
    *,
    exited_pid: int | None,
    launched_birth: str | None,
    stop_requested: Callable[[], bool],
    poll_interval: float = 0.25,
    discovery_grace: float = 0.5,
    session_state_root: Path | None = None,
    inspect_process: Callable[[int], tuple[bool, int | None, str | None]] | None = None,
    on_survivor: Callable[[int, int], None] | None = None,
    observe_exit_code: Callable[[int, int], int | None] | None = None,
) -> int | None:
    """Keep the headed coordinator alive while a verified inner Copilot CLI runs.

    Waits up to ``discovery_grace`` seconds (stop-interruptible) on empty scans
    so a newly spawned inner CLI or self-update successor that has not yet
    published ``inuse.<pid>.lock`` is not missed.

    Returns the last verified survivor's exit code (or ``1`` if a verified
    survivor exited with an unreadable status), or ``None`` if no verified
    survivor was observed or if ``stop_requested()`` ended the wait early.
    """
    if sys.platform != "win32" or not session_id or stop_requested():
        return None
    min_birth = _parse_birth_ticks(launched_birth)
    if min_birth is None:
        # Without the outer launch birth token we cannot prove a lock holder
        # was spawned by/after this launch; fail closed rather than attaching
        # to an unrelated pre-existing process.
        return None
    last_exit_code: int | None = None
    inspector = _inspect_windows_process if inspect_process is None else inspect_process
    use_native_handle = inspect_process is None and observe_exit_code is None
    grace_seconds = max(0.0, float(discovery_grace))
    while not stop_requested():
        survivor = find_live_session_copilot(
            session_id,
            exclude_pid=exited_pid,
            min_birth_filetime=min_birth,
            session_state_root=session_state_root,
            inspect_process=inspector,
        )
        if survivor is None and grace_seconds > 0.0:
            deadline = time.monotonic() + grace_seconds
            grace_step = min(poll_interval, 0.05)
            while not stop_requested() and time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                await asyncio.sleep(min(grace_step, max(0.0, remaining)))
                if stop_requested():
                    return last_exit_code
                survivor = find_live_session_copilot(
                    session_id,
                    exclude_pid=exited_pid,
                    min_birth_filetime=min_birth,
                    session_state_root=session_state_root,
                    inspect_process=inspector,
                )
                if survivor is not None:
                    break
        if survivor is None:
            return last_exit_code
        pid, expected_birth = survivor
        if on_survivor is not None:
            on_survivor(pid, expected_birth)
        handle = _open_verified_windows_handle(pid, expected_birth) if use_native_handle else None
        if use_native_handle and handle is None:
            # Survivor exited or became unopenable before handle retention;
            # never fabricate a clean 0 exit status when status is unconfirmed.
            last_exit_code = 1
            alive_now, birth_now, image_now = inspector(pid)
            if (
                not alive_now
                or birth_now != expected_birth
                or not image_now
                or not _is_copilot_cli_image(image_now)
            ):
                await asyncio.sleep(poll_interval)
                continue
        try:
            while not stop_requested():
                if handle is not None:
                    exited = _poll_windows_handle_exit_code(handle)
                    if exited is not None:
                        last_exit_code = exited
                        break
                else:
                    alive, current_birth, image_path = inspector(pid)
                    if (
                        not alive
                        or current_birth != expected_birth
                        or not image_path
                        or not _is_copilot_cli_image(image_path)
                    ):
                        if observe_exit_code is not None:
                            observed = observe_exit_code(pid, expected_birth)
                            last_exit_code = observed if observed is not None else 1
                        else:
                            last_exit_code = 1
                        break
                await asyncio.sleep(poll_interval)
        finally:
            _close_windows_handle(handle)
    return last_exit_code
