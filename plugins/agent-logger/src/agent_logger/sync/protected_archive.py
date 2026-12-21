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

import os
import stat
import tempfile
from pathlib import Path
from typing import Any

from agent_logger import sessions
from agent_logger.sessions import SessionRef
from agent_logger.sync import protection as _protection
from agent_logger.sync.provenance import (
    existing_real_directory,
    is_link_or_reparse,
    open_regular_no_follow,
)
from agent_logger.sync.targets import filesystem as _fs
from agent_logger.sync.targets.base import PushResult
from agent_logger.sync.worktree_state_preservation import require_disposable_tree

_COPY_CHUNK = 1024 * 1024
_ESSENTIAL_SUBDIRS = frozenset(
    member.split("/", 1)[0]
    for member in _protection.ESSENTIAL_SESSION_FILES
    if "/" in member
)


class ProtectedArchiveError(ValueError):
    """Sanitized, fail-closed error when a protected archive cannot be built."""


def _regular_file_tuple(path: Path) -> tuple[int, int] | None:
    """``(size, mtime_ns)`` of a regular, non-link file; else ``None``."""
    try:
        info = _fs._lstat(path)
    except OSError:
        return None
    if is_link_or_reparse(path, info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    return info.st_size, info.st_mtime_ns


def _copy_verified_essential(src: Path, dst: Path, member: str) -> None:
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
        if (before.st_dev, before.st_ino, before.st_size) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
        ) or copied != before.st_size:
            raise ProtectedArchiveError(f"essential member changed during staging: {member}")
        try:
            os.utime(dst, ns=(before.st_atime_ns, before.st_mtime_ns))
        except OSError:
            pass


def _redact_verified_essential(
    src: Path, dst: Path, member: str, session_id: str,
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
            if (before.st_dev, before.st_ino, before.st_size) != (
                after.st_dev,
                after.st_ino,
                after.st_size,
            ):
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


def _archive_receipt_entries(
    store: Path, ref: SessionRef,
) -> dict[str, dict[str, Any]] | None:
    """Build receipt entries for the archive file and every present sidecar."""
    arc_tuple = _regular_file_tuple(ref.path)
    if arc_tuple is None:
        return None
    files: dict[str, dict[str, Any]] = {
        ref.path.name: _protection.published_entry(
            arc_tuple[0], arc_tuple[1], arc_tuple[0], arc_tuple[1], _protection.Outcome(records=1),
        )
    }
    for member in sessions.SIDECAR_MEMBERS:
        sidecar_name = f"{ref.id}.{member}"
        sidecar_path = store / sidecar_name
        if not os.path.lexists(_fs._windows_extended_path(sidecar_path)):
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
    store: Path, ref: SessionRef, settings: _protection.ProtectionSettings,
) -> None:
    """Record a durable projection receipt for *ref* under *store*."""
    if not _protection.safe_member(ref.id):
        return
    entries = _archive_receipt_entries(store, ref)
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
        _fs._unlink_replace_target(final)
        _fs._durable_replace(temporary, final)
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


def archive_protected_session(
    session_dir: Path,
    store: Path,
    *,
    codec: str,
    protection: _protection.ProtectionSettings,
) -> SessionRef:
    """Stage, redact (if enabled), archive, verify, and receipt one session.

    Leaves *session_dir* untouched; callers reclaim only after this returns.
    """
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

    selected = _iter_essential_source_entries(real_source)
    if not any(member == sessions.EVENTS_MEMBER for member, _ in selected):
        raise ProtectedArchiveError(f"session lacks {sessions.EVENTS_MEMBER}: {session_id}")

    with tempfile.TemporaryDirectory(prefix=f"agentlog-stage-{session_id}-") as tmp_root:
        staging_dir = Path(tmp_root) / session_id
        staging_dir.mkdir(parents=True, exist_ok=True)
        for member, src_path in selected:
            dst_path = staging_dir / member
            if protection.redact_secrets:
                _redact_verified_essential(src_path, dst_path, member, session_id)
            else:
                _copy_verified_essential(src_path, dst_path, member)
        ref = sessions.archive_session(staging_dir, store, codec=codec)

    if not sessions.verify_archive(ref, member_filter=protection.member_included):
        sessions.remove_archive(ref)
        raise ProtectedArchiveError(f"protected archive verification failed for {session_id}")
    try:
        write_archive_receipt(store, ref, protection)
    except (OSError, ValueError) as exc:
        sessions.remove_archive(ref)
        raise ProtectedArchiveError(
            f"failed to record archive receipt for {session_id}: {exc}"
        ) from exc
    return ref


def push_protected_archives(
    archive_root: Path,
    dest: Path,
    protection: _protection.ProtectionSettings,
) -> PushResult:
    """Publish only verified protected archives and their sidecars to *dest*."""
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
        if not verify_protected_archive(
            src_ref, protection, require_receipt=protection.redact_secrets,
        ):
            skipped += 1
            continue

        dest_ref = SessionRef(id=sid, kind="archive", path=dest / src_file.name, store=dest)
        dest_valid = has_valid_archive_receipt(dest, dest_ref, protection)
        session_files = [src_file]
        for member in sessions.SIDECAR_MEMBERS:
            sidecar = archive_root / f"{sid}.{member}"
            if _regular_file_tuple(sidecar) is not None:
                session_files.append(sidecar)
        expected_sidecars = {path.name for path in session_files[1:]}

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

        # Remove any stale sidecar on dest that is not present in the verified source.
        for member in sessions.SIDECAR_MEMBERS:
            sidecar_name = f"{sid}.{member}"
            if sidecar_name not in expected_sidecars:
                stale_sidecar = dest / sidecar_name
                if os.path.lexists(_fs._windows_extended_path(stale_sidecar)):
                    _fs._unlink_replace_target(stale_sidecar)
                    changed = True

        if changed or not dest_valid:
            if not sessions.verify_archive(dest_ref, member_filter=protection.member_included):
                sessions.remove_archive(dest_ref)
                return PushResult(
                    ok=False,
                    detail=f"destination archive verification failed for {sid}",
                )
            try:
                write_archive_receipt(dest, dest_ref, protection)
            except (OSError, ValueError) as exc:
                return PushResult(ok=False, detail=f"archive receipt write failed: {exc}")

    detail = f"-> {dest}"
    if skipped:
        detail += f" (skipped {skipped} unverified/unprotected archive(s))"
    return PushResult(ok=True, detail=detail, file_count=copied, byte_count=nbytes)
