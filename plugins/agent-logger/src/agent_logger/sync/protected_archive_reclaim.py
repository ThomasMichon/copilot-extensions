"""Two-phase quarantine reclamation for protected cold-session archival.

Isolates a candidate live directory into a sibling ``.session-sync-reclaim``
folder outside ``session-state/`` before deleting it, keeping writer exclusion
and snapshot verification in force through every transition so concurrent
event appends or review-annotation updates are never lost.
"""

from __future__ import annotations

import ctypes
import errno
import os
import signal
import stat
import sys
import threading
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from agent_logger import sessions
from agent_logger.sync import protection as _protection
from agent_logger.sync.lock import sync_lock
from agent_logger.sync.protected_archive_receipts import (
    _stat_identity,
    _stat_revision,
    has_unresolved_live_projection,
)
from agent_logger.sync.provenance import (
    existing_real_directory,
    is_link_or_reparse,
)
from agent_logger.sync.targets import filesystem as _fs
from agent_logger.sync.worktree_state_preservation import require_disposable_tree

RECLAIM_QUARANTINE_DIR = ".session-sync-reclaim"
_QUARANTINE_HOLD_PREFIX = "hold."
_QUARANTINE_VERIFIED_PREFIX = "verified."
_QUARANTINE_STAGED_PREFIX = "staged."

SourceSnapshot = dict[str, tuple[int, int, int, int, int]]


def _has_active_session_lock(session_dir: Path) -> bool:
    """Whether *session_dir* contains an active CLI ``inuse.*`` marker."""
    try:
        with os.scandir(_fs._windows_extended_path(session_dir)) as entries:
            for entry in entries:
                if entry.name.casefold().startswith("inuse."):
                    return True
    except OSError:
        return True
    return False


def _try_acquire_annotation_lock(session_dir: Path) -> bool:
    """Probe the non-blocking review-annotation lock to detect active writers."""
    lock_path = session_dir / f"{sessions.REVIEW_ANNOTATIONS_MEMBER}.lock"
    if not os.path.lexists(_fs._windows_extended_path(lock_path)):
        return True
    try:
        with sync_lock(lock_path, timeout=0) as acquired:
            return acquired
    except OSError:
        return False


def _restore_quarantine(
    quarantine: Path,
    session_dir: Path,
    *,
    required_members: set[str] | None = None,
) -> None:
    """Move a quarantined session back to *session_dir* only if complete and safe.

    Never restores an incomplete live directory that lacks expected essential
    members (which would shadow the complete verified archive under live-first
    readback); any incomplete tree stays safely under ``hold.*`` for recovery.
    """
    if required_members is not None:
        for member in required_members:
            candidate = quarantine / member
            try:
                mode = _fs._lstat(candidate).st_mode
            except OSError:
                return
            if is_link_or_reparse(candidate, mode) or not stat.S_ISREG(mode):
                return
    if not os.path.lexists(_fs._windows_extended_path(session_dir)):
        try:
            os.rename(
                _fs._windows_extended_path(quarantine),
                _fs._windows_extended_path(session_dir),
            )
        except OSError:
            pass


def _demote_to_hold(verified_path: Path, hold_path: Path) -> None:
    """Demote ``verified.*`` back to ``hold.*`` without restoring to ``session-state/``."""
    if os.path.lexists(_fs._windows_extended_path(verified_path)):
        try:
            os.rename(
                _fs._windows_extended_path(verified_path),
                _fs._windows_extended_path(hold_path),
            )
        except OSError:
            pass


def _demote_and_restore(
    verified_path: Path,
    hold_path: Path,
    session_dir: Path,
    *,
    required_members: set[str] | None = None,
) -> None:
    """Demote ``verified.*`` back to ``hold.*`` (never swept) and restore when complete."""
    target = verified_path
    if os.path.lexists(_fs._windows_extended_path(verified_path)):
        try:
            os.rename(
                _fs._windows_extended_path(verified_path),
                _fs._windows_extended_path(hold_path),
            )
            target = hold_path
        except OSError:
            target = verified_path
    _restore_quarantine(target, session_dir, required_members=required_members)


