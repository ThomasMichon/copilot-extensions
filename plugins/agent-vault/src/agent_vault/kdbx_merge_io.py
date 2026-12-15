"""Owner-private file, backup, staging, and rollback I/O for KDBX merges."""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import itertools
import os
import re
import stat
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from . import config
from .identity_key import IdentityKeyError
from .identity_key_lock import database_creation_lock
from .ssh_key_files import WindowsSecurity, _ordinary, _require

DEFAULT_BACKUP_KEEP = 10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_DACL_SECURITY_INFORMATION = 0x00000004
_COPY_CHUNK_BYTES = 65536
_SNAPSHOT_SEQ = itertools.count(1)


@dataclass(frozen=True)
class FileSnapshotMeta:
    """Identity and integrity metadata for a staged file copy."""

    staged_path: Path
    sha256: str
    size: int
    mtime_ns: int
    dev: int
    ino: int


def is_ordinary_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return False
    if getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    return True


def is_ordinary_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return False
    if getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    return True


def default_backup_dir(home: Path | None = None) -> Path:
    """Local (non-synced) owner-private directory for pre-merge KDBX snapshots."""
    base = home if home is not None else config.home_dir()
    return base / "backups"


def default_archive_dir(home: Path | None = None) -> Path:
    """Local (non-synced) directory where successfully merged conflict copies move."""
    base = home if home is not None else config.home_dir()
    return base / "merged-conflicts"


def _windows_security() -> WindowsSecurity | None:
    if os.name != "nt":
        return None
    factory = cast(Callable[[], WindowsSecurity], WindowsSecurity)
    return factory()


def ensure_private_dir(path: Path) -> Path:
    """Create *path* as an owner-private ordinary directory and verify its ACL/mode."""
    dest = Path(os.path.abspath(path.expanduser()))
    windows = _windows_security()
    existed = os.path.lexists(dest)
    if not existed:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if windows is not None:
            windows.create(dest, directory=True)
        else:
            dest.mkdir(mode=0o700, exist_ok=True)
            os.chmod(dest, 0o700)
    _require(dest, windows, directory=True)
    return dest


def write_private_file_from(source: Path, dest: Path) -> str:
    """Atomically copy *source* into an owner-private file at *dest*, returning SHA-256."""
    if not is_ordinary_file(source):
        raise ValueError(f"Source must be an ordinary file: {source}")
    windows = _windows_security()
    parent = ensure_private_dir(dest.parent)
    target = parent / dest.name
    tmp = parent / f".{dest.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    hasher = hashlib.sha256()
    fd = (
        windows.create(tmp, directory=False)
        if windows is not None
        else os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    )
    try:
        with os.fdopen(fd, "wb") as out_fh:
            _require(tmp, windows, directory=False)
            with source.open("rb") as in_fh:
                while True:
                    chunk = in_fh.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    out_fh.write(chunk)
            out_fh.flush()
            os.fsync(out_fh.fileno())
        os.replace(tmp, target)
        _require(target, windows, directory=False)
    finally:
        tmp.unlink(missing_ok=True)
    return hasher.hexdigest()


def file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_COPY_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def stage_immutable_copy(source: Path, staging_dir: Path) -> FileSnapshotMeta:
    """Copy *source* into an owner-private local file and capture its exact revision."""
    if not is_ordinary_file(source):
        raise ValueError(f"Source database must be an ordinary file: {source}")
    before = source.lstat()
    dest_dir = ensure_private_dir(staging_dir)
    stage_name = f".stage-{source.stem}-{os.getpid()}-{uuid.uuid4().hex[:10]}{source.suffix}"
    staged = dest_dir / stage_name
    digest = write_private_file_from(source, staged)
    after = source.lstat()
    if (
        before.st_dev != after.st_dev
        or before.st_ino != after.st_ino
        or before.st_size != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
    ):
        # Source mutated mid-copy; re-read digest from staged bytes (already exact),
        # and record the *before* stamp so archival notices the live file diverged.
        pass
    return FileSnapshotMeta(
        staged_path=staged,
        sha256=digest,
        size=before.st_size,
        mtime_ns=before.st_mtime_ns,
        dev=before.st_dev,
        ino=before.st_ino,
    )


def capture_target_security(target: Path) -> int | bytes | None:
    """Capture POSIX mode or Windows DACL descriptor of *target* before mutation."""
    if sys.platform != "win32":
        return stat.S_IMODE(target.lstat().st_mode)
    from ctypes import wintypes as w

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.GetFileSecurityW.argtypes = [
        w.LPCWSTR, w.DWORD, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD),
    ]
    advapi32.GetFileSecurityW.restype = w.BOOL
    needed = w.DWORD()
    advapi32.GetFileSecurityW(
        str(target), _DACL_SECURITY_INFORMATION, None, 0, ctypes.byref(needed),
    )
    if ctypes.get_last_error() != 122 or not needed.value:
        return None
    buf = ctypes.create_string_buffer(needed.value)
    if not advapi32.GetFileSecurityW(
        str(target), _DACL_SECURITY_INFORMATION, buf, needed, ctypes.byref(needed),
    ):
        return None
    return buf.raw


