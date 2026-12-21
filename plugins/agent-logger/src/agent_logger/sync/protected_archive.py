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
import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any

from agent_logger import sessions
from agent_logger.session_codecs import ArchiveMemberDigest
from agent_logger.sessions import SessionRef
from agent_logger.sync import protection as _protection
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
_ESSENTIAL_SUBDIRS = frozenset(
    member.split("/", 1)[0]
    for member in _protection.ESSENTIAL_SESSION_FILES
    if "/" in member
)

SourceSnapshot = dict[str, tuple[int, int, int, int, int]]


class ProtectedArchiveError(ValueError):
    """Sanitized, fail-closed error when a protected archive cannot be built."""


def _stat_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    """Cross-API file identity (``lstat`` vs ``fstat`` safe on Windows)."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _stat_revision(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """Same-API revision including ``st_ctime_ns`` (compare lstat-to-lstat or fstat-to-fstat)."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _regular_file_tuple(path: Path) -> tuple[int, int] | None:
    """``(size, mtime_ns)`` of a regular, non-link file; else ``None``."""
    try:
        info = _fs._lstat(path)
    except OSError:
        return None
    if is_link_or_reparse(path, info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    return info.st_size, info.st_mtime_ns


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


def has_unresolved_live_projection(
    machine_root: Path, session_id: str, settings: _protection.ProtectionSettings,
) -> bool:
    """Whether *session_id*'s live publication receipt still has essential gaps.

    Uses strict receipt validation (never silently dropping malformed entries)
    and fails closed when a receipt file exists on disk but cannot be parsed
    cleanly or contains any malformed, deferred, or withheld essential entry.
    """
    if not _protection.safe_member(session_id):
        return True
    try:
        directory = _fs._existing_relative_directory(machine_root, Path(_protection.RECEIPT_DIR))
    except OSError:
        return True
    if directory is None:
        return False
    receipt_path = directory / f"{session_id}.json"
    if not os.path.lexists(_fs._windows_extended_path(receipt_path)):
        return False
    try:
        with open_regular_no_follow(receipt_path) as stream:
            raw = stream.read(_protection.MAX_RECEIPT_BYTES + 1)
    except OSError:
        return True
    if len(raw) > _protection.MAX_RECEIPT_BYTES:
        return True
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return True
    if (
        not isinstance(data, dict)
        or data.get("schema") != _protection.RECEIPT_SCHEMA
        or data.get("session_id") != session_id
        or not isinstance(data.get("settings"), str)
        or not isinstance(data.get("files"), dict)
    ):
        return True
    for member, entry in data["files"].items():
        if not _protection.safe_member(member):
            return True
        if settings.member_included(member):
            if (
                not _protection._valid_entry(entry)
                or entry.get("state") != _protection.PUBLISHED
            ):
                return True
    return False


def _archive_receipt_entries(
    store: Path,
    ref: SessionRef,
    *,
    expected_sidecars: set[str] | None = None,
    include_siblings: list[SessionRef] | None = None,
) -> dict[str, dict[str, Any]] | None:
    """Build receipt entries for *ref*, any verified same-ID siblings, and sidecars."""
    refs_to_record: list[SessionRef] = [ref]
    if include_siblings:
        for sibling in include_siblings:
            if sibling.path.name != ref.path.name:
                refs_to_record.append(sibling)
    files: dict[str, dict[str, Any]] = {}
    for item in refs_to_record:
        arc_tuple = _regular_file_tuple(item.path)
        if arc_tuple is None:
            return None
        files[item.path.name] = _protection.published_entry(
            arc_tuple[0], arc_tuple[1], arc_tuple[0], arc_tuple[1], _protection.Outcome(records=1),
        )
    for member in sessions.SIDECAR_MEMBERS:
        sidecar_name = f"{ref.id}.{member}"
        sidecar_path = store / sidecar_name
        exists = os.path.lexists(_fs._windows_extended_path(sidecar_path))
        if expected_sidecars is not None:
            if member not in expected_sidecars:
                if exists:
                    return None
                continue
            if not exists:
                return None
        elif not exists:
            continue
        sidecar_tuple = _regular_file_tuple(sidecar_path)
        if sidecar_tuple is None:
            return None
        files[sidecar_name] = _protection.published_entry(
            sidecar_tuple[0],
            sidecar_tuple[1],
            sidecar_tuple[0],
            sidecar_tuple[1],
            _protection.Outcome(records=1),
        )
    return files


def write_archive_receipt(
    store: Path,
    ref: SessionRef,
    settings: _protection.ProtectionSettings,
    *,
    expected_sidecars: set[str] | None = None,
    include_siblings: list[SessionRef] | None = None,
) -> None:
    """Record a durable projection receipt for *ref* (and verified siblings) under *store*."""
    if not _protection.safe_member(ref.id):
        return
    entries = _archive_receipt_entries(
        store, ref, expected_sidecars=expected_sidecars, include_siblings=include_siblings,
    )
    if entries is None:
        raise ProtectedArchiveError(f"cannot stat archive artifacts for receipt: {ref.id}")
    payload = _protection.encode_receipt(ref.id, settings.fingerprint(), entries)
    if payload is None:
        raise ProtectedArchiveError(f"archive receipt exceeds size cap: {ref.id}")
    directory = _fs._ensure_relative_directory(store, Path(_protection.RECEIPT_DIR))
    final = directory / f"{ref.id}.json"
    temporary = final.with_name(f".{final.name}.{_fs.short_unique_id()}.tmp")
    try:
        _fs._write_bytes_fsync(temporary, payload)
        _atomic_replace_regular(temporary, final)
    finally:
        _fs._unlink_replace_target(temporary)


def _read_archive_receipt(store: Path, session_id: str) -> _protection.Receipt | None:
    if not _protection.safe_member(session_id):
        return None
    try:
        directory = _fs._existing_relative_directory(store, Path(_protection.RECEIPT_DIR))
        if directory is None:
            return None
        with open_regular_no_follow(directory / f"{session_id}.json") as stream:
            raw = stream.read(_protection.MAX_RECEIPT_BYTES + 1)
    except (OSError, ValueError):
        return None
    return _protection.decode_receipt(raw, session_id)


def forget_archive_receipt(store: Path | None, session_id: str) -> None:
    """Remove a session's archive projection receipt if present."""
    if store is None or not _protection.safe_member(session_id):
        return
    try:
        directory = _fs._existing_relative_directory(store, Path(_protection.RECEIPT_DIR))
    except OSError:
        return
    if directory is not None:
        (directory / f"{session_id}.json").unlink(missing_ok=True)


def has_valid_archive_receipt(
    store: Path, ref: SessionRef, settings: _protection.ProtectionSettings,
) -> bool:
    """Whether *ref* and its sidecars match a current archive receipt in *store*.

    Pure stat + small JSON receipt check; never decompresses the archive.
    """
    receipt = _read_archive_receipt(store, ref.id)
    if receipt is None or receipt.settings != settings.fingerprint():
        return False
    arc_tuple = _regular_file_tuple(ref.path)
    if arc_tuple is None:
        return False
    if (
        _protection.classify_prior_copy(receipt.files.get(ref.path.name), arc_tuple)
        != _protection.PRIOR_COPY_PROTECTED
    ):
        return False
    for member in sessions.SIDECAR_MEMBERS:
        sidecar_name = f"{ref.id}.{member}"
        sidecar_path = store / sidecar_name
        exists = os.path.lexists(_fs._windows_extended_path(sidecar_path))
        recorded = receipt.files.get(sidecar_name)
        if not exists:
            if recorded is not None:
                return False
            continue
        sidecar_tuple = _regular_file_tuple(sidecar_path)
        if sidecar_tuple is None:
            return False
        if (
            _protection.classify_prior_copy(recorded, sidecar_tuple)
            != _protection.PRIOR_COPY_PROTECTED
        ):
            return False
    return True


def verify_protected_archive(
    ref: SessionRef,
    settings: _protection.ProtectionSettings,
    *,
    require_receipt: bool = False,
) -> bool:
    """Verify archive integrity, essential-only membership, and receipt match."""
    if ref.kind != "archive":
        return False
    if settings.redact_secrets and not settings.essential_only:
        return False
    member_filter = settings.member_included if settings.essential_only else None
    if not sessions.verify_archive(ref, member_filter=member_filter):
        return False
    if require_receipt or settings.redact_secrets:
        store = ref.store or ref.path.parent
        if not has_valid_archive_receipt(store, ref, settings):
            return False
    return True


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


def _archive_covers_live_essential_with_snapshot(
    ref: SessionRef,
    live_dir: Path,
    settings: _protection.ProtectionSettings,
) -> SourceSnapshot | None:
    """Hash *ref* FIRST, then validate *live_dir* against it; return live snapshot if covered.

    Hashing the archive before reading the live projection prevents a race
    where new events appended during archive hashing would go undetected.
    """
    try:
        arc_digests = sessions.codec_for_archive(ref.path).member_digests(ref.path)
    except (OSError, ValueError):
        return None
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
    return _archive_covers_live_essential_with_snapshot(ref, live_dir, settings) is not None


def _atomic_replace_regular(src: Path, dst: Path) -> None:
    """Atomically replace *dst* with *src* without unlinking an incumbent first.

    Clears a read-only bit on an existing regular *dst* (needed for Windows
    ``os.replace`` over read-only OneDrive/synced files) while preserving the
    incumbent intact if replacement fails.
    """
    dst_io = _fs._windows_extended_path(dst)
    if os.path.lexists(dst_io):
        info = _fs._lstat(dst)
        if is_link_or_reparse(dst, info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ProtectedArchiveError(f"refusing to replace non-regular destination: {dst}")
        if not (info.st_mode & stat.S_IWUSR):
            try:
                os.chmod(dst_io, info.st_mode | stat.S_IWUSR)
            except OSError:
                pass
    _fs._durable_replace(src, dst)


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
        staging_dir = Path(tmp_root) / "src" / session_id
        staging_store = Path(tmp_root) / "store"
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
        except (OSError, ValueError) as exc:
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
                except (OSError, ValueError) as exc:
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
    if not verify_essential_snapshot(session_dir, before_snapshot):
        raise ProtectedArchiveError(
            f"live session changed before reclamation; retaining live directory for {ref.id}"
        )
    return ref, sessions.force_rmtree(session_dir)


def reconcile_protected_hub(
    base: Path,
    archived: Path,
    state: Path,
    protection: _protection.ProtectionSettings,
    *,
    dry_run: bool,
) -> int:
    """Remove hub live copies only when a verified archive covers their live projection."""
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
        if not verify_protected_archive(
            ref, protection, require_receipt=protection.redact_secrets,
        ):
            continue
        live_snapshot = _archive_covers_live_essential_with_snapshot(ref, live, protection)
        if live_snapshot is None:
            continue
        if dry_run:
            require_disposable_tree(live)
            removed_ids.add(sid)
            continue
        # Re-check live snapshot & receipt immediately before reclamation.
        if has_unresolved_live_projection(base, sid, protection) or not verify_essential_snapshot(
            live, live_snapshot
        ):
            continue
        if sessions.force_rmtree(live):
            protected_publication.forget_receipt(receipts, sid)
            removed_ids.add(sid)
    return len(removed_ids)


def push_protected_archives(
    archive_root: Path,
    dest: Path,
    protection: _protection.ProtectionSettings,
) -> PushResult:
    """Publish only verified protected archives and their sidecars to *dest*.

    Warm passes reuse valid source and destination receipts in O(1) stat
    without decompressing or rehashing unchanged single-codec archives, while
    preserving full representation verification on changed, unreceipted, or
    multi-codec sessions.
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

        session_files = [src_file]
        present_sidecars: set[str] = set()
        for member in sessions.SIDECAR_MEMBERS:
            sidecar = archive_root / f"{sid}.{member}"
            if _regular_file_tuple(sidecar) is not None:
                session_files.append(sidecar)
                present_sidecars.add(member)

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

        changed = False
        for item in session_files:
            dst_item = dest / item.name
            if not dest_valid or _fs._needs_copy(item, dst_item):
                try:
                    _fs._copy_replace(item, dst_item)
                except OSError as exc:
                    return PushResult(ok=False, detail=f"copy failed: {exc}")
                copied += 1
                nbytes += _fs._lstat(dst_item).st_size
                changed = True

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