def count_quarantined_reclaim_entries(dest: Path, budget: int) -> tuple[int, bool]:
    """Count retained recovery trees under ``<dest>/.session-sync-reclaim/``."""
    reclaim_root = dest / RECLAIM_QUARANTINE_DIR
    if not os.path.lexists(_fs._windows_extended_path(reclaim_root)):
        return 0, False
    try:
        real_root = existing_real_directory(reclaim_root)
    except OSError:
        return 1, False
    if real_root is None:
        return 1, False
    count = 0
    try:
        with os.scandir(_fs._windows_extended_path(real_root)) as entries:
            for entry in entries:
                budget -= 1
                if budget < 0:
                    return count, True
                name = entry.name
                if name.startswith((_QUARANTINE_HOLD_PREFIX, _QUARANTINE_STAGED_PREFIX)):
                    count += 1
                elif name.startswith(_QUARANTINE_VERIFIED_PREFIX) and _has_any_essential_member(
                    real_root / name
                ):
                    count += 1
    except OSError:
        return max(count, 1), False
    return count, False


def probe_exclusive_reclamation_supported(directory: Path) -> bool:
    """Whether this platform/filesystem supports kernel-exclusive file reclamation.

    - Windows: always ``True`` (``CreateFileW`` with ``dwShareMode=0``).
    - Linux: ``True`` when on the main thread (so ``SIGIO`` lease-break
      notifications can be handled safely) and ``F_SETLEASE(F_WRLCK)`` is
      supported on *directory*'s filesystem.
    - Other POSIX (e.g. macOS): ``False`` (archive-only idempotent path).
    """
    if os.name == "nt":
        return True
    if sys.platform != "linux":
        return False
    if threading.current_thread() is not threading.main_thread():
        return False
    import fcntl

    f_setlease: int | None = getattr(fcntl, "F_SETLEASE", None)
    f_wrlck: int | None = getattr(fcntl, "F_WRLCK", None)
    sigio: int | None = getattr(signal, "SIGIO", None)
    if f_setlease is None or f_wrlck is None or sigio is None:
        return False
    probe_dir = directory if directory.is_dir() else directory.parent
    if not probe_dir.is_dir():
        return False
    probe_path = probe_dir / f".reclaim-lease-probe.{_fs.short_unique_id()}.tmp"
    prev_handler = signal.getsignal(sigio)
    try:
        signal.signal(sigio, lambda _sig, _frame: None)
    except (OSError, ValueError):
        return False
    fd = -1
    try:
        fd = os.open(probe_path, os.O_CREAT | os.O_EXCL | os.O_RDONLY, 0o600)
        fcntl.fcntl(fd, f_setlease, f_wrlck)
        return True
    except OSError:
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            probe_path.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            signal.signal(sigio, prev_handler)
        except (OSError, ValueError):
            pass


def _has_any_essential_member(directory: Path) -> bool:
    """Whether *directory* still contains any essential session member (fail-closed)."""
    from agent_logger.sync.protected_archive import _iter_essential_source_entries

    try:
        return bool(_iter_essential_source_entries(directory))
    except (OSError, ValueError):
        return True


def _rmdir_empty_tree(root: Path) -> bool:
    """Remove only empty directories under *root* without deleting any file."""
    if not os.path.lexists(_fs._windows_extended_path(root)):
        return True
    dirs: list[Path] = []
    pending: list[Path] = [root]
    while pending:
        current = pending.pop()
        try:
            mode = _fs._lstat(current).st_mode
        except OSError:
            return False
        if is_link_or_reparse(current, mode) or not stat.S_ISDIR(mode):
            return False
        dirs.append(current)
        try:
            with os.scandir(_fs._windows_extended_path(current)) as entries:
                for entry in entries:
                    child = current / entry.name
                    try:
                        child_mode = _fs._lstat(child).st_mode
                    except OSError:
                        return False
                    if not is_link_or_reparse(child, child_mode) and stat.S_ISDIR(child_mode):
                        pending.append(child)
        except OSError:
            return False
    for directory in reversed(dirs):
        try:
            os.rmdir(_fs._windows_extended_path(directory))
        except OSError:
            return False
    return not os.path.lexists(_fs._windows_extended_path(root))


