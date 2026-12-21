"""Projection receipts and verification for protected cold-session archives."""

from __future__ import annotations

import json
import os
import stat
import sys
import tarfile
import zipfile
import zlib
from pathlib import Path
from typing import Any

from agent_logger import sessions
from agent_logger.session_codecs import ArchiveMemberDigest, _validate_member_name
from agent_logger.sessions import SessionRef
from agent_logger.sync import protection as _protection
from agent_logger.sync.provenance import is_link_or_reparse, open_regular_no_follow
from agent_logger.sync.targets import filesystem as _fs

ARCHIVE_FORMAT_ERRORS: tuple[type[Exception], ...] = (
    tarfile.TarError,
    zipfile.BadZipFile,
    zlib.error,
    EOFError,
    OSError,
    ValueError,
)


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


def _atomic_replace_regular(src: Path, dst: Path) -> None:
    """Atomically replace *dst* with *src* without unlinking an incumbent first.

    On Windows, clears a read-only bit on a single-link regular *dst* (needed
    for ``os.replace`` over read-only synced files) without altering external
    hard-linked copies, while preserving the incumbent intact if replacement
    fails.
    """
    dst_io = _fs._windows_extended_path(dst)
    if os.path.lexists(dst_io):
        info = _fs._lstat(dst)
        if is_link_or_reparse(dst, info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ProtectedArchiveError(f"refusing to replace non-regular destination: {dst}")
        if sys.platform == "win32" and info.st_nlink == 1 and not (info.st_mode & stat.S_IWUSR):
            try:
                os.chmod(dst_io, info.st_mode | stat.S_IWUSR)
            except OSError:
                pass
    _fs._durable_replace(src, dst)


def has_unresolved_live_projection(
    machine_root: Path,
    session_id: str,
    settings: _protection.ProtectionSettings,
    *,
    session_dir: Path | None = None,
) -> bool:
    """Whether *session_id*'s live publication receipt still has essential gaps.

    Uses strict receipt validation (never silently dropping malformed entries)
    and validates each published essential entry against its current regular
    destination file, failing closed on missing, mismatched, malformed,
    deferred, or withheld essential members.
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
    target_dir = session_dir or (machine_root / sessions.SESSION_STATE_SUBDIR / session_id)
    for member, entry in data["files"].items():
        if not _protection.safe_member(member):
            return True
        if settings.member_included(member):
            if (
                not _protection._valid_entry(entry)
                or entry.get("state") != _protection.PUBLISHED
            ):
                return True
            actual = _regular_file_tuple(target_dir / member)
            if (
                _protection.classify_prior_copy(entry, actual)
                != _protection.PRIOR_COPY_PROTECTED
            ):
                return True
    return False


def _archive_receipt_entries(
    store: Path,
    ref: SessionRef,
    *,
    expected_sidecars: set[str] | None = None,
    include_siblings: list[SessionRef] | None = None,
    expected_identities: dict[str, tuple[int, int, int, int]] | None = None,
) -> dict[str, dict[str, Any]] | None:
    """Build receipt entries for *ref*, any verified same-ID siblings, and sidecars."""
    refs_to_record: list[SessionRef] = [ref]
    if include_siblings:
        for sibling in include_siblings:
            if sibling.path.name != ref.path.name:
                refs_to_record.append(sibling)
    files: dict[str, dict[str, Any]] = {}
    for item in refs_to_record:
        try:
            arc_info = _fs._lstat(item.path)
        except OSError:
            return None
        if is_link_or_reparse(item.path, arc_info.st_mode) or not stat.S_ISREG(arc_info.st_mode):
            return None
        if (
            expected_identities is not None
            and item.path.name in expected_identities
            and _stat_identity(arc_info) != expected_identities[item.path.name]
        ):
            return None
        files[item.path.name] = _protection.published_entry(
            arc_info.st_size,
            arc_info.st_mtime_ns,
            arc_info.st_size,
            arc_info.st_mtime_ns,
            _protection.Outcome(records=1),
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
        try:
            sc_info = _fs._lstat(sidecar_path)
        except OSError:
            return None
        if is_link_or_reparse(sidecar_path, sc_info.st_mode) or not stat.S_ISREG(sc_info.st_mode):
            return None
        if (
            expected_identities is not None
            and sidecar_name in expected_identities
            and _stat_identity(sc_info) != expected_identities[sidecar_name]
        ):
            return None
        files[sidecar_name] = _protection.published_entry(
            sc_info.st_size,
            sc_info.st_mtime_ns,
            sc_info.st_size,
            sc_info.st_mtime_ns,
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
    expected_identities: dict[str, tuple[int, int, int, int]] | None = None,
) -> None:
    """Record a durable projection receipt for *ref* (and verified siblings) under *store*."""
    if not _protection.safe_member(ref.id):
        return
    entries = _archive_receipt_entries(
        store,
        ref,
        expected_sidecars=expected_sidecars,
        include_siblings=include_siblings,
        expected_identities=expected_identities,
    )
    if entries is None:
        raise ProtectedArchiveError(f"cannot verify archive artifacts for receipt: {ref.id}")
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


def verified_protected_archive_digests(
    ref: SessionRef,
    settings: _protection.ProtectionSettings,
    *,
    require_receipt: bool = False,
) -> dict[str, ArchiveMemberDigest] | None:
    """Verify receipt, archive integrity, and essential membership in ONE scan.

    Returns the verified ``{member: ArchiveMemberDigest}`` map, or ``None`` if
    any check fails. Checks the lightweight receipt before decompressing.
    """
    if ref.kind != "archive":
        return None
    if settings.redact_secrets and not settings.essential_only:
        return None
    if require_receipt or settings.redact_secrets:
        store = ref.store or ref.path.parent
        if not has_valid_archive_receipt(store, ref, settings):
            return None
    try:
        codec = sessions.codec_for_archive(ref.path)
        overlaps = [
            ref,
            *(
                candidate
                for candidate in sessions._archive_refs_for_id(ref.id, ref.store or ref.path.parent)
                if candidate.path != ref.path
            ),
        ]
        if len(overlaps) > 1:
            digests = sessions._matching_archive_digests(overlaps)
        else:
            digests = codec.member_digests(ref.path)
        normalized = [_validate_member_name(member) for member in digests]
        if len(normalized) != len(set(normalized)):
            return None
        members = set(normalized)
    except ARCHIVE_FORMAT_ERRORS:
        return None
    if sessions.EVENTS_MEMBER not in members:
        return None
    if settings.essential_only and not all(settings.member_included(member) for member in members):
        return None
    return digests


def verify_protected_archive(
    ref: SessionRef,
    settings: _protection.ProtectionSettings,
    *,
    require_receipt: bool = False,
) -> bool:
    """Verify archive integrity, essential-only membership, and receipt match."""
    return (
        verified_protected_archive_digests(ref, settings, require_receipt=require_receipt)
        is not None
    )
