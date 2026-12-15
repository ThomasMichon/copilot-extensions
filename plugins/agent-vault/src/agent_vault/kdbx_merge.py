"""Conflict-safe KeePassXC database backup and ``keepassxc-cli merge`` helpers.

Protects synchronized KeePassXC databases (for example on OneDrive or another
optional user-state carrier) against concurrent-write duplicate conflicts by:

1. Taking an owner-private local backup snapshot (outside the synced folder)
   before mutating or merging the target database.
2. Detecting cloud-sync conflict copies sitting beside ``<stem>.kdbx``
   (such as ``<stem>-<HOST>.kdbx``, ``<stem> (1).kdbx``, or
   ``<stem>-conflict-*.kdbx``) without following symlinks or reparse points.
3. Merging conflict copies into the canonical database via
   ``keepassxc-cli merge -q -s``, verifying the target database still opens
   cleanly, rolling back from the backup on failure, and archiving merged
   conflict copies locally instead of deleting them blindly.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

from . import config

SCHEMA = "agent-vault.kdbx-merge"
DEFAULT_BACKUP_KEEP = 10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


@dataclass(frozen=True)
class MergeResult:
    """Structured result of merging one KeePassXC database into another."""

    ok: bool
    target: str
    source: str
    backup_path: str | None = None
    restored_from_backup: bool = False
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "target": self.target,
            "source": self.source,
            "backup_path": self.backup_path,
            "restored_from_backup": self.restored_from_backup,
            "detail": self.detail,
        }


def _is_ordinary_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return False
    if getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    return True


def _is_ordinary_dir(path: Path) -> bool:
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


def detect_conflict_copies(kpdb: Path) -> list[Path]:
    """Return sorted ordinary ``.kdbx`` conflict-copy siblings of *kpdb*.

    Matches common cloud-sync duplicate names sharing the exact database stem:
    - ``<stem>-<HOST>.kdbx`` (OneDrive machine-name suffix)
    - ``<stem> (<N>).kdbx`` / ``<stem> - Copy*.kdbx``
    - ``<stem>-conflict-*.kdbx`` / ``<stem>_conflict_*.kdbx``
    """
    target = kpdb.expanduser()
    parent = target.parent
    if not _is_ordinary_dir(parent):
        return []
    stem = target.stem
    suffix = target.suffix
    if not stem or suffix.casefold() != ".kdbx":
        return []
    escaped = re.escape(stem)
    pattern = re.compile(
        rf"^{escaped}(?:-[A-Za-z0-9._-]+|\s*\(\d+\)|\s*-\s*Copy(?:\s*\(\d+\))?|_conflict_[A-Za-z0-9._-]+)$",
        re.IGNORECASE,
    )
    target_folded = target.name.casefold()
    found: list[Path] = []
    for entry in sorted(parent.iterdir(), key=lambda p: p.name.casefold()):
        if entry.name.casefold() == target_folded:
            continue
        if entry.suffix.casefold() != ".kdbx":
            continue
        if not pattern.fullmatch(entry.stem):
            continue
        if _is_ordinary_file(entry):
            found.append(entry)
    return found


def _chmod_private(path: Path, mode: int) -> None:
    if os.name == "nt":
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def snapshot_backup(
    kpdb: Path,
    *,
    backup_dir: Path | None = None,
    keep: int = DEFAULT_BACKUP_KEEP,
) -> Path:
    """Atomically copy *kpdb* into *backup_dir* and retain the newest *keep* snapshots."""
    source = kpdb.expanduser()
    if not _is_ordinary_file(source):
        raise ValueError(f"KeePass database must be an ordinary file: {source}")
    dest_dir = (backup_dir or default_backup_dir()).expanduser()
    dest_dir.mkdir(parents=True, exist_ok=True)
    _chmod_private(dest_dir, 0o700)
    if not _is_ordinary_dir(dest_dir):
        raise ValueError(f"Backup directory must be an ordinary directory: {dest_dir}")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    nonce = uuid.uuid4().hex[:8]
    dest = dest_dir / f"{source.stem}.{stamp}-{nonce}.kdbx.bak"
    tmp = dest_dir / f".{dest.name}.tmp-{os.getpid()}"
    try:
        shutil.copyfile(source, tmp)
        _chmod_private(tmp, 0o600)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)

    if keep > 0:
        prefix = f"{source.stem}."
        existing = sorted(
            (
                p
                for p in dest_dir.iterdir()
                if p.name.startswith(prefix) and p.name.endswith(".kdbx.bak") and _is_ordinary_file(p)
            ),
            key=lambda p: p.name,
        )
        for stale in existing[:-keep]:
            stale.unlink(missing_ok=True)
    return dest


def _default_runner(
    argv: list[str],
    *,
    stdin: str,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        **no_window_kwargs(),
    )


def merge_databases(
    cli_path: str,
    target_kpdb: Path,
    source_kpdb: Path,
    password: str,
    *,
    source_password: str | None = None,
    backup_dir: Path | None = None,
    timeout: float = 30.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_runner,
) -> MergeResult:
    """Safely merge *source_kpdb* into *target_kpdb* using ``keepassxc-cli merge``.

    Takes a verified pre-merge backup of *target_kpdb*. If ``merge`` or the
    post-merge ``ls`` verification fails, restores *target_kpdb* from the backup
    and leaves *source_kpdb* untouched.
    """
    target = target_kpdb.expanduser()
    source = source_kpdb.expanduser()
    if not cli_path:
        return MergeResult(False, str(target), str(source), detail="keepassxc-cli is unavailable")
    if not _is_ordinary_file(target):
        return MergeResult(False, str(target), str(source), detail="target database is missing or not an ordinary file")
    if not _is_ordinary_file(source):
        return MergeResult(False, str(target), str(source), detail="source database is missing or not an ordinary file")
    if os.path.normcase(str(target.resolve())) == os.path.normcase(str(source.resolve())):
        return MergeResult(False, str(target), str(source), detail="target and source databases are the same file")

    backup = snapshot_backup(target, backup_dir=backup_dir)

    same_creds = source_password is None or source_password == password
    args = [cli_path, "merge", "-q"]
    stdin = password + "\n"
    if same_creds:
        args.append("-s")
    else:
        assert source_password is not None
        stdin += source_password + "\n"
    args.extend([str(target), str(source)])

    def _restore(reason: str) -> MergeResult:
        restored = False
        try:
            tmp = target.with_name(f".{target.name}.restore-{os.getpid()}")
            try:
                shutil.copyfile(backup, tmp)
                os.replace(tmp, target)
                restored = True
            finally:
                tmp.unlink(missing_ok=True)
        except OSError as exc:
            reason = f"{reason}; backup restore failed: {exc}"
        return MergeResult(
            ok=False,
            target=str(target),
            source=str(source),
            backup_path=str(backup),
            restored_from_backup=restored,
            detail=reason,
        )

    try:
        merged = runner(args, stdin=stdin, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return _restore(f"keepassxc-cli merge raised {type(exc).__name__}")
    if merged.returncode != 0:
        detail = (merged.stderr or merged.stdout).strip() or f"keepassxc-cli merge exited {merged.returncode}"
        return _restore(detail)

    try:
        verified = runner(
            [cli_path, "ls", "-q", str(target), "/"],
            stdin=password + "\n",
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001
        return _restore(f"post-merge verification raised {type(exc).__name__}")
    if verified.returncode != 0:
        detail = (verified.stderr or verified.stdout).strip() or "post-merge ls verification failed"
        return _restore(f"post-merge verification failed: {detail}")

    return MergeResult(
        ok=True,
        target=str(target),
        source=str(source),
        backup_path=str(backup),
        restored_from_backup=False,
        detail="merged and verified",
    )


def _archive_conflict(source: Path, archive_dir: Path) -> Path:
    archive_dir.mkdir(parents=True, exist_ok=True)
    _chmod_private(archive_dir, 0o700)
    if not _is_ordinary_dir(archive_dir):
        raise ValueError(f"Archive directory must be an ordinary directory: {archive_dir}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    nonce = uuid.uuid4().hex[:6]
    dest = archive_dir / f"{source.stem}.merged-{stamp}-{nonce}{source.suffix}"
    shutil.move(str(source), str(dest))
    _chmod_private(dest, 0o600)
    return dest


def reconcile_conflicts(
    cli_path: str | None,
    target_kpdb: Path,
    password: str | None,
    *,
    apply: bool = False,
    backup_dir: Path | None = None,
    archive_dir: Path | None = None,
    timeout: float = 30.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _default_runner,
) -> dict[str, Any]:
    """Inspect or merge cloud-sync conflict copies beside *target_kpdb*."""
    target = target_kpdb.expanduser()
    conflicts = detect_conflict_copies(target)
    if not conflicts:
        return {
            "schema": SCHEMA,
            "version": 1,
            "state": "clean",
            "apply": apply,
            "target": str(target),
            "conflicts": [],
            "results": [],
        }

    if not apply:
        return {
            "schema": SCHEMA,
            "version": 1,
            "state": "conflicts-detected",
            "apply": False,
            "target": str(target),
            "conflicts": [str(p) for p in conflicts],
            "results": [],
        }

    if not cli_path:
        return {
            "schema": SCHEMA,
            "version": 1,
            "state": "failed",
            "apply": True,
            "target": str(target),
            "conflicts": [str(p) for p in conflicts],
            "detail": "keepassxc-cli is unavailable",
            "results": [],
        }
    if password is None:
        return {
            "schema": SCHEMA,
            "version": 1,
            "state": "locked",
            "apply": True,
            "target": str(target),
            "conflicts": [str(p) for p in conflicts],
            "detail": "Vault is locked; unlock before merging conflict copies",
            "results": [],
        }

    dest_archive = (archive_dir or default_archive_dir()).expanduser()
    results: list[dict[str, Any]] = []
    any_failed = False
    for conflict in conflicts:
        res = merge_databases(
            cli_path,
            target,
            conflict,
            password,
            backup_dir=backup_dir,
            timeout=timeout,
            runner=runner,
        )
        row = res.to_dict()
        if res.ok:
            archived = _archive_conflict(conflict, dest_archive)
            row["archived_to"] = str(archived)
        else:
            any_failed = True
        results.append(row)

    return {
        "schema": SCHEMA,
        "version": 1,
        "state": "degraded" if any_failed else "merged",
        "apply": True,
        "target": str(target),
        "conflicts": [str(p) for p in conflicts],
        "results": results,
    }
