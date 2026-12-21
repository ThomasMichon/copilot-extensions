"""Protected cold-session archival for ``sync.session_files: essential``.

Builds verified ``tar.gz`` or ``zip`` archives containing only the essential
session projection (:func:`agent_logger.sync.protection.is_essential_member`),
streaming every selected member through :func:`~agent_logger.sync.protection.transform_file`
when ``sync.redact_secrets`` is enabled. Uncompressed metadata sidecars
(``workspace.yaml``, ``origin.json``, ``review-annotations.json``) are written
from the same projected (and, when enabled, redacted) staging tree so no raw
or non-essential bytes ever reach the archive store or hub.

Any incomplete, malformed, withheld, symlinked, or concurrently modified
essential member fails closed: no archive, sidecar, or receipt is published
and no live directory is reclaimed.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
from pathlib import Path

from agent_logger import sessions
from agent_logger.session_codecs import ArchiveMemberDigest
from agent_logger.sessions import SessionRef
from agent_logger.sync import protection as _protection
from agent_logger.sync.lock import sync_lock
from agent_logger.sync.protected_archive_receipts import (
    ARCHIVE_FORMAT_ERRORS,
    ProtectedArchiveError as ProtectedArchiveError,
    _atomic_replace_regular,
    _stat_identity,
    _stat_revision,
    forget_archive_receipt as forget_archive_receipt,
    has_unresolved_live_projection as has_unresolved_live_projection,
    has_valid_archive_receipt as has_valid_archive_receipt,
    verified_protected_archive_digests as verified_protected_archive_digests,
    verify_protected_archive as verify_protected_archive,
    write_archive_receipt as write_archive_receipt,
)
from agent_logger.sync.provenance import (
    existing_real_directory,
    is_link_or_reparse,
    open_regular_no_follow,
)
from agent_logger.sync.targets import filesystem as _fs
from agent_logger.sync.targets import protected_publication
from agent_logger.sync.targets.base import PushResult
from agent_logger.sync.worktree_state_namespace import ordinary_publication
from agent_logger.sync.worktree_state_preservation import (
    WorktreeStatePreservationError,
    require_disposable_tree,
)

_COPY_CHUNK = 1024 * 1024
_RECLAIM_QUARANTINE_DIR = ".session-sync-reclaim"
_QUARANTINE_HOLD_PREFIX = "hold."
_QUARANTINE_VERIFIED_PREFIX = "verified."
_ESSENTIAL_SUBDIRS = frozenset(
    member.split("/", 1)[0]
    for member in _protection.ESSENTIAL_SESSION_FILES
    if "/" in member
)

SourceSnapshot = dict[str, tuple[int, int, int, int, int]]


def _copy_verified_essential(
    src: Path, dst: Path, member: str, expected: tuple[int, int, int, int, int],
) -> None:
    """Copy one essential source file into staging, failing if it mutates."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        source = open_regular_no_follow(src)
    except OSError as exc:
        raise ProtectedArchiveError(f"cannot open essential member {member}: {exc}") from exc
    with source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ProtectedArchiveError(f"essential member is not a regular file: {member}")
        if _stat_identity(before) != expected[:4]:
            raise ProtectedArchiveError(f"essential member changed before staging: {member}")
        copied = 0
        with open(dst, "wb") as target:
            remaining = before.st_size
            while remaining > 0:
                chunk = source.read(min(_COPY_CHUNK, remaining))
                if not chunk:
                    raise ProtectedArchiveError(
                        f"essential member truncated during staging: {member}"
                    )
                target.write(chunk)
                copied += len(chunk)
                remaining -= len(chunk)
        after = os.fstat(source.fileno())
        if _stat_revision(after) != _stat_revision(before) or copied != before.st_size:
            raise ProtectedArchiveError(f"essential member changed during staging: {member}")
        try:
            os.utime(dst, ns=(before.st_atime_ns, before.st_mtime_ns))
        except OSError:
            pass


