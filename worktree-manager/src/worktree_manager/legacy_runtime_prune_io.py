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
from dataclasses import dataclass, field
from pathlib import Path

from .footprint_migration_copy import classify, first_indirect, indirect
from .footprint_migration_processes import Enumerator, ProcessInfo

_SCAN_CHECK_INTERVAL = 64
VENDORED_TOOL_FILES = frozenset({"uv", "uvx", "uv.exe", "uvx.exe"})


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
    _linux_proc_meta: dict[int, tuple[str | None, dict[str, str] | None]] = field(
        default_factory=dict
    )

    def processes(self) -> list[ProcessInfo] | None:
        """Lazily snapshot running processes once per pass within ``self.deadline``."""
        if self._processes_failed or self.expired():
            return None
        if self._processes_cache is None:
            try:
                if self.process_enumerator is not None:
                    self._processes_cache = list(self.process_enumerator())
                else:
                    from .legacy_runtime_prune_refs import _bounded_enumerate_processes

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
    # Support both direct venv roots (bin/python, lib64) and nested slot
    # layouts (<slot>/.venv/bin/python, <slot>/.venv/lib64).
    if len(rel) >= 2 and rel[0] in (".venv", "venv"):
        rel = rel[1:]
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


def _stat_fingerprint(paths: tuple[Path, ...]) -> tuple[tuple[int, int, int, int] | None, ...] | None:
    """Capture O(1) lstat metadata for ``paths``; returns ``None`` on unexpected OSError."""
    result: list[tuple[int, int, int, int] | None] = []
    for path in paths:
        try:
            st = path.lstat()
        except FileNotFoundError:
            result.append(None)
        except OSError:
            return None
        else:
            result.append((st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns))
    return tuple(result)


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