def _remove_nonessential_tree(root: Path) -> bool:
    """Remove only non-essential files and empty directories under *root*.

    Uses link/reparse-aware ``os.scandir`` traversal so Windows directory
    junctions and symlinks are never descended (only the link entry itself is
    removed). Never unlinks an essential member, and removes directories only
    with ``os.rmdir`` so any newly arrived essential file survives intact.
    """
    if not os.path.lexists(_fs._windows_extended_path(root)):
        return True
    try:
        root_mode = _fs._lstat(root).st_mode
    except OSError:
        return False
    if is_link_or_reparse(root, root_mode) or not stat.S_ISDIR(root_mode):
        return False

    dirs: list[Path] = []
    pending: list[tuple[Path, str]] = [(root, "")]
    while pending:
        current, prefix = pending.pop()
        dirs.append(current)
        try:
            with os.scandir(_fs._windows_extended_path(current)) as entries:
                names = [entry.name for entry in entries]
        except OSError:
            return False
        for name in names:
            rel = f"{prefix}/{name}" if prefix else name
            child = current / name
            try:
                child_mode = _fs._lstat(child).st_mode
            except FileNotFoundError:
                continue
            except OSError:
                return False
            if is_link_or_reparse(child, child_mode):
                # Never descend into symlinks or Windows directory junctions;
                # remove only the reparse entry itself.
                child_io = _fs._windows_extended_path(child)
                if stat.S_ISDIR(child_mode) and os.name == "nt":
                    try:
                        os.rmdir(child_io)
                    except OSError:
                        pass
                else:
                    try:
                        os.unlink(child_io)
                    except OSError:
                        pass
                continue
            if stat.S_ISDIR(child_mode):
                if _protection.is_essential_member(rel):
                    return False
                pending.append((child, rel))
                continue
            if _protection.is_essential_member(rel):
                return False
            try:
                os.unlink(_fs._windows_extended_path(child))
            except OSError:
                pass
    if _has_any_essential_member(root):
        return False
    for directory in reversed(dirs):
        try:
            os.rmdir(_fs._windows_extended_path(directory))
        except OSError:
            return False
    return not os.path.lexists(_fs._windows_extended_path(root))


def sweep_reclaim_quarantine(reclaim_root: Path) -> None:
    """Retry deletion ONLY of ``verified.*`` leftovers with zero essential files.

    Unverified ``hold.*`` trees, ``staged.*`` trees, and any ``verified.*``
    directory still holding essential history are retained for recovery and
    never deleted by this sweep.
    """
    if not os.path.lexists(_fs._windows_extended_path(reclaim_root)):
        return
    try:
        real_root = existing_real_directory(reclaim_root)
    except OSError:
        return
    if real_root is None:
        return
    try:
        with os.scandir(_fs._windows_extended_path(real_root)) as entries:
            names = [entry.name for entry in entries]
    except OSError:
        return
    for name in names:
        if not name.startswith(_QUARANTINE_VERIFIED_PREFIX):
            continue
        candidate = real_root / name
        if _has_any_essential_member(candidate):
            continue
        _remove_nonessential_tree(candidate)
    try:
        real_root.rmdir()
    except OSError:
        pass