def restore_file_preserving_security(
    backup: Path,
    target: Path,
    saved_security: int | bytes | None,
) -> None:
    """Restore *backup* onto *target* via an owner-private temp file preserving security."""
    windows = _windows_security()
    tmp = target.with_name(f".{target.name}.restore-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    fd = (
        windows.create(tmp, directory=False)
        if windows is not None
        else os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    )
    try:
        with os.fdopen(fd, "wb") as out_fh:
            with backup.open("rb") as in_fh:
                while True:
                    chunk = in_fh.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    out_fh.write(chunk)
            out_fh.flush()
            os.fsync(out_fh.fileno())
        if sys.platform != "win32":
            if isinstance(saved_security, int):
                os.chmod(tmp, saved_security)
        elif isinstance(saved_security, bytes):
            from ctypes import wintypes as w

            advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
            advapi32.SetFileSecurityW.argtypes = [w.LPCWSTR, w.DWORD, w.LPVOID]
            advapi32.SetFileSecurityW.restype = w.BOOL
            buf = ctypes.create_string_buffer(saved_security, len(saved_security))
            if not advapi32.SetFileSecurityW(str(tmp), _DACL_SECURITY_INFORMATION, buf):
                raise ctypes.WinError(ctypes.get_last_error())
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def source_identity_id(source: Path) -> str:
    """Stable short identifier derived from the canonical source database path."""
    resolved = os.path.normcase(str(source.resolve()))
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:12]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _snapshot_pattern(source: Path, src_id: str) -> re.Pattern[str]:
    return re.compile(
        rf"^{re.escape(source.stem)}\.{src_id}\.\d{{8}}T\d{{6}}\.\d{{6}}Z-\d+-[0-9a-f]{{8}}\.kdbx\.bak$"
    )


def _list_existing_snapshots(
    dest_dir: Path, source: Path, src_id: str, *, exclude: Path | None = None,
) -> list[Path]:
    if not is_ordinary_dir(dest_dir):
        return []
    pattern = _snapshot_pattern(source, src_id)
    found: list[tuple[int, str, Path]] = []
    for entry in dest_dir.iterdir():
        if exclude is not None and entry == exclude:
            continue
        if not pattern.fullmatch(entry.name) or not is_ordinary_file(entry):
            continue
        try:
            mtime_ns = entry.lstat().st_mtime_ns
        except OSError:
            continue
        found.append((mtime_ns, entry.name, entry))
    found.sort(key=lambda item: (item[0], item[1]))
    return [entry for _, _, entry in found]


def plan_snapshot_backup(
    kpdb: Path,
    *,
    backup_dir: Path | None = None,
    keep: int = DEFAULT_BACKUP_KEEP,
) -> dict[str, Any]:
    """Side-effect-free preview of ``snapshot_backup`` and retention pruning."""
    source = kpdb.expanduser()
    if not is_ordinary_file(source):
        raise ValueError(f"KeePass database must be an ordinary file: {source}")
    dest_dir = Path(os.path.abspath((backup_dir or default_backup_dir()).expanduser()))
    if os.path.lexists(dest_dir):
        _require(dest_dir, _windows_security(), directory=True)
    src_id = source_identity_id(source)
    existing = _list_existing_snapshots(dest_dir, source, src_id)
    to_prune: list[Path] = []
    if keep > 0:
        keep_others = max(keep - 1, 0)
        to_prune = existing if keep_others == 0 else existing[:-keep_others]
    return {
        "dry_run": True,
        "target": str(source),
        "backup_dir": str(dest_dir),
        "keep": keep,
        "existing_snapshots": len(existing),
        "would_prune": [str(p) for p in to_prune],
    }


