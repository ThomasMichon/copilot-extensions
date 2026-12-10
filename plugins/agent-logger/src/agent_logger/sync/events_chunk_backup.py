"""Verified pre-chunk ZIP backups and safe rollback for ``events.jsonl``."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_logger import journal_chain
from agent_logger.sync.events_chunk_schema import utc_now_iso
from agent_logger.sync.events_prune import session_is_idle
from agent_logger.sync.events_rotate import session_in_use
from agent_logger.sync.provenance import is_link_or_reparse

DEFAULT_BACKUP_SUBDIR = "events-backups"

_BACKUP_MANIFEST_MEMBER = "backup-manifest.json"
_BACKUP_EVENTS_MEMBER = "events.jsonl"
_BACKUP_SCHEMA_VERSION = 1
_COPY_CHUNK_BYTES = 1024 * 1024
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class BackupError(RuntimeError):
    """Raised when creating, verifying, or restoring a pre-chunk ZIP backup fails."""


@dataclass
class BackupInfo:
    path: str
    compressed_bytes: int
    original_bytes: int
    original_sha256: str
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "compressed_bytes": self.compressed_bytes,
            "original_bytes": self.original_bytes,
            "original_sha256": self.original_sha256,
            "created_utc": self.created_utc,
        }


@dataclass
class RestoreResult:
    session_id: str
    session_dir: str
    backup_path: str
    status: str
    reason: str = ""
    restored_bytes: int = 0
    removed_segments: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "session_dir": self.session_dir,
            "backup_path": self.backup_path,
            "status": self.status,
            "reason": self.reason,
            "restored_bytes": self.restored_bytes,
            "removed_segments": self.removed_segments,
        }


def validate_session_id(session_id: str) -> None:
    if not session_id or session_id in (".", "..") or not _SAFE_SESSION_ID_RE.match(session_id):
        raise BackupError(f"unsafe session id: {session_id!r}")


def is_plain_directory(path: Path) -> bool:
    """Return ``True`` when ``path`` is a real directory, not a symlink or junction."""
    try:
        mode = path.lstat().st_mode
    except OSError:
        return False
    return stat.S_ISDIR(mode) and not is_link_or_reparse(path, mode)


def resolve_backup_root(home: Path, override: Path | None = None) -> Path:
    """Return the pre-chunk ZIP backup root outside ``~/.copilot/session-state``."""
    if override is not None:
        return override.expanduser().resolve()
    return (home / DEFAULT_BACKUP_SUBDIR).resolve()


def _snapshot_head_stat(events_path: Path) -> tuple[bool, int, int, int, int] | None:
    """Return ``(exists, st_dev, st_ino, st_size, st_mtime_ns)`` or ``None`` if invalid."""
    try:
        st = events_path.lstat()
    except FileNotFoundError:
        return (False, 0, 0, 0, 0)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or is_link_or_reparse(events_path, st.st_mode):
        return None
    return (True, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _verify_predecessor_chain(session_dir: Path, first_previous: str) -> str | None:
    """Verify every linked predecessor segment from ``first_previous`` exists and is valid.

    Returns ``None`` on success, or a human-readable error reason when any
    predecessor segment is missing, symlinked, or forms an invalid link.
    """
    current_name: str | None = first_previous
    current_num: int | None = None
    seen = 0
    while current_name is not None and seen < 100_000:
        num = journal_chain.segment_number(current_name)
        if num is None or (current_num is not None and num >= current_num):
            return f"invalid predecessor link {current_name!r}"
        seg_path = session_dir / current_name
        if not seg_path.exists() or not journal_chain.is_plain_segment(seg_path):
            return f"required predecessor segment missing or invalid: {current_name}"
        prefix = journal_chain.PrefixFilter()
        next_prev: str | None = None
        try:
            with open(seg_path, "rb") as fh:
                while prefix.state != "done":
                    raw = fh.readline()
                    if not raw:
                        break
                    history, found = prefix.accept(raw)
                    if history:
                        break
                    next_prev = next_prev or found
        except OSError as exc:
            return f"failed reading predecessor segment {current_name}: {exc}"
        current_num = num
        current_name = next_prev
        seen += 1
    return None


def create_events_backup(
    events_path: Path,
    backup_root: Path,
    *,
    session_id: str,
    head_previous_file: str | None,
    max_chunk_bytes: int,
) -> BackupInfo:
    """Write and verify a lossless ZIP backup of ``events_path`` outside ``session-state``."""
    validate_session_id(session_id)
    if not journal_chain.is_plain_segment(events_path) or not events_path.exists():
        raise BackupError(f"events file is missing or not a plain file: {events_path}")

    st_before = events_path.stat()
    session_backup_dir = backup_root / session_id
    session_backup_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    final_zip = session_backup_dir / f"events-{stamp}.zip"
    if final_zip.exists():
        final_zip = session_backup_dir / f"events-{stamp}-{secrets.token_hex(4)}.zip"
    tmp_zip = session_backup_dir / f".{final_zip.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"

    created_utc = utc_now_iso()
    src_sha = hashlib.sha256()
    copied_bytes = 0

    try:
        with zipfile.ZipFile(
            tmp_zip,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=6,
            allowZip64=True,
        ) as zf:
            with (
                open(events_path, "rb") as src,
                zf.open(_BACKUP_EVENTS_MEMBER, "w", force_zip64=True) as dst,
            ):
                while True:
                    chunk = src.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    src_sha.update(chunk)
                    dst.write(chunk)
                    copied_bytes += len(chunk)

            st_after = events_path.stat()
            if (
                st_after.st_size != st_before.st_size
                or st_after.st_mtime_ns != st_before.st_mtime_ns
            ):
                raise BackupError("events.jsonl changed while creating backup")
            if copied_bytes != st_before.st_size:
                raise BackupError(
                    f"backup read {copied_bytes} bytes, expected {st_before.st_size}"
                )

            manifest = {
                "schema_version": _BACKUP_SCHEMA_VERSION,
                "session_id": session_id,
                "created_utc": created_utc,
                "original_bytes": copied_bytes,
                "original_mtime_ns": st_before.st_mtime_ns,
                "original_sha256": src_sha.hexdigest(),
                "head_previous_file": head_previous_file,
                "max_chunk_bytes": max_chunk_bytes,
            }
            zf.writestr(
                _BACKUP_MANIFEST_MEMBER,
                json.dumps(manifest, indent=2, sort_keys=True) + "\n",
            )

        with open(tmp_zip, "r+b") as fh:
            os.fsync(fh.fileno())

        readback_sha = hashlib.sha256()
        readback_bytes = 0
        with zipfile.ZipFile(tmp_zip, "r") as zf:
            bad_member = zf.testzip()
            if bad_member is not None:
                raise BackupError(f"backup ZIP failed CRC check on {bad_member}")
            with zf.open(_BACKUP_EVENTS_MEMBER, "r") as zstream:
                while True:
                    chunk = zstream.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    readback_sha.update(chunk)
                    readback_bytes += len(chunk)

        if readback_bytes != copied_bytes or readback_sha.hexdigest() != src_sha.hexdigest():
            raise BackupError("backup ZIP SHA-256 readback mismatch")

        if final_zip.exists():
            final_zip = session_backup_dir / f"events-{stamp}-{secrets.token_hex(4)}.zip"
        os.replace(tmp_zip, final_zip)
    except BaseException:
        try:
            tmp_zip.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return BackupInfo(
        path=str(final_zip),
        compressed_bytes=final_zip.stat().st_size,
        original_bytes=copied_bytes,
        original_sha256=src_sha.hexdigest(),
        created_utc=created_utc,
    )


def restore_events_backup(
    backup_zip: Path,
    session_dir: Path,
    *,
    min_idle_seconds: float = 0.0,
) -> RestoreResult:
    """Restore ``session_dir/events.jsonl`` verbatim from a verified pre-chunk ZIP backup."""
    raw_session_dir = session_dir.expanduser()
    raw_backup_zip = backup_zip.expanduser()
    session_id = raw_session_dir.name
    result = RestoreResult(
        session_id=session_id,
        session_dir=str(raw_session_dir),
        backup_path=str(raw_backup_zip),
        status="failed",
    )

    # Check symlink/reparse status BEFORE resolving paths so a redirected entry
    # cannot steer restoration outside session-state.
    if not is_plain_directory(raw_session_dir):
        result.reason = f"session directory missing or not a plain directory: {raw_session_dir}"
        return result
    if not raw_backup_zip.exists() or not journal_chain.is_plain_segment(raw_backup_zip):
        result.reason = f"backup archive missing or not a plain file: {raw_backup_zip}"
        return result

    resolved_dir = raw_session_dir.resolve()
    resolved_zip = raw_backup_zip.resolve()
    result.session_dir = str(resolved_dir)
    result.backup_path = str(resolved_zip)

    in_use = session_in_use(resolved_dir)
    if in_use:
        result.status = "skipped"
        result.reason = f"session in use ({in_use})"
        return result

    events_path = resolved_dir / journal_chain.HEAD_SEGMENT
    initial_head = _snapshot_head_stat(events_path)
    if initial_head is None:
        result.reason = "events.jsonl is not a plain regular file"
        return result
    if initial_head[0] and min_idle_seconds > 0 and not session_is_idle(
        events_path, min_idle_seconds=min_idle_seconds
    ):
        result.status = "skipped"
        result.reason = "recently-written"
        return result

    tmp_events = resolved_dir / f".events.jsonl.restore-{os.getpid()}-{secrets.token_hex(4)}.tmp"
    try:
        with zipfile.ZipFile(resolved_zip, "r") as zf:
            bad_member = zf.testzip()
            if bad_member is not None:
                result.reason = f"backup ZIP failed CRC check on {bad_member}"
                return result
            manifest = json.loads(zf.read(_BACKUP_MANIFEST_MEMBER).decode("utf-8"))
            if (
                not isinstance(manifest, dict)
                or manifest.get("schema_version") != _BACKUP_SCHEMA_VERSION
            ):
                result.reason = "unsupported backup manifest schema"
                return result
            if manifest.get("session_id") != session_id:
                result.reason = (
                    f"backup session_id {manifest.get('session_id')!r} "
                    f"does not match {session_id!r}"
                )
                return result
            expected_sha = manifest.get("original_sha256")
            expected_bytes = manifest.get("original_bytes")
            head_prev = manifest.get("head_previous_file")
            if not isinstance(expected_sha, str) or not isinstance(expected_bytes, int):
                result.reason = "backup manifest missing original digest or byte count"
                return result
            if head_prev is not None:
                if (
                    not isinstance(head_prev, str)
                    or journal_chain.segment_number(head_prev) is None
                ):
                    result.reason = f"invalid head_previous_file in manifest: {head_prev!r}"
                    return result
                chain_err = _verify_predecessor_chain(resolved_dir, head_prev)
                if chain_err is not None:
                    result.reason = chain_err
                    return result

            sha = hashlib.sha256()
            written = 0
            with zf.open(_BACKUP_EVENTS_MEMBER, "r") as src, open(tmp_events, "wb") as dst:
                while True:
                    chunk = src.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    sha.update(chunk)
                    dst.write(chunk)
                    written += len(chunk)
                dst.flush()
                os.fsync(dst.fileno())

        if written != expected_bytes or sha.hexdigest() != expected_sha:
            result.reason = "restored events.jsonl failed SHA-256 verification"
            return result

        # Re-verify session directory, lock state, idleness, and live head stat
        # immediately before replacement so concurrent appends are never lost.
        if not is_plain_directory(raw_session_dir):
            result.reason = "session directory changed or became a link during restore"
            return result
        in_use_now = session_in_use(resolved_dir)
        if in_use_now:
            result.status = "skipped"
            result.reason = f"session became active ({in_use_now})"
            return result
        current_head = _snapshot_head_stat(events_path)
        if current_head != initial_head:
            result.reason = "events.jsonl changed during restore; aborting to preserve new events"
            return result
        if current_head[0] and min_idle_seconds > 0 and not session_is_idle(
            events_path, min_idle_seconds=min_idle_seconds
        ):
            result.status = "skipped"
            result.reason = "recently-written"
            return result
        if isinstance(head_prev, str):
            chain_err = _verify_predecessor_chain(resolved_dir, head_prev)
            if chain_err is not None:
                result.reason = chain_err
                return result

        os.replace(tmp_events, events_path)
        mtime_ns = manifest.get("original_mtime_ns")
        if isinstance(mtime_ns, int) and mtime_ns > 0:
            try:
                os.utime(events_path, ns=(mtime_ns, mtime_ns))
            except OSError:
                pass

        prev_num = journal_chain.segment_number(head_prev) if isinstance(head_prev, str) else 0
        assert prev_num is not None
        removed: list[str] = []
        for child in sorted(resolved_dir.iterdir()):
            seg_num = journal_chain.segment_number(child.name)
            if (
                seg_num is not None
                and seg_num > prev_num
                and journal_chain.is_plain_segment(child)
            ):
                child.unlink()
                removed.append(child.name)

        result.status = "restored"
        result.restored_bytes = written
        result.removed_segments = removed
        return result
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        result.reason = str(exc)
        return result
    finally:
        try:
            tmp_events.unlink(missing_ok=True)
        except OSError:
            pass