def _prepare_removable_and_track_snapshot(
    session_dir: Path, expected: SourceSnapshot,
) -> SourceSnapshot | None:
    """Clear read-only bits without traversing symlinks or Windows junctions."""
    from agent_logger.sync.protected_archive import verify_essential_snapshot

    require_disposable_tree(session_dir)
    if not verify_essential_snapshot(session_dir, expected):
        return None
    updated = dict(expected)

    def _clear_readonly(path: Path, rel_member: str | None) -> bool:
        try:
            before = _fs._lstat(path)
        except OSError:
            return rel_member is None
        if is_link_or_reparse(path, before.st_mode):
            return rel_member is None
        add = stat.S_IWUSR | stat.S_IRUSR | (stat.S_IXUSR if stat.S_ISDIR(before.st_mode) else 0)
        if (before.st_mode | add) == before.st_mode:
            return True
        if rel_member is not None and _stat_identity(before) != updated[rel_member][:4]:
            return False
        try:
            os.chmod(_fs._windows_extended_path(path), before.st_mode | add)
        except OSError:
            pass
        if rel_member is not None:
            try:
                after = _fs._lstat(path)
            except OSError:
                return False
            if _stat_identity(after) != updated[rel_member][:4]:
                return False
            updated[rel_member] = _stat_revision(after)
        return True

    if not _clear_readonly(session_dir, None):
        return None
    pending: list[tuple[Path, str]] = [(session_dir, "")]
    while pending:
        current, prefix = pending.pop()
        try:
            with os.scandir(_fs._windows_extended_path(current)) as entries:
                names = [entry.name for entry in entries]
        except OSError:
            return None
        for name in names:
            rel = f"{prefix}/{name}" if prefix else name
            child = current / name
            try:
                child_mode = _fs._lstat(child).st_mode
            except FileNotFoundError:
                if rel in updated:
                    return None
                continue
            except OSError:
                return None
            if is_link_or_reparse(child, child_mode):
                if rel in updated:
                    return None
                continue
            rel_member = rel if rel in updated else None
            if not _clear_readonly(child, rel_member):
                return None
            if stat.S_ISDIR(child_mode):
                pending.append((child, rel))
    return updated if verify_essential_snapshot(session_dir, updated) else None


def _restore_staged_essential_members(
    staged_root: Path, verified_path: Path, moved: list[str],
) -> None:
    """Move every staged essential member back into *verified_path*, preserving failures.

    Never deletes unrestored files: if a destination was recreated or a rename
    fails, the staged file remains intact inside *staged_root* for recovery,
    and only empty directories are pruned.
    """
    for member in reversed(moved):
        src = staged_root / member
        dst = verified_path / member
        if os.path.lexists(_fs._windows_extended_path(src)) and not os.path.lexists(
            _fs._windows_extended_path(dst)
        ):
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.rename(
                    _fs._windows_extended_path(src),
                    _fs._windows_extended_path(dst),
                )
            except OSError:
                pass
    _rmdir_empty_tree(staged_root)


def _commit_staged_windows(
    staged_root: Path,
    verified_path: Path,
    verified: SourceSnapshot,
    moved: list[str],
) -> tuple[bool, bool]:
    """All-or-nothing kernel-exclusive commit on Windows (``dwShareMode=0``).

    Acquires an exclusive handle (``dwShareMode=0``) on every staged essential
    file simultaneously before marking any file for deletion with
    ``FileDispositionInfo``. Any open writer handle blocks open immediately
    with zero files deleted; if marking fails mid-way, every prior disposition
    flag is cleared before closing handles so rollback is 100% lossless.
    """
    from ctypes import wintypes

    win_dll: Any = getattr(ctypes, "WinDLL")
    kernel32: Any = win_dll("kernel32", use_last_error=True)
    generic_read = 0x80000000
    delete_access = 0x00010000
    open_existing = 3
    file_attribute_normal = 0x80
    file_attribute_directory = 0x10
    file_attribute_reparse_point = 0x400
    file_flag_open_reparse_point = 0x00200000
    file_disposition_info = 4
    invalid_handle = wintypes.HANDLE(-1).value

    class _FileTime(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _ByHandleFileInfo(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", _FileTime),
            ("ftLastAccessTime", _FileTime),
            ("ftLastWriteTime", _FileTime),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    class _DispositionInfo(ctypes.Structure):
        _fields_ = [("DeleteFile", ctypes.c_ubyte)]

    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    get_info = kernel32.GetFileInformationByHandle
    get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ByHandleFileInfo)]
    get_info.restype = wintypes.BOOL
    set_info = kernel32.SetFileInformationByHandle
    set_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    set_info.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    handles: list[int] = []
    marked: list[int] = []
    try:
        for member in moved:
            target = staged_root / member
            handle = int(
                create_file(
                    _fs._windows_extended_path(target),
                    generic_read | delete_access,
                    0,  # dwShareMode=0: exclusive kernel writer exclusion
                    None,
                    open_existing,
                    file_attribute_normal | file_flag_open_reparse_point,
                    None,
                )
            )
            if handle == invalid_handle:
                return False, True
            handles.append(handle)
            info = _ByHandleFileInfo()
            if not get_info(handle, ctypes.byref(info)):
                return False, True
            if info.dwFileAttributes & (file_attribute_directory | file_attribute_reparse_point):
                return False, True
            size = (info.nFileSizeHigh << 32) | info.nFileSizeLow
            ft = (info.ftLastWriteTime.dwHighDateTime << 32) | info.ftLastWriteTime.dwLowDateTime
            mtime_ns = (ft - 116444736000000000) * 100
            expected_size, expected_mtime_ns = verified[member][2], verified[member][3]
            if size != expected_size or mtime_ns != expected_mtime_ns:
                return False, True

        mark_on = _DispositionInfo(1)
        for handle in handles:
            if not set_info(handle, file_disposition_info, ctypes.byref(mark_on), ctypes.sizeof(mark_on)):
                mark_off = _DispositionInfo(0)
                for prev in marked:
                    set_info(prev, file_disposition_info, ctypes.byref(mark_off), ctypes.sizeof(mark_off))
                return False, True
            marked.append(handle)
    finally:
        for handle in handles:
            close_handle(handle)

    if len(marked) != len(moved):
        _restore_staged_essential_members(staged_root, verified_path, moved)
        return False, True
    return _rmdir_empty_tree(staged_root), False