def _redact_verified_essential(
    src: Path,
    dst: Path,
    member: str,
    session_id: str,
    expected: tuple[int, int, int, int, int],
) -> _protection.Outcome:
    """Stream-redact one essential source file into staging, failing closed."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        source = open_regular_no_follow(src)
    except OSError as exc:
        raise ProtectedArchiveError(f"cannot open essential member {member}: {exc}") from exc
    with source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ProtectedArchiveError(f"essential member is not a regular file: {member}")
        if _stat_identity(before) != expected[:4]:
            raise ProtectedArchiveError(f"essential member changed before redaction: {member}")
        with open(dst, "wb") as target:
            try:
                outcome = _protection.transform_file(
                    member,
                    _protection.BoundedReader(source, before.st_size),
                    before.st_size,
                    target.write,
                )
            except _protection.SourceChangedError as exc:
                raise ProtectedArchiveError(
                    f"essential member changed during redaction: {member}"
                ) from exc
            after = os.fstat(source.fileno())
            if _stat_revision(after) != _stat_revision(before):
                raise ProtectedArchiveError(
                    f"essential member changed during redaction: {member}"
                )
            if not outcome.published:
                raise ProtectedArchiveError(
                    f"cannot archive {session_id}: {member} {outcome.state} [{outcome.reason}]"
                )
        stamp = before.st_mtime_ns - (1_000_000_000 if outcome.changed else 0)
        try:
            os.utime(dst, ns=(before.st_atime_ns, stamp))
        except OSError:
            pass
    return outcome


def _iter_essential_source_entries(session_dir: Path) -> list[tuple[str, Path]]:
    """Return ``(member, path)`` for every essential member under *session_dir*.

    Only inspects the root directory plus subdirectories that can hold a
    declared essential member (currently ``checkpoints/``), so large
    non-essential trees (``files/``, ``rewind-file-snapshots/``) are never
    walked. A symlink or reparse point at an essential member path fails
    closed instead of being silently dropped.
    """
    found: list[tuple[str, Path]] = []
    pending: list[tuple[Path, str]] = [(session_dir, "")]
    while pending:
        current, prefix = pending.pop()
        with os.scandir(_fs._windows_extended_path(current)) as entries:
            ordered = sorted(entries, key=lambda entry: entry.name)
        for entry in ordered:
            member = f"{prefix}/{entry.name}" if prefix else entry.name
            path = current / entry.name
            try:
                mode = _fs._lstat(path).st_mode
            except OSError as exc:
                if _protection.is_essential_member(member) or (
                    not prefix and entry.name in _ESSENTIAL_SUBDIRS
                ):
                    raise ProtectedArchiveError(
                        f"cannot inspect essential path {member}: {exc}"
                    ) from exc
                continue
            if is_link_or_reparse(path, mode):
                if _protection.is_essential_member(member) or (
                    not prefix and entry.name in _ESSENTIAL_SUBDIRS
                ):
                    raise ProtectedArchiveError(
                        f"refusing symlink or reparse point for essential path: {member}"
                    )
                continue
            if stat.S_ISDIR(mode):
                if _protection.is_essential_member(member):
                    raise ProtectedArchiveError(
                        f"essential path is a directory, not a regular file: {member}"
                    )
                if not prefix and entry.name in _ESSENTIAL_SUBDIRS:
                    pending.append((path, entry.name))
                continue
            if not stat.S_ISREG(mode):
                if _protection.is_essential_member(member):
                    raise ProtectedArchiveError(
                        f"essential path is not a regular file: {member}"
                    )
                continue
            if _protection.is_essential_member(member):
                found.append((member, path))
    return sorted(found, key=lambda item: item[0])


def snapshot_essential_source(session_dir: Path) -> SourceSnapshot:
    """Capture the full essential member inventory and file identities."""
    snapshot: SourceSnapshot = {}
    for member, path in _iter_essential_source_entries(session_dir):
        try:
            info = _fs._lstat(path)
        except OSError as exc:
            raise ProtectedArchiveError(f"cannot stat essential member {member}: {exc}") from exc
        if is_link_or_reparse(path, info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ProtectedArchiveError(f"essential member is not a regular file: {member}")
        snapshot[member] = _stat_revision(info)
    return snapshot


def verify_essential_snapshot(session_dir: Path, expected: SourceSnapshot) -> bool:
    """Whether *session_dir* still holds the exact essential inventory *expected*."""
    try:
        return snapshot_essential_source(session_dir) == expected
    except (ProtectedArchiveError, OSError):
        return False


def _live_essential_digests(
    live_dir: Path, settings: _protection.ProtectionSettings,
) -> tuple[dict[str, ArchiveMemberDigest], SourceSnapshot] | None:
    """Compute expected essential-member digests and snapshot for *live_dir*, or ``None``."""
    try:
        real_live = existing_real_directory(live_dir)
        if real_live is None:
            return None
        snapshot = snapshot_essential_source(real_live)
    except (ProtectedArchiveError, OSError):
        return None
    if sessions.EVENTS_MEMBER not in snapshot:
        return None

    digests: dict[str, ArchiveMemberDigest] = {}
    for member, expected in snapshot.items():
        path = real_live / member
        hasher = hashlib.sha256()
        size = 0

        def _feed(data: bytes) -> None:
            nonlocal size
            size += len(data)
            hasher.update(data)

        try:
            with open_regular_no_follow(path) as source:
                before = os.fstat(source.fileno())
                if not stat.S_ISREG(before.st_mode) or _stat_identity(before) != expected[:4]:
                    return None
                if settings.redact_secrets:
                    outcome = _protection.transform_file(
                        member,
                        _protection.BoundedReader(source, before.st_size),
                        before.st_size,
                        _feed,
                    )
                    if not outcome.published:
                        return None
                else:
                    remaining = before.st_size
                    while remaining > 0:
                        chunk = source.read(min(_COPY_CHUNK, remaining))
                        if not chunk:
                            return None
                        _feed(chunk)
                        remaining -= len(chunk)
                if _stat_revision(os.fstat(source.fileno())) != _stat_revision(before):
                    return None
        except (OSError, _protection.SourceChangedError):
            return None
        digests[member] = ArchiveMemberDigest(size, hasher.hexdigest())

    if not verify_essential_snapshot(real_live, snapshot):
        return None
    return digests, snapshot


def _live_matches_archive_digests(
    arc_digests: dict[str, ArchiveMemberDigest],
    live_dir: Path,
    settings: _protection.ProtectionSettings,
) -> SourceSnapshot | None:
    """Validate *live_dir*'s essential projection against already-computed *arc_digests*."""
    live_result = _live_essential_digests(live_dir, settings)
    if live_result is None:
        return None
    live_digests, snapshot = live_result
    if arc_digests != live_digests:
        return None
    return snapshot