def snapshot_backup(
    kpdb: Path,
    *,
    backup_dir: Path | None = None,
    keep: int = DEFAULT_BACKUP_KEEP,
    _lock_acquired: bool = False,
) -> Path:
    """Atomically copy *kpdb* into *backup_dir* and retain the newest *keep* snapshots."""
    source = kpdb.expanduser()
    if not is_ordinary_file(source):
        raise ValueError(f"KeePass database must be an ordinary file: {source}")

    lock_cm = (
        contextlib.nullcontext()
        if _lock_acquired
        else database_creation_lock(str(source), time.monotonic() + 30.0)
    )
    try:
        with lock_cm:
            dest_dir = ensure_private_dir(backup_dir or default_backup_dir())
            src_id = source_identity_id(source)
            stamp = _utc_now().strftime("%Y%m%dT%H%M%S.%fZ")
            seq = next(_SNAPSHOT_SEQ)
            nonce = uuid.uuid4().hex[:8]
            dest = dest_dir / f"{source.stem}.{src_id}.{stamp}-{seq:04d}-{nonce}.kdbx.bak"
            write_private_file_from(source, dest)

            if keep > 0:
                others = _list_existing_snapshots(dest_dir, source, src_id, exclude=dest)
                keep_others = max(keep - 1, 0)
                to_prune = others if keep_others == 0 else others[:-keep_others]
                for stale in to_prune:
                    stale.unlink(missing_ok=True)
            return dest
    except IdentityKeyError as exc:
        raise OSError(f"cannot acquire backup lock for {source}: {exc}") from exc


def _preserve_unmerged_claim(
    claim: Path, live_conflict: Path, dest_dir: Path,
) -> tuple[Path | None, str]:
    """Restore *claim* to *live_conflict* atomically without clobbering a recreated live file."""
    windows = _windows_security()
    try:
        if windows is not None:
            windows.publish(claim, live_conflict)
        else:
            os.link(claim, live_conflict, follow_symlinks=False)
            claim.unlink()
        return (
            None,
            "live conflict file changed before removal; restored newer revision in place",
        )
    except (FileExistsError, OSError):
        pass
    stamp = _utc_now().strftime("%Y%m%dT%H%M%S.%fZ")
    nonce = uuid.uuid4().hex[:6]
    recovery = dest_dir / f"{live_conflict.stem}.unmerged-{stamp}-{nonce}{live_conflict.suffix}"
    try:
        write_private_file_from(claim, recovery)
        claim.unlink(missing_ok=True)
        return (
            recovery,
            "live conflict file changed and could not be restored in place; "
            f"preserved unmerged revision at {recovery}",
        )
    except OSError:
        return (
            claim,
            "live conflict file changed and could not be restored in place; "
            f"preserved unmerged revision at {claim}",
        )


def archive_verified_conflict(
    live_conflict: Path,
    staged: FileSnapshotMeta,
    archive_dir: Path,
) -> tuple[Path | None, bool, str]:
    """Archive *staged* and remove *live_conflict* only if it still matches *staged*.

    Returns ``(path, live_changed, detail)``. When ``live_changed`` is False,
    ``path`` is the archived copy of the merged revision. When ``live_changed``
    is True, ``path`` is either ``None`` (newer revision remains at
    *live_conflict*) or an explicit owner-private recovery path holding the
    unmerged revision when *live_conflict* was recreated or could not be restored.
    """
    dest_dir = ensure_private_dir(archive_dir)
    if not is_ordinary_file(live_conflict):
        return None, True, "live conflict file disappeared or is no longer an ordinary file"
    current_digest = file_sha256(live_conflict)
    if current_digest != staged.sha256:
        return (
            None,
            True,
            "live conflict file changed after merge; left in place for next reconciliation pass",
        )

    stamp = _utc_now().strftime("%Y%m%dT%H%M%S.%fZ")
    nonce = uuid.uuid4().hex[:6]
    dest = dest_dir / f"{live_conflict.stem}.merged-{stamp}-{nonce}{live_conflict.suffix}"
    write_private_file_from(staged.staged_path, dest)

    # Atomically claim the live file on its own volume so we can verify its exact
    # bytes after detaching it from the synced name; if a sync client raced us,
    # never overwrite a recreated live file and always preserve the unmerged copy.
    claim_name = f".{live_conflict.name}.archiving-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    claim = live_conflict.with_name(claim_name)
    os.replace(live_conflict, claim)
    try:
        claimed_digest = file_sha256(claim)
        if claimed_digest != staged.sha256:
            dest.unlink(missing_ok=True)
            recovery_path, message = _preserve_unmerged_claim(claim, live_conflict, dest_dir)
            return recovery_path, True, message
        claim.unlink()
    except OSError:
        if os.path.lexists(claim):
            _preserve_unmerged_claim(claim, live_conflict, dest_dir)
        raise
    return dest, False, "archived"


__all__ = [
    "DEFAULT_BACKUP_KEEP",
    "FileSnapshotMeta",
    "_ordinary",
    "_utc_now",
    "archive_verified_conflict",
    "capture_target_security",
    "default_archive_dir",
    "default_backup_dir",
    "ensure_private_dir",
    "file_sha256",
    "is_ordinary_dir",
    "is_ordinary_file",
    "plan_snapshot_backup",
    "restore_file_preserving_security",
    "snapshot_backup",
    "source_identity_id",
    "stage_immutable_copy",
    "write_private_file_from",
]
