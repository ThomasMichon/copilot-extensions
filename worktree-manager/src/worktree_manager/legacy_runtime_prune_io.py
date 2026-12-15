"""Safe, bounded filesystem, lock, and process primitives for legacy runtime pruning."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .footprint_migration_copy import classify, first_indirect, indirect
from .footprint_migration_processes import Enumerator, ProcessInfo
from .footprint_migration_state import suite_root

_SCAN_CHECK_INTERVAL = 64
VENDORED_TOOL_FILES = frozenset({"uv", "uvx", "uv.exe", "uvx.exe"})
_LAUNCHER_SUFFIXES = (".ps1", ".sh", ".cmd", ".bat", ".env", ".service", ".plist")
_MAX_LAUNCHER_BYTES = 256 * 1024
_POTENTIAL_VENV_EXE_PREFIXES = (
    "python", "py.", "py3", "uv", "pip", "agent-", "worktree-manager",
    "fleet-manager", "budget-guidance", "pwsh", "powershell", "cmd.",
    "bash", "sh.",
)


class _IndirectPathError(RuntimeError):
    """Raised when a candidate path or descendant is a symlink or reparse point."""


@dataclass(frozen=True)
class PruneSummary:
    """Structured outcome of one bounded legacy-runtime pruning pass."""

    removed: tuple[Path, ...]
    skipped: tuple[dict[str, str], ...]
    errors: tuple[dict[str, str], ...]
    budget_exhausted: bool


@dataclass
class _RunState:
    home: Path
    now: float
    monotonic: Callable[[], float]
    deadline: float
    max_entries: int
    min_age_seconds: float
    uv_on_path: Callable[[], str | None]
    process_alive: Callable[[int], bool]
    group_exists: Callable[[int], bool]
    domain_source: Callable[[], str | None]
    process_enumerator: Enumerator | None
    removed: list[Path]
    skipped: list[dict[str, str]]
    errors: list[dict[str, str]]
    budget_exhausted: bool = False
    _processes_cache: list[ProcessInfo] | None = None
    _processes_failed: bool = False

    def processes(self) -> list[ProcessInfo] | None:
        """Lazily snapshot running processes once per pass within ``self.deadline``."""
        if self._processes_failed or self.expired():
            return None
        if self._processes_cache is None:
            try:
                if self.process_enumerator is not None:
                    self._processes_cache = list(self.process_enumerator())
                else:
                    snapshot = _bounded_enumerate_processes(self)
                    if snapshot is None:
                        self._processes_failed = True
                        return None
                    self._processes_cache = snapshot
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                self._processes_failed = True
                return None
        return self._processes_cache

    def expired(self) -> bool:
        if self.monotonic() >= self.deadline:
            self.budget_exhausted = True
            return True
        return False

    def exhausted(self) -> bool:
        if len(self.removed) >= self.max_entries or self.monotonic() >= self.deadline:
            self.budget_exhausted = True
            return True
        return False

    def skip(self, path: Path, reason: str) -> None:
        self.skipped.append({"path": str(path), "reason": reason})

    def error(self, path: Path, exc: Exception) -> None:
        self.errors.append({"path": str(path), "error": f"{type(exc).__name__}: {exc}"})


def _canonical_digest(value: object) -> str:
    payload = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _default_process_domain() -> str | None:
    """Identify the local OS PID domain (matching ``agent_dispatch.managed_retention``)."""
    try:
        if sys.platform == "win32":
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Cryptography",
                access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            ) as key:
                machine, _ = winreg.QueryValueEx(key, "MachineGuid")
            if not isinstance(machine, str) or not machine:
                return None
            return _canonical_digest({"platform": "windows", "machine": machine})
        if sys.platform.startswith("linux"):
            boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
            namespace = os.readlink("/proc/self/ns/pid")
            if not boot or not re.fullmatch(r"pid:\[\d+\]", namespace):
                return None
            return _canonical_digest(
                {"platform": "linux", "boot": boot, "pid_namespace": namespace}
            )
    except OSError:
        return None
    return None


def _default_process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        access = 0x00100000 | 0x1000  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
        handle = kernel32.OpenProcess(access, False, pid)
        if not handle:
            last_error = ctypes.get_last_error()
            if last_error == 5:  # ERROR_ACCESS_DENIED -> live process owned elsewhere
                return True
            if last_error == 87:  # ERROR_INVALID_PARAMETER -> no such PID
                return False
            return True  # fail closed on unexpected Win32 error
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return int(code.value) == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno != errno.ESRCH


def _default_group_exists(pgid: int) -> bool:
    """Match ``agent_dispatch.companion._process_group_exists``, failing closed on errors."""
    if pgid <= 0:
        return True
    if sys.platform == "win32":
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno != errno.ESRCH


def _lock_fd_nonblocking(fd: int) -> bool:
    if sys.platform == "win32":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock_fd(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


@contextmanager
def _try_hold_file_lock(
    lock_path: Path, *, create: bool = True
) -> Iterator[bool]:
    """Non-blocking exclusive lock context manager on a persistent lock file.

    Never unlinks ``lock_path`` on release. Yields ``True`` when the lock is
    acquired (or when ``create=False`` and the file does not exist), ``False``
    on contention or indirect/unopenable path.
    """
    if indirect(lock_path):
        yield False
        return
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    if create:
        flags |= os.O_CREAT
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except FileNotFoundError:
        yield not create
        return
    except OSError:
        yield False
        return
    if not _lock_fd_nonblocking(fd):
        os.close(fd)
        yield False
        return
    try:
        yield True
    finally:
        _unlock_fd(fd)
        os.close(fd)


def _is_file_locked(lock_path: Path) -> bool:
    """Non-creating, non-mutating OS lock probe; fails closed on unexpected errors."""
    if indirect(lock_path):
        return True
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(lock_path), flags)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        if not _lock_fd_nonblocking(fd):
            return True
        _unlock_fd(fd)
        return False
    finally:
        os.close(fd)


def _any_lock_held(lock_dir: Path, state: _RunState | None = None) -> bool:
    if state is not None and state.expired():
        return True
    kind = classify(lock_dir)
    if kind == "missing":
        return False
    if kind != "directory":
        return True
    try:
        with os.scandir(lock_dir) as listing:
            scanned = 0
            for entry in listing:
                if state is not None and scanned % _SCAN_CHECK_INTERVAL == 0 and state.expired():
                    return True
                scanned += 1
                if not entry.name.endswith(".lock"):
                    continue
                if _is_file_locked(Path(entry.path)):
                    return True
    except OSError:
        return True
    return False


def _is_contained_ordinary(base: Path, target: Path) -> bool:
    try:
        rel = target.relative_to(base)
    except ValueError:
        return False
    if ".." in rel.parts or not rel.parts:
        return False
    try:
        if first_indirect(base, target) is not None or indirect(target):
            return False
    except (OSError, ValueError):
        return False
    return True


def _latest_mtime(path: Path, state: _RunState, *, depth: int = 1) -> float | None:
    """Bounded mtime probe; returns ``None`` conservatively on link, missing, or expiry."""
    if state.expired() or indirect(path):
        return None
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    latest = info.st_mtime
    if depth > 0 and stat.S_ISDIR(info.st_mode):
        try:
            with os.scandir(path) as listing:
                scanned = 0
                for child in listing:
                    if scanned % _SCAN_CHECK_INTERVAL == 0 and state.expired():
                        return None
                    scanned += 1
                    child_mtime = _latest_mtime(Path(child.path), state, depth=depth - 1)
                    if state.budget_exhausted:
                        return None
                    if child_mtime is not None and child_mtime > latest:
                        latest = child_mtime
        except FileNotFoundError:
            return None
    return latest


def _iter_scandir_bounded(directory: Path, state: _RunState) -> Iterator[os.DirEntry[str]]:
    """Lazily yield ``os.scandir`` entries while enforcing ``state.deadline``."""
    with os.scandir(directory) as listing:
        scanned = 0
        for entry in listing:
            if scanned % _SCAN_CHECK_INTERVAL == 0 and state.expired():
                return
            scanned += 1
            yield entry


def _is_allowed_posix_venv_link(root: Path, path: Path) -> bool:
    if sys.platform == "win32":
        return False
    try:
        rel = path.relative_to(root).parts
    except ValueError:
        return False
    if len(rel) == 1 and rel[0] == "lib64":
        try:
            return os.readlink(path) == "lib"
        except OSError:
            return False
    return len(rel) == 2 and rel[0] == "bin" and rel[1].startswith("python")


def _unlink_ordinary_file(path: Path) -> None:
    if indirect(path):
        raise _IndirectPathError(f"refusing indirect file: {path}")
    try:
        os.unlink(path)
    except PermissionError:
        if sys.platform != "win32" or indirect(path):
            raise
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        os.unlink(path)


def _rmdir_ordinary(path: Path) -> None:
    if indirect(path):
        raise _IndirectPathError(f"refusing indirect directory: {path}")
    try:
        os.rmdir(path)
    except PermissionError:
        if sys.platform != "win32" or indirect(path):
            raise
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        os.rmdir(path)


def _safe_remove_tree(
    base: Path,
    target: Path,
    state: _RunState,
    *,
    allow_posix_venv_links: bool = False,
    record_as: Path | None = None,
) -> bool:
    """Remove ``target`` bottom-up without following links, bounded by ``state.deadline``."""
    if not _is_contained_ordinary(base, target):
        state.skip(record_as or target, "indirect-path")
        return False
    if classify(target) != "directory":
        state.skip(record_as or target, "not-directory")
        return False
    try:
        orig_stat = target.lstat()
        orig_times = (orig_stat.st_atime, orig_stat.st_mtime)
    except FileNotFoundError:
        return False
    if state.expired():
        return False
    stack: list[tuple[Path, bool]] = [(target, False)]
    steps = 0
    try:
        while stack:
            current, expanded = stack.pop()
            if steps and steps % _SCAN_CHECK_INTERVAL == 0 and state.expired():
                try:
                    os.utime(target, orig_times)
                except OSError:
                    pass
                return False
            if expanded:
                _rmdir_ordinary(current)
                steps += 1
                continue
            if indirect(current):
                raise _IndirectPathError(f"refusing indirect directory: {current}")
            stack.append((current, True))
            with os.scandir(current) as listing:
                for child in listing:
                    if steps % _SCAN_CHECK_INTERVAL == 0 and state.expired():
                        try:
                            os.utime(target, orig_times)
                        except OSError:
                            pass
                        return False
                    child_path = Path(child.path)
                    if indirect(child_path):
                        if allow_posix_venv_links and _is_allowed_posix_venv_link(
                            target, child_path
                        ):
                            os.unlink(child_path)
                            steps += 1
                            continue
                        raise _IndirectPathError(f"refusing indirect descendant: {child_path}")
                    if child.is_dir(follow_symlinks=False):
                        stack.append((child_path, False))
                        steps += 1
                    else:
                        _unlink_ordinary_file(child_path)
                        steps += 1
    except _IndirectPathError:
        state.skip(record_as or target, "indirect-path")
        return False
    except OSError as exc:
        state.error(record_as or target, exc)
        return False
    state.removed.append(record_as or target)
    return True


def _safe_remove_file(base: Path, target: Path, state: _RunState) -> bool:
    if state.expired():
        return False
    if not _is_contained_ordinary(base, target):
        state.skip(target, "indirect-path")
        return False
    try:
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            state.skip(target, "not-ordinary-file")
            return False
        _unlink_ordinary_file(target)
    except FileNotFoundError:
        return False
    except _IndirectPathError:
        state.skip(target, "indirect-path")
        return False
    except OSError as exc:
        state.error(target, exc)
        return False
    state.removed.append(target)
    return True


def _remove_if_empty_dir(base: Path, directory: Path) -> None:
    if not _is_contained_ordinary(base, directory) or classify(directory) != "directory":
        return
    try:
        with os.scandir(directory) as listing:
            if next(listing, None) is not None:
                return
        _rmdir_ordinary(directory)
    except (OSError, _IndirectPathError):
        return


def _read_selector_text(path: Path) -> str | None:
    if indirect(path):
        raise _IndirectPathError(f"indirect selector: {path}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
        raise ValueError(f"invalid selector file: {path}")
    value = path.read_text(encoding="utf-8").strip()
    return value or None


def _has_external_uv(tool_dir: Path, state: _RunState) -> bool:
    raw = state.uv_on_path()
    if not raw:
        return False
    try:
        uv_path = Path(raw).resolve()
        tool_resolved = tool_dir.resolve()
    except OSError:
        return False
    if not uv_path.is_file():
        return False
    try:
        uv_path.relative_to(tool_resolved)
    except ValueError:
        return True
    return False


def _bounded_enumerate_processes(state: _RunState) -> list[ProcessInfo] | None:
    """Deadline-aware cross-platform process census; returns ``None`` on expiry or failure."""
    if state.expired():
        return None
    if sys.platform == "win32":
        import ctypes as c
        from ctypes import wintypes as w

        from .windows_daemon_observation import (
            _close,
            _native,
            _ProcessEntry,
            process_command_line,
        )

        native = _native()
        kernel = native.k
        kernel.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
        kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
        kernel.Process32FirstW.argtypes = [w.HANDLE, c.POINTER(_ProcessEntry)]
        kernel.Process32FirstW.restype = w.BOOL
        kernel.Process32NextW.argtypes = [w.HANDLE, c.POINTER(_ProcessEntry)]
        kernel.Process32NextW.restype = w.BOOL
        kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        kernel.OpenProcess.restype = w.HANDLE
        kernel.QueryFullProcessImageNameW.argtypes = [
            w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD),
        ]
        kernel.QueryFullProcessImageNameW.restype = w.BOOL

        snapshot_handle = kernel.CreateToolhelp32Snapshot(2, 0)
        if snapshot_handle == c.c_void_p(-1).value:
            return None
        entries: list[tuple[int, int, str]] = []
        try:
            entry = _ProcessEntry()
            entry.size = c.sizeof(entry)
            if not kernel.Process32FirstW(snapshot_handle, c.byref(entry)):
                return None
            while True:
                if len(entries) % _SCAN_CHECK_INTERVAL == 0 and state.expired():
                    return None
                entries.append(
                    (int(entry.pid), int(entry.parent), str(entry.name).casefold())
                )
                if not kernel.Process32NextW(snapshot_handle, c.byref(entry)):
                    break
        finally:
            _close(native, snapshot_handle)

        result: list[ProcessInfo] = []
        for idx, (pid, parent, exe_name) in enumerate(entries):
            if idx % 16 == 0 and state.expired():
                return None
            if pid in (0, 4):
                continue
            handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                last_error = c.get_last_error()
                if last_error == 87:  # ERROR_INVALID_PARAMETER -> exited
                    continue
                # On Windows, SYSTEM/PPL services (e.g. Defender, csrss) deny OpenProcess
                # while CreateToolhelp32Snapshot still supplies their executable basename.
                # Retain unreadable attribution for any unknown or Python/shell/agent binary;
                # treat unrelated OS binaries as known non-consumers by recording their basename.
                if last_error == 5 and exe_name and not exe_name.startswith(
                    _POTENTIAL_VENV_EXE_PREFIXES
                ):
                    result.append(ProcessInfo(pid, parent, exe_name, None))
                    continue
                result.append(ProcessInfo(pid, parent, None, None))
                continue
            exe: str | None = None
            try:
                size = w.DWORD(32768)
                buf = c.create_unicode_buffer(size.value)
                if kernel.QueryFullProcessImageNameW(handle, 0, buf, c.byref(size)):
                    exe = buf.value or None
            finally:
                _close(native, handle)
            try:
                command: str | None = process_command_line(pid)
            except OSError:
                command = None
            result.append(ProcessInfo(pid, parent, exe, command))
        return result

    if sys.platform.startswith("linux") and Path("/proc/self/stat").exists():
        from .footprint_migration_processes import linux_command

        my_uid = os.getuid()
        linux_result: list[ProcessInfo] = []
        try:
            with os.scandir("/proc") as listing:
                scanned = 0
                for proc_entry in listing:
                    if scanned % _SCAN_CHECK_INTERVAL == 0 and state.expired():
                        return None
                    scanned += 1
                    if not proc_entry.name.isdigit():
                        continue
                    pid = int(proc_entry.name)
                    proc_path = Path(proc_entry.path)
                    try:
                        if proc_path.lstat().st_uid != my_uid:
                            continue
                        stat_text = (proc_path / "stat").read_text(
                            encoding="utf-8", errors="replace"
                        )
                        fields = stat_text[stat_text.rindex(")") + 2 :].split()
                        parent, started = int(fields[1]), int(fields[19])
                    except (OSError, ValueError, IndexError):
                        continue
                    try:
                        proc_exe: str | None = os.readlink(proc_path / "exe")
                    except OSError:
                        proc_exe = None
                    try:
                        proc_cmd, proc_argv = linux_command((proc_path / "cmdline").read_bytes())
                    except OSError:
                        proc_cmd, proc_argv = None, None
                    linux_result.append(
                        ProcessInfo(pid, parent, proc_exe, proc_cmd, started, proc_argv)
                    )
        except OSError:
            return None
        return linux_result

    remaining = state.deadline - state.monotonic()
    if remaining <= 0:
        state.budget_exhausted = True
        return None
    try:
        completed = subprocess.run(
            ["ps", "-u", str(os.getuid()), "-ww", "-o", "pid=,ppid=,command="],
            capture_output=True,
            text=True,
            check=True,
            timeout=remaining,
        )
    except (OSError, subprocess.SubprocessError):
        if state.monotonic() >= state.deadline:
            state.budget_exhausted = True
        return None
    ps_result: list[ProcessInfo] = []
    for line in completed.stdout.splitlines():
        if state.expired():
            return None
        fields = line.split(None, 2)
        if len(fields) < 2 or not fields[0].isdigit() or not fields[1].isdigit():
            continue
        command_str = fields[2] if len(fields) > 2 else None
        ps_result.append(ProcessInfo(int(fields[0]), int(fields[1]), None, command_str))
    return ps_result


def _has_live_process_referencing_path(target: Path, state: _RunState) -> bool:
    """Fail-closed check whether any live process executes from or references ``target``."""
    processes = state.processes()
    if processes is None:
        return True
    target_norm = os.path.normcase(os.path.abspath(str(target)))
    target_slash = target_norm.replace("\\", "/")
    prefixes = (
        target_norm + os.sep,
        target_slash + "/",
    )
    for idx, proc in enumerate(processes):
        if idx % _SCAN_CHECK_INTERVAL == 0 and state.expired():
            return True
        candidates: list[str] = []
        if proc.exe:
            candidates.append(proc.exe)
        if proc.cmdline:
            candidates.append(proc.cmdline)
        if proc.argv:
            candidates.extend(proc.argv)
        if not candidates:
            # Unreadable process attribution: harmless only if the PID already exited.
            if proc.pid in (0, 4) and sys.platform == "win32":
                continue
            try:
                if state.process_alive(proc.pid):
                    return True
            except OSError:
                return True
            continue
        for text in candidates:
            folded = os.path.normcase(text)
            folded_slash = folded.replace("\\", "/")
            if (
                folded == target_norm
                or folded_slash == target_slash
                or any(p in folded or p in folded_slash for p in prefixes)
                or target_norm in folded
                or target_slash in folded_slash
            ):
                return True
    return False


def _path_referenced_by_launchers(
    app_root: Path,
    target: Path,
    extra_needles: tuple[str, ...],
    state: _RunState,
) -> bool:
    """Fail-closed check for launchers/scripts referencing ``target`` (including engine launchers)."""
    needles = (
        str(target).casefold(),
        str(target).replace("\\", "/").casefold(),
        *(needle.casefold() for needle in extra_needles),
    )
    scan_dirs = [
        app_root,
        app_root / "bin",
        app_root / "scripts",
        app_root / "engine",
        app_root / "engine" / "bin",
        app_root / "engine" / "scripts",
        suite_root(state.home) / "footprint-migration" / "legacy-shims-backups",
        state.home / ".local" / "bin",
    ]
    top_level_filtered = {app_root, app_root / "engine"}
    for directory in scan_dirs:
        if state.expired():
            return True
        if not os.path.lexists(directory):
            continue
        if not _is_contained_ordinary(state.home, directory) or classify(directory) != "directory":
            return True
        try:
            for entry in _iter_scandir_bounded(directory, state):
                path = Path(entry.path)
                if indirect(path) or not entry.is_file(follow_symlinks=False):
                    continue
                folded = entry.name.casefold()
                if directory in top_level_filtered and not folded.endswith(_LAUNCHER_SUFFIXES):
                    continue
                try:
                    info = path.lstat()
                    if info.st_size > _MAX_LAUNCHER_BYTES:
                        continue
                    text = path.read_text(encoding="utf-8", errors="ignore").casefold()
                except OSError:
                    return True
                if any(needle in text for needle in needles):
                    return True
            if state.budget_exhausted:
                return True
        except OSError:
            return True
    return False


def _tool_dir_referenced_by_launchers(
    app_root: Path, tool_dir: Path, state: _RunState
) -> bool:
    """Fail-closed check for launchers/scripts embedding ``<app_root>/tool/uv`` paths."""
    return _path_referenced_by_launchers(
        app_root, tool_dir, ("tool/uv", "tool\\uv"), state
    )


def _prune_unused_tool_dir(app_root: Path, state: _RunState) -> None:
    if state.exhausted():
        return
    tool_dir = app_root / "tool"
    if not os.path.lexists(tool_dir):
        return
    if not _is_contained_ordinary(state.home, tool_dir):
        state.skip(tool_dir, "indirect-path")
        return
    if classify(tool_dir) != "directory":
        return
    if not _has_external_uv(tool_dir, state):
        state.skip(tool_dir, "no-external-uv")
        return
    if _tool_dir_referenced_by_launchers(app_root, tool_dir, state):
        if not state.budget_exhausted:
            state.skip(tool_dir, "referenced-by-launcher")
        return
    with _try_hold_file_lock(app_root / ".install.lock", create=False) as install_ok:
        if not install_ok:
            state.skip(tool_dir, "active-install-lock")
            return
        latest = _latest_mtime(tool_dir, state)
        if latest is None or state.now - latest < state.min_age_seconds:
            return
        try:
            for entry in _iter_scandir_bounded(tool_dir, state):
                child = Path(entry.path)
                if indirect(child):
                    state.skip(tool_dir, "indirect-path")
                    return
                if not entry.is_file(follow_symlinks=False):
                    state.skip(tool_dir, "unexpected-tool-content")
                    return
                if entry.name.casefold() not in VENDORED_TOOL_FILES:
                    state.skip(tool_dir, "unexpected-tool-content")
                    return
            if state.budget_exhausted:
                return
        except OSError as exc:
            state.error(tool_dir, exc)
            return
        _safe_remove_tree(app_root, tool_dir, state)