def archive_covers_live_essential(
    ref: SessionRef,
    live_dir: Path,
    settings: _protection.ProtectionSettings,
) -> bool:
    """Whether *ref* contains the exact current essential projection of *live_dir*."""
    try:
        arc_digests = sessions.codec_for_archive(ref.path).member_digests(ref.path)
    except ARCHIVE_FORMAT_ERRORS:
        return False
    return _live_matches_archive_digests(arc_digests, live_dir, settings) is not None


def _promote_file(src: Path, dst: Path) -> None:
    temporary = dst.with_name(f".{dst.name}.{_fs.short_unique_id()}.tmp")
    try:
        _fs._copy_replace(src, temporary)
        _atomic_replace_regular(temporary, dst)
    finally:
        _fs._unlink_replace_target(temporary)


def _archive_protected_session_with_snapshot(
    session_dir: Path,
    store: Path,
    *,
    codec: str,
    protection: _protection.ProtectionSettings,
) -> tuple[SessionRef, SourceSnapshot]:
    """Build and verify a protected archive in isolation, then promote atomically."""
    if not protection.essential_only:
        raise ProtectedArchiveError(
            "protected compaction requires sync.session_files=essential"
        )
    require_disposable_tree(session_dir)
    real_source = existing_real_directory(session_dir)
    if real_source is None:
        raise ProtectedArchiveError(f"unsafe session source directory: {session_dir}")
    session_id = real_source.name
    sessions._validate_session_id(session_id)
    codec_impl = sessions.get_codec(codec)
    archive_name = f"{session_id}{codec_impl.suffix}"

    before_snapshot = snapshot_essential_source(real_source)
    if sessions.EVENTS_MEMBER not in before_snapshot:
        raise ProtectedArchiveError(f"session lacks {sessions.EVENTS_MEMBER}: {session_id}")

    with tempfile.TemporaryDirectory(prefix=f"agentlog-stage-{session_id}-") as tmp_root:
        # Resolve symlinked temporary roots (e.g. macOS /var/folders or symlinked TMPDIR)
        # so real-directory archive guards accept our owned staging paths.
        resolved_root = Path(tmp_root).resolve()
        staging_dir = resolved_root / "src" / session_id
        staging_store = resolved_root / "store"
        staging_dir.mkdir(parents=True, exist_ok=True)
        for member, expected in before_snapshot.items():
            src_path = real_source / member
            dst_path = staging_dir / member
            if protection.redact_secrets:
                _redact_verified_essential(src_path, dst_path, member, session_id, expected)
            else:
                _copy_verified_essential(src_path, dst_path, member, expected)

        staged_sidecars = {
            member for member in sessions.SIDECAR_MEMBERS if (staging_dir / member).is_file()
        }
        staged_ref = sessions.archive_session(staging_dir, staging_store, codec=codec)
        try:
            staged_digests = codec_impl.member_digests(staged_ref.path)
        except ARCHIVE_FORMAT_ERRORS as exc:
            raise ProtectedArchiveError(
                f"protected archive verification failed for {session_id}: {exc}"
            ) from exc
        if sessions.EVENTS_MEMBER not in staged_digests or not all(
            protection.member_included(member) for member in staged_digests
        ):
            raise ProtectedArchiveError(
                f"protected archive verification failed for {session_id}"
            )

        # Revalidate the live source before touching the destination store.
        if not verify_essential_snapshot(real_source, before_snapshot):
            raise ProtectedArchiveError(
                f"essential source changed during archival for {session_id}"
            )

        with ordinary_publication(store, archive_name) as admitted:
            if admitted is None:
                raise WorktreeStatePreservationError(
                    "session archive would enter a typed-state namespace"
                )
            admitted.mkdir(parents=True, exist_ok=True)

            # Check compatibility with any incumbent sibling codec representation
            # BEFORE writing to *admitted*, so a mismatch never leaves behind
            # divergent archives that break discovery/readback.
            siblings = [
                candidate
                for candidate in sessions._archive_refs_for_id(session_id, admitted)
                if candidate.path.name != archive_name
            ]
            for sibling in siblings:
                try:
                    sibling_digests = sessions.codec_for_archive(sibling.path).member_digests(
                        sibling.path
                    )
                except ARCHIVE_FORMAT_ERRORS as exc:
                    raise ProtectedArchiveError(
                        f"incumbent archive unreadable for {session_id}: {exc}"
                    ) from exc
                if sibling_digests != staged_digests:
                    raise ProtectedArchiveError(
                        f"divergent incumbent archive representation for {session_id}: {sibling.path.name}"
                    )

            final_archive = admitted / archive_name
            existed_before = os.path.lexists(_fs._windows_extended_path(final_archive))
            created_sidecars: list[Path] = []
            try:
                _promote_file(staged_ref.path, final_archive)
                for member in sessions.SIDECAR_MEMBERS:
                    dst_sidecar = admitted / f"{session_id}.{member}"
                    if member in staged_sidecars:
                        sidecar_existed = os.path.lexists(
                            _fs._windows_extended_path(dst_sidecar)
                        )
                        _promote_file(staging_store / f"{session_id}.{member}", dst_sidecar)
                        if not sidecar_existed:
                            created_sidecars.append(dst_sidecar)
                    elif not siblings and os.path.lexists(
                        _fs._windows_extended_path(dst_sidecar)
                    ):
                        # Remove stale sidecar absent from the current staging tree
                        # so old unredacted metadata can never be certified.
                        _fs._unlink_replace_target(dst_sidecar)

                ref = SessionRef(
                    id=session_id, kind="archive", path=final_archive, store=admitted,
                )
                if not sessions.verify_archive(ref, member_filter=protection.member_included):
                    raise ProtectedArchiveError(
                        f"protected archive verification failed for {session_id}"
                    )
                write_archive_receipt(
                    admitted,
                    ref,
                    protection,
                    expected_sidecars=staged_sidecars,
                    include_siblings=siblings,
                )
            except BaseException:
                if not existed_before:
                    final_archive.unlink(missing_ok=True)
                for sidecar_path in created_sidecars:
                    sidecar_path.unlink(missing_ok=True)
                if not existed_before and not siblings:
                    forget_archive_receipt(admitted, session_id)
                raise

    return ref, before_snapshot