def _commit_staged_posix_with_leases(
    staged_root: Path,
    verified_path: Path,
    verified: SourceSnapshot,
    moved: list[str],
) -> tuple[bool, bool] | None:
    """Kernel-exclusive commit via Linux ``F_SETLEASE(F_WRLCK)`` with ``SIGIO`` handling.

    Installs a scoped ``SIGIO`` handler before taking any write lease so a
    competing ``open()`` can never terminate the sync process; detects lease
    revocation via both the signal flag and ``F_GETLEASE`` before unlinking.
    Returns ``None`` when leases or signal handling are unavailable on this
    thread/filesystem.
    """
    if sys.platform != "linux":
        return None
    if threading.current_thread() is not threading.main_thread():
        return None
    import fcntl

    f_setlease: int | None = getattr(fcntl, "F_SETLEASE", None)
    f_getlease: int | None = getattr(fcntl, "F_GETLEASE", None)
    f_wrlck: int | None = getattr(fcntl, "F_WRLCK", None)
    f_unlck: int | None = getattr(fcntl, "F_UNLCK", None)
    sigio: int | None = getattr(signal, "SIGIO", None)
    if (
        f_setlease is None
        or f_getlease is None
        or f_wrlck is None
        or f_unlck is None
        or sigio is None
    ):
        return None

    lease_broken = False

    def _on_lease_break(_signum: int, _frame: object) -> None:
        nonlocal lease_broken
        lease_broken = True

    prev_handler = signal.getsignal(sigio)
    try:
        signal.signal(sigio, _on_lease_break)
    except (OSError, ValueError):
        return None

    fds: list[tuple[str, int]] = []
    backup_root = staged_root.with_name(f"{staged_root.name}.bak")
    backed_up: list[str] = []
    unlinked: list[str] = []
    try:
        for member in moved:
            if lease_broken:
                _restore_staged_essential_members(staged_root, verified_path, moved)
                return False, True
            target = staged_root / member
            try:
                fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            except OSError:
                _restore_staged_essential_members(staged_root, verified_path, moved)
                return False, True
            fds.append((member, fd))
            try:
                fcntl.fcntl(fd, f_setlease, f_wrlck)
            except OSError as exc:
                if exc.errno == errno.EAGAIN:
                    # EAGAIN means another open file descriptor exists on this inode!
                    _restore_staged_essential_members(staged_root, verified_path, moved)
                    return False, True
                if exc.errno in (
                    errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, errno.EPERM, errno.EACCES,
                ):
                    return None
                _restore_staged_essential_members(staged_root, verified_path, moved)
                return False, True
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or _stat_identity(info) != verified[member][:4]:
                _restore_staged_essential_members(staged_root, verified_path, moved)
                return False, True

        # Keep a durable hardlink in backup_root while unlinking staged_root so
        # if a writer blocks on our lease across os.unlink, we restore the path
        # BEFORE releasing F_UNLCK and the writer's bytes land on disk intact.
        backup_root.mkdir(parents=True, exist_ok=True)
        for member, _fd in fds:
            bak = backup_root / member
            bak.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(staged_root / member, bak)
            except OSError:
                for prev in backed_up:
                    try:
                        os.unlink(backup_root / prev)
                    except OSError:
                        pass
                _rmdir_empty_tree(backup_root)
                _restore_staged_essential_members(staged_root, verified_path, moved)
                return False, True
            backed_up.append(member)

        def _rollback_leases() -> tuple[bool, bool]:
            unlinked_set = set(unlinked)
            for m in reversed(backed_up):
                bak_p = backup_root / m
                tgt_p = staged_root / m
                if m in unlinked_set:
                    if os.path.lexists(bak_p) and not os.path.lexists(tgt_p):
                        tgt_p.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            os.rename(bak_p, tgt_p)
                        except OSError:
                            pass
                elif os.path.lexists(bak_p):
                    try:
                        os.unlink(bak_p)
                    except OSError:
                        pass
            _rmdir_empty_tree(backup_root)
            _restore_staged_essential_members(staged_root, verified_path, moved)
            return False, True

        if lease_broken or any(fcntl.fcntl(fd, f_getlease) != f_wrlck for _m, fd in fds):
            return _rollback_leases()

        for member, fd in fds:
            if lease_broken or fcntl.fcntl(fd, f_getlease) != f_wrlck:
                return _rollback_leases()
            try:
                os.unlink(staged_root / member)
            except OSError:
                return _rollback_leases()
            unlinked.append(member)

        # Post-unlink lease check: if a competing opener blocked on our lease
        # right across os.unlink, restore every pathname from backup_root BEFORE
        # finally releases F_UNLCK so the opener's writes remain recoverable.
        if lease_broken or any(fcntl.fcntl(fd, f_getlease) != f_wrlck for _m, fd in fds):
            return _rollback_leases()

        # Every staged pathname is gone and every lease remained unbroken: now
        # remove backup hardlinks while leases stay held.
        for member, fd in fds:
            if lease_broken or fcntl.fcntl(fd, f_getlease) != f_wrlck:
                # Preserve remaining backups in backup_root for recovery rather
                # than deleting an inode a blocked opener is about to write to.
                return False, True
            try:
                os.unlink(backup_root / member)
            except OSError:
                return False, True
    finally:
        for _member, fd in fds:
            try:
                fcntl.fcntl(fd, f_setlease, f_unlck)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            signal.signal(sigio, prev_handler)
        except (OSError, ValueError):
            pass
    _rmdir_empty_tree(backup_root)
    return _rmdir_empty_tree(staged_root), False


