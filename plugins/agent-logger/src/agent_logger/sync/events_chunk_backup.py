"""Verified pre-chunk ZIP backups, session ownership, and safe rollback."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_logger import journal_chain
from agent_logger.sync.events_chunk_schema import parse_existing_prefix, utc_now_iso
from agent_logger.sync.events_prune import session_is_idle
from agent_logger.sync.events_rotate import _INUSE_RE, _hold_in_use, _pid_alive
from agent_logger.sync.provenance import durable_replace, fsync_directory, is_link_or_reparse

DEFAULT_BACKUP_SUBDIR = "events-backups"

_BACKUP_MANIFEST_MEMBER = "backup-manifest.json"
_BACKUP_EVENTS_MEMBER = "events.jsonl"
_BACKUP_SCHEMA_VERSION = 1
_COPY_CHUNK_BYTES = 1024 * 1024
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class BackupError(RuntimeError):
    """Raised when creating, verifying, or restoring a pre-chunk ZIP backup fails."""


class SessionOwnershipError(RuntimeError):
    """Raised when exclusive runtime-compatible session ownership cannot be held."""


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


def _other_session_owner(session_dir: Path, *, ignore_pid: int | None = None) -> str | None:
    """Return why another live owner holds ``session_dir``, else ``None``."""
    try:
        names = sorted(os.listdir(session_dir))
    except OSError as exc:
        return f"unreadable: {exc}"
    for name in names:
        m = _INUSE_RE.match(name)
        if not m:
            continue
        pid, kind = int(m.group(1)), m.group(2)
        if ignore_pid is not None and pid == ignore_pid:
            continue
        if kind == "hold" and _hold_in_use(session_dir / name):
            return f"hold-locked:{pid}"
        if kind == "lock" and _pid_alive(pid):
            return f"owner-alive:{pid}"
    return None


@contextlib.contextmanager
def acquire_session_ownership(session_dir: Path) -> Iterator[None]:
    """Hold runtime-compatible ``inuse.<pid>.hold`` + ``inuse.<pid>.lock`` markers.

    Prevents Copilot CLI (and concurrent ``agent-logger`` maintenance commands)
    from adopting the session during final validation, publication, and restore
    cleanup. Raises :class:`SessionOwnershipError` if another owner is active.
    """
    my_pid = os.getpid()
    existing = _other_session_owner(session_dir)
    if existing:
        raise SessionOwnershipError(existing)

    hold_path = session_dir / f"inuse.{my_pid}.hold"
    lock_path = session_dir / f"inuse.{my_pid}.lock"
    win_handle: int | None = None
    posix_fd: int | None = None
    created_lock = False

    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateFileW.restype = wintypes.HANDLE
            # GENERIC_READ | GENERIC_WRITE (0xC0000000), dwShareMode=0 (exclusive),
            # CREATE_ALWAYS (2)
            handle = kernel32.CreateFileW(str(hold_path), 0xC0000000, 0, None, 2, 0x80, None)
            if handle == wintypes.HANDLE(-1).value:
                raise SessionOwnershipError(f"hold-lock-failed:{ctypes.get_last_error()}")
            win_handle = int(handle)
        else:
            import fcntl

            fd = os.open(hold_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(fd)
                raise SessionOwnershipError(f"hold-lock-failed:{exc}") from exc
            posix_fd = fd

        lock_path.write_text(f"{my_pid}\n", encoding="utf-8")
        created_lock = True

        # Re-check for any other owner that raced us before our hold landed.
        racer = _other_session_owner(session_dir, ignore_pid=my_pid)
        if racer:
            raise SessionOwnershipError(racer)

        yield
    finally:
        if created_lock:
            with contextlib.suppress(OSError):
                lock_path.unlink(missing_ok=True)
        if sys.platform == "win32":
            if win_handle is not None:
                import ctypes

                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.CloseHandle(win_handle)
                with contextlib.suppress(OSError):
                    hold_path.unlink(missing_ok=True)
        else:
            if posix_fd is not None:
                import fcntl

                with contextlib.suppress(OSError):
                    fcntl.flock(posix_fd, fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    os.close(posix_fd)
                with contextlib.suppress(OSError):
                    hold_path.unlink(missing_ok=True)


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


def _collect_predecessor_digests(
    session_dir: Path, first_previous: str
) -> tuple[dict[str, str] | None, str | None]:
    """Walk the linked predecessor chain from ``first_previous`` and hash each segment."""
    digests: dict[str, str] = {}
    current_name: str | None = first_previous
    current_num: int | None = None
    seen = 0
    while current_name is not None and seen < 100_000:
        num = journal_chain.segment_number(current_name)
        if num is None or (current_num is not None and num >= current_num):
            return None, f"invalid predecessor link {current_name!r}"
        seg_path = session_dir / current_name
        if not seg_path.exists() or not journal_chain.is_plain_segment(seg_path):
            return None, f"required predecessor segment missing or invalid: {current_name}"
        prefix = journal_chain.PrefixFilter()
        next_prev: str | None = None
        seg_sha = hashlib.sha256()
        try:
            with open(seg_path, "rb") as fh:
                while prefix.state != "done":
                    raw = fh.readline()
                    if not raw:
                        break
                    seg_sha.update(raw)
                    history, found = prefix.accept(raw)
                    if history:
                        break
                    next_prev = next_prev or found
                while True:
                    chunk = fh.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    seg_sha.update(chunk)
        except OSError as exc:
            return None, f"failed reading predecessor segment {current_name}: {exc}"
        digests[current_name] = seg_sha.hexdigest()
        current_num = num
        current_name = next_prev
        seen += 1
    return digests, None


def _verify_predecessor_chain(
    session_dir: Path,
    first_previous: str,
    expected_digests: dict[str, str] | None = None,
) -> str | None:
    """Verify every linked predecessor segment exists, is valid, and matches recorded digests."""
    actual, err = _collect_predecessor_digests(session_dir, first_previous)
    if err is not None or actual is None:
        return err or "failed to verify predecessor chain"
    if expected_digests is not None:
        if set(actual.keys()) != set(expected_digests.keys()):
            return "predecessor segment chain no longer matches backup manifest"
        for name, expected_sha in expected_digests.items():
            if actual.get(name) != expected_sha:
                return f"predecessor segment {name} content changed since backup"
    return None


def open_private_binary(path: Path) -> Any:
    """Create ``path`` exclusively with owner-only permissions (0600 on POSIX)."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    raw_fd = os.open(path, flags, 0o600)
    return os.fdopen(raw_fd, "wb")