def archive_protected_session(
    session_dir: Path,
    store: Path,
    *,
    codec: str,
    protection: _protection.ProtectionSettings,
) -> SessionRef:
    """Stage, redact (if enabled), archive, verify, and receipt one session.

    Leaves *session_dir* untouched; callers reclaim only after revalidating
    that the live source has not changed.
    """
    ref, _snapshot = _archive_protected_session_with_snapshot(
        session_dir, store, codec=codec, protection=protection,
    )
    return ref


def _prepare_removable_and_track_snapshot(
    session_dir: Path, expected: SourceSnapshot,
) -> SourceSnapshot | None:
    """Clear read-only bits before deletion while detecting any live mutation."""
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


def _sweep_reclaim_quarantine(reclaim_root: Path) -> None:
    """Retry deletion ONLY of ``verified.*`` quarantine leftovers.

    Unverified ``hold.*`` trees (left by an interruption or a failed rollback
    when a concurrent writer recreated the live path) are retained for recovery
    and never deleted by this sweep.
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
        shutil.rmtree(real_root / name, ignore_errors=True)
    try:
        real_root.rmdir()
    except OSError:
        pass


def _reclaim_session_if_unchanged(
    session_dir: Path,
    expected: SourceSnapshot,
    *,
    machine_root: Path | None = None,
    session_id: str | None = None,
    protection: _protection.ProtectionSettings | None = None,
) -> bool | None:
    """Isolate *session_dir* via two-phase quarantine rename, verify, then remove.

    1. Verify disposable-tree guard and absence of active CLI/annotation locks.
    2. Atomically rename ``session_dir`` to ``hold.<id>.<nonce>.tmp`` inside a
       sibling ``.session-sync-reclaim`` directory outside ``session-state/``.
       While named ``hold.*``, the tree is never deleted by future sweeps.
    3. Revalidate locks, live receipt, and essential snapshot on ``hold.*``. On
       any mismatch, restore ``hold.* -> session_dir`` (or retain ``hold.*`` for
       recovery if a writer already recreated ``session_dir``) and return ``None``.
    4. Atomically promote ``hold.* -> verified.*`` only after every check passes,
       then delete ``verified.*`` (restoring intact trees on ``rmtree`` failure;
       partial ``verified.*`` residue is safely swept on subsequent passes).
    """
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
            quarantine_parent, Path(_RECLAIM_QUARANTINE_DIR),
        )
    except OSError:
        return False
    _sweep_reclaim_quarantine(reclaim_root)
    reclaim_root.mkdir(exist_ok=True)
    nonce = _fs.short_unique_id()
    hold_path = reclaim_root / f"{_QUARANTINE_HOLD_PREFIX}{session_dir.name}.{nonce}.tmp"
    verified_path = reclaim_root / f"{_QUARANTINE_VERIFIED_PREFIX}{session_dir.name}.{nonce}.tmp"
    try:
        os.rename(
            _fs._windows_extended_path(session_dir),
            _fs._windows_extended_path(hold_path),
        )
    except OSError:
        return None

    try:
        if _has_active_session_lock(hold_path) or not _try_acquire_annotation_lock(hold_path):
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
    except BaseException:
        if os.path.lexists(_fs._windows_extended_path(hold_path)):
            _restore_quarantine(hold_path, session_dir)
        raise

    shutil.rmtree(verified_path, ignore_errors=True)
    if verified_path.exists():
        if verify_essential_snapshot(verified_path, verified):
            _restore_quarantine(verified_path, session_dir)
        return False
    try:
        reclaim_root.rmdir()
    except OSError:
        pass
    return True


def archive_and_reclaim_protected_session(
    session_dir: Path,
    store: Path,
    *,
    codec: str,
    protection: _protection.ProtectionSettings,
    reclaim: bool,
) -> tuple[SessionRef, bool]:
    """Archive *session_dir* and reclaim it only if its essential source is unchanged."""
    ref, before_snapshot = _archive_protected_session_with_snapshot(
        session_dir, store, codec=codec, protection=protection,
    )
    if not reclaim:
        return ref, False
    removed = _reclaim_session_if_unchanged(session_dir, before_snapshot)
    if removed is None:
        raise ProtectedArchiveError(
            f"live session changed before reclamation; retaining live directory for {ref.id}"
        )
    return ref, removed


def reconcile_protected_hub(
    base: Path,
    archived: Path,
    state: Path,
    protection: _protection.ProtectionSettings,
    *,
    dry_run: bool,
) -> int:
    """Remove hub live copies only when a verified archive covers their live projection."""
    if not dry_run:
        _sweep_reclaim_quarantine(base / _RECLAIM_QUARANTINE_DIR)
    receipts = protected_publication.receipts_dir(base)
    removed_ids: set[str] = set()
    for arc in archived.iterdir():
        if not arc.is_file():
            continue
        sid = sessions.archive_stem(arc)
        if sid is None or sid in removed_ids:
            continue
        live = state / sid
        if not live.is_dir():
            continue
        if has_unresolved_live_projection(base, sid, protection):
            continue
        ref = SessionRef(id=sid, kind="archive", path=arc, store=archived)
        # Single-pass verification + digest computation (reused for live coverage).
        arc_digests = verified_protected_archive_digests(
            ref, protection, require_receipt=protection.redact_secrets,
        )
        if arc_digests is None:
            continue
        live_snapshot = _live_matches_archive_digests(arc_digests, live, protection)
        if live_snapshot is None:
            continue
        if dry_run:
            require_disposable_tree(live)
            removed_ids.add(sid)
            continue
        removed = _reclaim_session_if_unchanged(
            live,
            live_snapshot,
            machine_root=base,
            session_id=sid,
            protection=protection,
        )
        if removed:
            protected_publication.forget_receipt(receipts, sid)
            removed_ids.add(sid)
    return len(removed_ids)


def _stage_bound_copy(
    src: Path, dst_temp: Path, expected: tuple[int, int, int, int, int],
) -> int:
    """Copy *src* into *dst_temp* bound to its validated *expected* lstat revision."""
    with open_regular_no_follow(src) as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode) or _stat_identity(before) != expected[:4]:
            raise ProtectedArchiveError(f"source artifact changed before copy: {src.name}")
        copied = 0
        with open(_fs._windows_extended_path(dst_temp), "xb") as target:
            remaining = before.st_size
            while remaining > 0:
                chunk = source.read(min(_COPY_CHUNK, remaining))
                if not chunk:
                    raise ProtectedArchiveError(f"source artifact truncated during copy: {src.name}")
                target.write(chunk)
                copied += len(chunk)
                remaining -= len(chunk)
            target.flush()
            os.fsync(target.fileno())
        after = os.fstat(source.fileno())
        if _stat_revision(after) != _stat_revision(before) or copied != before.st_size:
            raise ProtectedArchiveError(f"source artifact changed during copy: {src.name}")
        if _stat_revision(_fs._lstat(src)) != expected:
            raise ProtectedArchiveError(f"source artifact replaced during copy: {src.name}")
        try:
            os.utime(_fs._windows_extended_path(dst_temp), ns=(before.st_atime_ns, before.st_mtime_ns))
        except OSError:
            pass
    return copied


def push_protected_archives(
    archive_root: Path,
    dest: Path,
    protection: _protection.ProtectionSettings,
) -> PushResult:
    """Publish only verified protected archives and their sidecars to *dest*.

    Warm passes reuse valid source and destination receipts in O(1) stat
    without decompressing or rehashing unchanged single-codec archives, while
    preserving full representation verification on changed, unreceipted, or
    multi-codec sessions. Every staged copy is bound to the exact source
    revision that passed receipt validation, and incumbents are preserved if
    atomic replacement fails.
    """
    if protection.redact_secrets and not protection.essential_only:
        return PushResult(
            ok=False,
            detail="archive push refused: sync.redact_secrets requires sync.session_files=essential",
        )
    if not archive_root.is_dir():
        return PushResult(ok=True, detail="no local archive store", file_count=0)

    copied = 0
    nbytes = 0
    skipped = 0
    for src_file in sorted(archive_root.iterdir(), key=lambda p: p.name):
        if not src_file.is_file():
            continue
        sid = sessions.archive_stem(src_file)
        if sid is None:
            continue
        src_ref = SessionRef(id=sid, kind="archive", path=src_file, store=archive_root)
        overlaps = sessions._archive_refs_for_id(sid, archive_root)
        src_receipt_ok = has_valid_archive_receipt(archive_root, src_ref, protection)

        session_files: list[Path] = [src_file]
        present_sidecars: set[str] = set()
        source_revisions: dict[str, tuple[int, int, int, int, int]] = {}
        try:
            src_info = _fs._lstat(src_file)
        except OSError:
            skipped += 1
            continue
        if is_link_or_reparse(src_file, src_info.st_mode) or not stat.S_ISREG(src_info.st_mode):
            skipped += 1
            continue
        source_revisions[src_file.name] = _stat_revision(src_info)
        for member in sessions.SIDECAR_MEMBERS:
            sidecar = archive_root / f"{sid}.{member}"
            if not os.path.lexists(_fs._windows_extended_path(sidecar)):
                continue
            try:
                sc_info = _fs._lstat(sidecar)
            except OSError:
                continue
            if is_link_or_reparse(sidecar, sc_info.st_mode) or not stat.S_ISREG(sc_info.st_mode):
                continue
            session_files.append(sidecar)
            present_sidecars.add(member)
            source_revisions[sidecar.name] = _stat_revision(sc_info)

        dest_ref = SessionRef(id=sid, kind="archive", path=dest / src_file.name, store=dest)
        dest_valid = has_valid_archive_receipt(dest, dest_ref, protection)
        stale_dest_sidecars = [
            dest / f"{sid}.{member}"
            for member in sessions.SIDECAR_MEMBERS
            if member not in present_sidecars
            and os.path.lexists(_fs._windows_extended_path(dest / f"{sid}.{member}"))
        ]
        needs_copy = not dest_valid or bool(stale_dest_sidecars) or any(
            _fs._needs_copy(item, dest / item.name) for item in session_files
        )

        # Warm fast path: unchanged single-codec archive with valid source and
        # destination receipts needs no decompression or rehashing.
        if src_receipt_ok and len(overlaps) == 1 and not needs_copy:
            continue

        # Cold, changed, unreceipted, or multi-codec path: full verification.
        if not verify_protected_archive(
            src_ref, protection, require_receipt=protection.redact_secrets,
        ):
            skipped += 1
            continue
        # Confirm source revisions still match the validated archive/receipt.
        if any(
            not os.path.lexists(_fs._windows_extended_path(item))
            or _stat_revision(_fs._lstat(item)) != source_revisions[item.name]
            for item in session_files
        ):
            return PushResult(
                ok=False, detail=f"source archive artifacts changed during verification for {sid}",
            )

        staged: list[tuple[Path, Path, int]] = []
        try:
            for item in session_files:
                dst_item = dest / item.name
                if not dest_valid or _fs._needs_copy(item, dst_item):
                    temporary = dst_item.with_name(
                        f".{dst_item.name}.{_fs.short_unique_id()}.tmp"
                    )
                    try:
                        size = _stage_bound_copy(item, temporary, source_revisions[item.name])
                    except (ProtectedArchiveError, OSError) as exc:
                        _fs._unlink_replace_target(temporary)
                        return PushResult(ok=False, detail=f"copy failed: {exc}")
                    staged.append((temporary, dst_item, size))

            changed = False
            for temporary, dst_item, size in staged:
                try:
                    _atomic_replace_regular(temporary, dst_item)
                except (ProtectedArchiveError, OSError) as exc:
                    return PushResult(ok=False, detail=f"copy failed: {exc}")
                copied += 1
                nbytes += size
                changed = True
        finally:
            for temporary, _dst_item, _size in staged:
                _fs._unlink_replace_target(temporary)

        for stale_sidecar in stale_dest_sidecars:
            _fs._unlink_replace_target(stale_sidecar)
            changed = True

        if changed or not dest_valid:
            if not sessions.verify_archive(dest_ref, member_filter=protection.member_included):
                sessions.remove_archive(dest_ref)
                return PushResult(
                    ok=False,
                    detail=f"destination archive verification failed for {sid}",
                )
            dest_siblings = [
                candidate
                for candidate in sessions._archive_refs_for_id(sid, dest)
                if candidate.path.name != dest_ref.path.name
            ]
            try:
                write_archive_receipt(
                    dest,
                    dest_ref,
                    protection,
                    expected_sidecars=present_sidecars,
                    include_siblings=dest_siblings,
                )
            except (OSError, ValueError) as exc:
                return PushResult(ok=False, detail=f"archive receipt write failed: {exc}")

    detail = f"-> {dest}"
    if skipped:
        detail += f" (skipped {skipped} unverified/unprotected archive(s))"
    return PushResult(ok=True, detail=detail, file_count=copied, byte_count=nbytes)