def _commit_staged_essential_members(
    staged_root: Path,
    verified_path: Path,
    verified: SourceSnapshot,
    moved: list[str],
) -> tuple[bool, bool]:
    """Commit deletion of staged essential members with OS writer exclusion.

    - Windows: exclusive ``CreateFileW(dwShareMode=0)`` + all-or-nothing
      ``FileDispositionInfo`` (zero files deleted if any handle is open or
      any member changed).
    - Linux: exclusive ``fcntl(F_SETLEASE, F_WRLCK)`` across every staged
      essential inode (immediately rejects any open reader/writer handle
      with ``EAGAIN`` before unlinking anything).
    - Other POSIX / non-lease filesystems where kernel writer exclusion cannot
      be established: fail closed and retain the live session intact rather
      than risking an unexcluded open-handle append race.
    """
    if os.name == "nt":
        committed, mutated = _commit_staged_windows(staged_root, verified_path, verified, moved)
        if mutated:
            _restore_staged_essential_members(staged_root, verified_path, moved)
        return committed, mutated

    lease_result = _commit_staged_posix_with_leases(staged_root, verified_path, verified, moved)
    if lease_result is not None:
        return lease_result

    # Kernel open-writer exclusion could not be established on this filesystem:
    # restore every staged member losslessly and retain the live directory.
    _restore_staged_essential_members(staged_root, verified_path, moved)
    return False, True