def validate_session_backup_dir(
    backup_root: Path,
    session_dir: Path,
    session_id: str,
    *,
    excluded_roots: tuple[Path, ...] = (),
) -> Path:
    """Validate and return the per-session backup directory outside managed session stores."""
    validate_session_id(session_id)
    resolved_session = session_dir.resolve()
    resolved_root = backup_root.expanduser().resolve()
    raw_dest = resolved_root / session_id
    if raw_dest.exists() and not is_plain_directory(raw_dest):
        raise BackupError("session backup directory must be a plain directory")
    resolved_dest = raw_dest.resolve()

    forbidden: list[Path] = [resolved_session]
    if resolved_session.parent.name == "session-state":
        forbidden.append(resolved_session.parent)
    for root in excluded_roots:
        forbidden.append(root.expanduser().resolve())

    for candidate in (resolved_root, resolved_dest):
        for store in forbidden:
            try:
                candidate.relative_to(store)
            except ValueError:
                pass
            else:
                raise BackupError("backup directory must be outside managed session stores")
    return resolved_dest


def create_events_backup(
    events_path: Path,
    backup_root: Path,
    *,
    session_id: str,
    head_previous_file: str | None,
    max_chunk_bytes: int,
    excluded_roots: tuple[Path, ...] = (),
) -> BackupInfo:
    """Write and verify a lossless owner-only ZIP backup outside managed session stores."""
    if not journal_chain.is_plain_segment(events_path) or not events_path.exists():
        raise BackupError(f"events file is missing or not a plain file: {events_path}")

    session_backup_dir = validate_session_backup_dir(
        backup_root,
        events_path.parent,
        session_id,
        excluded_roots=excluded_roots,
    )
    predecessor_digests: dict[str, str] | None = None
    if head_previous_file is not None:
        predecessor_digests, pred_err = _collect_predecessor_digests(
            events_path.parent.resolve(), head_previous_file
        )
        if pred_err is not None:
            raise BackupError(pred_err)

    st_before = events_path.stat()
    session_backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not is_plain_directory(session_backup_dir):
        raise BackupError("session backup directory is not a plain directory")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    nonce = secrets.token_hex(6)
    final_zip = session_backup_dir / f"events-{stamp}-{nonce}.zip"
    tmp_zip = session_backup_dir / f".{final_zip.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"

    created_utc = utc_now_iso()
    src_sha = hashlib.sha256()
    copied_bytes = 0

    try:
        # Pre-create with owner-only permissions (0600 on POSIX) before writing content.
        with open_private_binary(tmp_zip) as zip_stream:
            with zipfile.ZipFile(
                zip_stream,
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

                manifest: dict[str, Any] = {
                    "schema_version": _BACKUP_SCHEMA_VERSION,
                    "session_id": session_id,
                    "created_utc": created_utc,
                    "original_bytes": copied_bytes,
                    "original_mtime_ns": st_before.st_mtime_ns,
                    "original_sha256": src_sha.hexdigest(),
                    "head_previous_file": head_previous_file,
                    "predecessor_digests": predecessor_digests,
                    "max_chunk_bytes": max_chunk_bytes,
                }
                zf.writestr(
                    _BACKUP_MANIFEST_MEMBER,
                    json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                )
            zip_stream.flush()
            os.fsync(zip_stream.fileno())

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

        # Publish without overwriting any existing backup archive: os.link fails
        # atomically with FileExistsError if another creator claimed the same name.
        for _ in range(16):
            try:
                os.link(tmp_zip, final_zip)
                break
            except FileExistsError:
                final_zip = session_backup_dir / f"events-{stamp}-{secrets.token_hex(6)}.zip"
        else:
            raise BackupError("could not allocate a unique backup archive filename")
        fsync_directory(session_backup_dir)
        tmp_zip.unlink(missing_ok=True)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_zip.unlink(missing_ok=True)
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
        with acquire_session_ownership(resolved_dir):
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
                    raw_digests = manifest.get("predecessor_digests")
                    expected_digests: dict[str, str] | None = None
                    if raw_digests is not None:
                        if not isinstance(raw_digests, dict) or not all(
                            isinstance(k, str) and isinstance(v, str)
                            for k, v in raw_digests.items()
                        ):
                            result.reason = "backup manifest has malformed predecessor_digests"
                            return result
                        expected_digests = raw_digests
                    chain_err = _verify_predecessor_chain(
                        resolved_dir, head_prev, expected_digests=expected_digests
                    )
                    if chain_err is not None:
                        result.reason = chain_err
                        return result

                sha = hashlib.sha256()
                written = 0
                with zf.open(_BACKUP_EVENTS_MEMBER, "r") as src, open_private_binary(tmp_events) as dst:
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

            # Confirm the extracted head's actual journal_link predecessor matches
            # the manifest so a mismatched manifest can never delete live predecessors.
            extracted_prev, _ = parse_existing_prefix(tmp_events)
            if extracted_prev != head_prev:
                result.reason = (
                    f"extracted head predecessor {extracted_prev!r} does not match "
                    f"manifest head_previous_file {head_prev!r}"
                )
                return result

            # Predecessor validation already ran above while holding exclusive
            # session ownership; now perform final directory, stat, and idleness checks
            # immediately before atomic swap and cleanup.
            if not is_plain_directory(raw_session_dir):
                result.reason = "session directory changed or became a link during restore"
                return result
            current_head = _snapshot_head_stat(events_path)
            if current_head != initial_head:
                result.reason = (
                    "events.jsonl changed during restore; aborting to preserve new events"
                )
                return result
            if current_head[0] and not session_is_idle(
                events_path, min_idle_seconds=min_idle_seconds
            ):
                result.status = "skipped"
                result.reason = "recently-written"
                return result

            durable_replace(tmp_events, events_path)
            mtime_ns = manifest.get("original_mtime_ns")
            if isinstance(mtime_ns, int) and mtime_ns > 0:
                with contextlib.suppress(OSError):
                    os.utime(events_path, ns=(mtime_ns, mtime_ns))

            prev_num = (
                journal_chain.segment_number(head_prev) if isinstance(head_prev, str) else 0
            )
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
            if removed:
                fsync_directory(resolved_dir)

            result.status = "restored"
            result.restored_bytes = written
            result.removed_segments = removed
            return result
    except SessionOwnershipError as exc:
        result.status = "skipped"
        result.reason = f"session in use ({exc})"
        return result
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        result.reason = str(exc)
        return result
    finally:
        with contextlib.suppress(OSError):
            tmp_events.unlink(missing_ok=True)
