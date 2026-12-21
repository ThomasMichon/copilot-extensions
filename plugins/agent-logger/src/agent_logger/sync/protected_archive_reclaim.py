"""Two-phase quarantine reclamation for protected cold-session archival.

Isolates a candidate live directory into a sibling ``.session-sync-reclaim``
folder outside ``session-state/`` before deleting it, keeping writer exclusion
and snapshot verification in force through every transition so concurrent
event appends or review-annotation updates are never lost.
"""

from __future__ import annotations

import os
import shutil
import stat
from contextlib import ExitStack
from pathlib import Path

from agent_logger import sessions
from agent_logger.sync import protection as _protection
from agent_logger.sync.lock import sync_lock
from agent_logger.sync.protected_archive_receipts import (
    _stat_identity,
    _stat_revision,
    has_unresolved_live_projection,
)
from agent_logger.sync.provenance import existing_real_directory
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


def _restore_quarantine(quarantine: Path, session_dir: Path) -> None:
    """Move a quarantined session back to *session_dir* if no replacement appeared."""
    if not os.path.lexists(_fs._windows_extended_path(session_dir)):
        try:
            os.rename(
                _fs._windows_extended_path(quarantine),
                _fs._windows_extended_path(session_dir),
            )
        except OSError:
            pass


def _demote_and_restore(verified_path: Path, hold_path: Path, session_dir: Path) -> None:
    """Demote ``verified.*`` back to ``hold.*`` (never swept) and restore when safe."""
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
    _restore_quarantine(target, session_dir)


def _has_any_essential_member(directory: Path) -> bool:
    """Whether *directory* still contains any essential session member (fail-closed)."""
    from agent_logger.sync.protected_archive import _iter_essential_source_entries

    try:
        return bool(_iter_essential_source_entries(directory))
    except (OSError, ValueError):
        return True


def _remove_nonessential_tree(root: Path) -> bool:
    """Remove only non-essential files and empty directories under *root*.

    Never unlinks an essential member (even if one arrives concurrently during
    cleanup) and removes directories only with ``os.rmdir``, so any newly
    arrived essential file keeps its directory non-empty and survives intact.
    """
    if not root.exists():
        return True
    root_io = Path(_fs._windows_extended_path(root))
    for dirpath, dirnames, filenames in os.walk(
        str(root_io), topdown=False, followlinks=False,
    ):
        current = Path(dirpath)
        rel_dir = current.relative_to(root_io)
        for name in filenames:
            rel = (rel_dir / name).as_posix() if rel_dir != Path(".") else name
            if _protection.is_essential_member(rel):
                return False
            try:
                os.unlink(str(current / name))
            except OSError:
                pass
        for name in dirnames:
            child = current / name
            try:
                os.rmdir(str(child))
            except OSError:
                pass
    if _has_any_essential_member(root):
        return False
    try:
        os.rmdir(_fs._windows_extended_path(root))
    except OSError:
        return False
    return not root.exists()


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
    """Clear read-only bits before deletion while detecting any live mutation."""
    from agent_logger.sync.protected_archive import verify_essential_snapshot

    require_disposable_tree(session_dir)
    if not verify_essential_snapshot(session_dir, expected):
        return None
    updated = dict(expected)

    def _clear_readonly(path: Path, rel_member: str | None) -> bool:
        if path.is_symlink():
            return True
        try:
            before = _fs._lstat(path)
        except OSError:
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
    for path in session_dir.rglob("*"):
        rel = path.relative_to(session_dir).as_posix()
        rel_member = rel if rel in updated else None
        if not _clear_readonly(path, rel_member):
            return None
    return updated if verify_essential_snapshot(session_dir, updated) else None


def _restore_staged_essential_members(
    staged_root: Path, verified_path: Path, moved: list[str],
) -> None:
    """Move every previously staged essential member back into *verified_path*."""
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
    shutil.rmtree(staged_root, ignore_errors=True)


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
    shutil.rmtree(staged_root, ignore_errors=True)
    return not staged_root.exists(), False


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
            removed_essential, mutated = _stage_and_commit_essential_removal(
                verified_path, staged_path, verified,
            )
            if mutated:
                _demote_and_restore(verified_path, hold_path, session_dir)
                return None
            if not removed_essential:
                if verify_essential_snapshot(verified_path, verified):
                    _demote_and_restore(verified_path, hold_path, session_dir)
                return False
        except BaseException:
            if os.path.lexists(_fs._windows_extended_path(verified_path)):
                _demote_and_restore(verified_path, hold_path, session_dir)
            elif os.path.lexists(_fs._windows_extended_path(hold_path)):
                _restore_quarantine(hold_path, session_dir)
            raise

    if not _remove_nonessential_tree(verified_path):
        if _has_any_essential_member(verified_path):
            _demote_and_restore(verified_path, hold_path, session_dir)
        return False
    try:
        reclaim_root.rmdir()
    except OSError:
        pass
    return True