def _stage_and_commit_essential_removal(
    verified_path: Path,
    staged_root: Path,
    verified: SourceSnapshot,
) -> tuple[bool, bool]:
    """Reversibly move all verified essential members to *staged_root*, then commit.

    Returns ``(committed, mutated)``. If any essential member mutates during
    the move OR any unexpected essential member (such as a newly rotated
    ``events.<n>.jsonl``) arrives in *verified_path*, every moved member is
    restored back into *verified_path* losslessly and ``(False, True)`` is
    returned without deleting any history.
    """
    from agent_logger.sync.protected_archive import verify_essential_snapshot

    if not verify_essential_snapshot(verified_path, verified):
        return False, True

    staged_root.mkdir(parents=True, exist_ok=True)
    moved: list[str] = []
    try:
        for member, expected_rev in verified.items():
            src = verified_path / member
            dst = staged_root / member
            try:
                current = _fs._lstat(src)
            except FileNotFoundError:
                _restore_staged_essential_members(staged_root, verified_path, moved)
                return False, True
            except OSError:
                _restore_staged_essential_members(staged_root, verified_path, moved)
                return False, False
            if _stat_revision(current) != expected_rev:
                _restore_staged_essential_members(staged_root, verified_path, moved)
                return False, True
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.rename(
                    _fs._windows_extended_path(src),
                    _fs._windows_extended_path(dst),
                )
            except OSError:
                _restore_staged_essential_members(staged_root, verified_path, moved)
                return False, False
            moved.append(member)
            # Re-check revision right after move (size/mtime must still match;
            # on POSIX rename updates ctime on some filesystems, so compare
            # cross-API identity + verify no write occurred).
            try:
                after_move = _fs._lstat(dst)
            except OSError:
                _restore_staged_essential_members(staged_root, verified_path, moved)
                return False, True
            if _stat_identity(after_move) != expected_rev[:4]:
                _restore_staged_essential_members(staged_root, verified_path, moved)
                return False, True

        # Reject if any unexpected essential member (e.g. a new events.<n>.jsonl)
        # arrived in verified_path during the move loop.
        if _has_any_essential_member(verified_path):
            _restore_staged_essential_members(staged_root, verified_path, moved)
            return False, True

        # Final re-check of every staged essential member right before commit.
        for member, expected_rev in verified.items():
            try:
                staged_info = _fs._lstat(staged_root / member)
            except OSError:
                _restore_staged_essential_members(staged_root, verified_path, moved)
                return False, True
            if _stat_identity(staged_info) != expected_rev[:4]:
                _restore_staged_essential_members(staged_root, verified_path, moved)
                return False, True
    except BaseException:
        _restore_staged_essential_members(staged_root, verified_path, moved)
        raise

    # Commit point: all expected essential members are isolated and verified,
    # and zero essential members remain in verified_path.
    return _commit_staged_essential_members(staged_root, verified_path, verified, moved)


def reclaim_session_if_unchanged(
    session_dir: Path,
    expected: SourceSnapshot,
    *,
    machine_root: Path | None = None,
    session_id: str | None = None,
    protection: _protection.ProtectionSettings | None = None,
) -> bool | None:
    """Isolate *session_dir* via two-phase quarantine rename, verify, then remove.

    Returns ``None`` if any concurrent writer or mutation is detected (leaving
    the live session intact with all essential members preserved, or retained
    under ``hold.*``), ``True`` when the directory is fully removed, or
    ``False`` when non-essential cleanup could not complete.
    """
    from agent_logger.sync.protected_archive import verify_essential_snapshot

    if not session_dir.exists():
        return True
    try:
        require_disposable_tree(session_dir)
    except OSError:
        return False
    if _has_active_session_lock(session_dir) or not _try_acquire_annotation_lock(session_dir):
        return None
    if not verify_essential_snapshot(session_dir, expected):
        return None

    quarantine_parent = session_dir.parent.parent
    try:
        reclaim_root = _fs._ensure_relative_directory(
            quarantine_parent, Path(RECLAIM_QUARANTINE_DIR),
        )
    except OSError:
        return False
    sweep_reclaim_quarantine(reclaim_root)
    reclaim_root.mkdir(exist_ok=True)
    nonce = _fs.short_unique_id()
    hold_path = reclaim_root / f"{_QUARANTINE_HOLD_PREFIX}{session_dir.name}.{nonce}.tmp"
    verified_path = reclaim_root / f"{_QUARANTINE_VERIFIED_PREFIX}{session_dir.name}.{nonce}.tmp"
    staged_path = reclaim_root / f"{_QUARANTINE_STAGED_PREFIX}{session_dir.name}.{nonce}.tmp"
    try:
        os.rename(
            _fs._windows_extended_path(session_dir),
            _fs._windows_extended_path(hold_path),
        )
    except OSError:
        return None

    with ExitStack() as lock_stack:
        try:
            if os.name != "nt":
                lock_path = hold_path / f"{sessions.REVIEW_ANNOTATIONS_MEMBER}.lock"
                if os.path.lexists(lock_path):
                    acquired = lock_stack.enter_context(sync_lock(lock_path, timeout=0))
                    if not acquired:
                        _restore_quarantine(hold_path, session_dir)
                        return None
            elif not _try_acquire_annotation_lock(hold_path):
                _restore_quarantine(hold_path, session_dir)
                return None

            if _has_active_session_lock(hold_path):
                _restore_quarantine(hold_path, session_dir)
                return None
            verified = _prepare_removable_and_track_snapshot(hold_path, expected)
            if verified is None:
                _restore_quarantine(hold_path, session_dir)
                return None
            if (
                machine_root is not None
                and session_id is not None
                and protection is not None
                and has_unresolved_live_projection(
                    machine_root, session_id, protection, session_dir=hold_path,
                )
            ):
                _restore_quarantine(hold_path, session_dir)
                return None
            if not verify_essential_snapshot(hold_path, verified):
                _restore_quarantine(hold_path, session_dir)
                return None
            os.rename(
                _fs._windows_extended_path(hold_path),
                _fs._windows_extended_path(verified_path),
            )
            if _has_active_session_lock(verified_path) or not verify_essential_snapshot(
                verified_path, verified
            ):
                _demote_and_restore(verified_path, hold_path, session_dir)
                return None
            if (
                machine_root is not None
                and session_id is not None
                and protection is not None
                and has_unresolved_live_projection(
                    machine_root, session_id, protection, session_dir=verified_path,
                )
            ):
                _demote_and_restore(verified_path, hold_path, session_dir)
                return None
            required = set(verified)
            removed_essential, mutated = _stage_and_commit_essential_removal(
                verified_path, staged_path, verified,
            )
            if mutated:
                _demote_and_restore(
                    verified_path, hold_path, session_dir, required_members=required,
                )
                return None
            if not removed_essential:
                if verify_essential_snapshot(verified_path, verified):
                    _demote_and_restore(
                        verified_path, hold_path, session_dir, required_members=required,
                    )
                return False
        except BaseException:
            if os.path.lexists(_fs._windows_extended_path(verified_path)):
                _demote_and_restore(
                    verified_path, hold_path, session_dir, required_members=set(expected),
                )
            elif os.path.lexists(_fs._windows_extended_path(hold_path)):
                _restore_quarantine(
                    hold_path, session_dir, required_members=set(expected),
                )
            raise

    if not _remove_nonessential_tree(verified_path):
        if _has_any_essential_member(verified_path):
            # Post-commit arrival: keep in recovery quarantine under hold.*
            # rather than restoring a partial live directory that would shadow
            # the complete archive during live-first readback.
            _demote_to_hold(verified_path, hold_path)
        return False
    try:
        reclaim_root.rmdir()
    except OSError:
        pass
    return True
