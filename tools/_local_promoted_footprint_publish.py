"""Transactional constant-target mirroring for local promoted footprints.

Mirrors a fully validated staged promotion snapshot directly over the constant
target directory (``<output>/apps``, ``<output>/wheels``, ``<output>/source``,
``<output>/install-source.json``, optional ``<output>/marketplace`` and
``<output>/marketplace-manifest.json``, and ``<output>/promoted-footprint.json``)
so no volatile ``generations/<id>`` path ever appears in active manifests or
worktree overlays.

Uses atomic Linux ``renameat2(RENAME_EXCHANGE)`` when supported (zero extra
copy; exchanged-out directories directly form the rollback backup) and falls
back to copy-backup plus ordered in-place per-file atomic sync on Windows and
non-exchange filesystems (zero missing-directory window, zero symlinks).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import sys
import time
import uuid

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import _local_promoted_footprint_fs as _fs
import _local_promoted_marketplace_publish as _publish
import prepare_runtime_source as preparation
from source_preparation_process import procutil_module

_REQUIRED_DIRS = ("apps", _fs.WHEELS_DIR, _fs.SOURCE_DIR)
_OPTIONAL_MARKETPLACE_DIR = _publish.MARKETPLACE_DIR
_REQUIRED_FILES = (_fs.INSTALL_SOURCE_NAME,)
_OPTIONAL_MARKETPLACE_RECEIPT = _publish.MARKETPLACE_MANIFEST_NAME
_ROLLBACK_MIN_BUDGET_SECONDS = _publish._ROLLBACK_MIN_BUDGET_SECONDS


@dataclass
class _DirRecord:
    name: str
    had_prior: bool
    used_exchange: bool


@dataclass
class _FileRecord:
    name: str
    had_prior: bool


@dataclass
class ConstantTargetTransaction:
    """Retains prior live footprint artifacts until ``promoted-footprint.json`` commits."""

    target: Path
    backup_staging: Path
    nonce: str
    deadline: float
    prior_was_flat: bool
    prior_commit: str | None
    had_prior_manifest: bool
    remove_stale_marketplace: bool
    dirs: list[_DirRecord] = field(default_factory=list)
    files: list[_FileRecord] = field(default_factory=list)
    committed: bool = False
    rolled_back: bool = False

    def commit(self, *, save_backup: bool = True) -> Path | None:
        """Finalize after selector replacement; optionally archive prior snapshot for rollback."""
        if self.committed or self.rolled_back:
            return None
        self.committed = True
        if self.remove_stale_marketplace:
            _publish.remove_persistent_marketplace(self.target)
        saved_backup: Path | None = None
        if (
            save_backup
            and self.prior_was_flat
            and self.had_prior_manifest
            and os.path.lexists(self.backup_staging / _fs.MANIFEST_NAME)
        ):
            backups_dir = _fs.backups_root(self.target)
            _fs.ordinary(backups_dir)
            if not os.path.lexists(backups_dir):
                procutil_module("_daemon_instance_owner").mkdir_private(backups_dir)
            else:
                _fs.check_trusted_directory(backups_dir)
            commit_tag = (self.prior_commit or "prior")[:12]
            destination = backups_dir / f"{commit_tag}-{self.nonce}"
            _fs.rename_directory(self.backup_staging, destination, deadline=self.deadline)
            saved_backup = destination
        elif os.path.lexists(self.backup_staging):
            shutil.rmtree(self.backup_staging, ignore_errors=True)
        return saved_backup

    def rollback(self) -> None:
        """Restore all mirrored directories, receipts, and manifest; retain backups if restoration fails."""
        if self.committed or self.rolled_back:
            return
        cleanup_deadline = max(self.deadline, time.monotonic() + _ROLLBACK_MIN_BUDGET_SECONDS)
        errors: list[Exception] = []

        for dir_rec in reversed(self.dirs):
            live_dir = self.target / dir_rec.name
            backup_dir = self.backup_staging / dir_rec.name
            try:
                if not dir_rec.had_prior:
                    if os.path.lexists(live_dir):
                        shutil.rmtree(live_dir)
                else:
                    if not os.path.lexists(backup_dir):
                        raise OSError(f"Missing footprint rollback directory backup: {backup_dir}")
                    if os.path.lexists(live_dir):
                        if not (dir_rec.used_exchange and _publish._exchange_directories(backup_dir, live_dir)):
                            _publish._sync_directory_in_place(
                                backup_dir, live_dir, deadline=cleanup_deadline,
                            )
                    else:
                        _fs.rename_directory(backup_dir, live_dir, deadline=cleanup_deadline)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        for file_rec in reversed(self.files):
            live_file = self.target / file_rec.name
            backup_file = self.backup_staging / file_rec.name
            try:
                if file_rec.had_prior:
                    if not os.path.lexists(backup_file):
                        raise OSError(f"Missing footprint rollback file backup: {backup_file}")
                    backup_bytes = backup_file.read_bytes()
                    live_matches = (
                        os.path.lexists(live_file)
                        and live_file.read_bytes() == backup_bytes
                    )
                    if not live_matches:
                        _publish._write_file_atomic(
                            live_file, backup_bytes, mode=0o600, deadline=cleanup_deadline,
                        )
                elif os.path.lexists(live_file):
                    _publish._unlink_file_with_retry(live_file, deadline=cleanup_deadline)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        try:
            live_manifest = self.target / _fs.MANIFEST_NAME
            backup_manifest = self.backup_staging / _fs.MANIFEST_NAME
            if self.had_prior_manifest:
                if not os.path.lexists(backup_manifest):
                    raise OSError(f"Missing footprint manifest backup: {backup_manifest}")
                backup_bytes = backup_manifest.read_bytes()
                live_matches = (
                    os.path.lexists(live_manifest)
                    and live_manifest.read_bytes() == backup_bytes
                )
                if not live_matches:
                    _publish._write_file_atomic(
                        live_manifest, backup_bytes, mode=0o600, deadline=cleanup_deadline,
                    )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

        if errors:
            raise errors[0]

        self.rolled_back = True
        if os.path.lexists(self.backup_staging):
            shutil.rmtree(self.backup_staging, ignore_errors=True)


def _inspect_prior_manifest(target: Path) -> tuple[bool, bool, str | None, bytes | None]:
    """Return ``(had_prior, prior_was_flat, prior_commit, raw_bytes)`` for existing ``target``."""
    manifest_path = target / _fs.MANIFEST_NAME
    if not os.path.lexists(manifest_path):
        return False, False, None, None
    _fs.ordinary(manifest_path)
    raw = manifest_path.read_bytes()
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        return True, False, None, raw
    if not isinstance(parsed, dict):
        return True, False, None, raw
    is_flat = (
        parsed.get("schema") == _fs.MANIFEST_SCHEMA
        and parsed.get("kind") == _fs.LOCAL_KIND
        and parsed.get("generation_dir") is None
        and all((target / name).is_dir() for name in _REQUIRED_DIRS)
        and (target / _fs.INSTALL_SOURCE_NAME).is_file()
    )
    commit = parsed.get("source_commit") if isinstance(parsed.get("source_commit"), str) else None
    return True, is_flat, commit, raw


def begin_constant_target_mirror(
    target: Path,
    staged: Path,
    *,
    has_marketplace: bool,
    deadline: float,
) -> ConstantTargetTransaction:
    """Mirror verified ``staged`` directories and receipts into constant ``target`` transactionally."""
    preparation._remaining(deadline)
    nonce = uuid.uuid4().hex[:12]
    backup_staging = target.parent / f".{target.name}.backup-{nonce}"
    procutil_module("_daemon_instance_owner").mkdir_private(backup_staging)

    had_prior_manifest, prior_was_flat, prior_commit, prior_manifest_bytes = _inspect_prior_manifest(target)
    if prior_manifest_bytes is not None:
        _publish._write_temp_bytes(backup_staging / _fs.MANIFEST_NAME, prior_manifest_bytes, mode=0o600)

    dir_names = [*_REQUIRED_DIRS]
    file_names = [*_REQUIRED_FILES]
    if has_marketplace:
        dir_names.append(_OPTIONAL_MARKETPLACE_DIR)
        file_names.append(_OPTIONAL_MARKETPLACE_RECEIPT)

    txn = ConstantTargetTransaction(
        target=target,
        backup_staging=backup_staging,
        nonce=nonce,
        deadline=deadline,
        prior_was_flat=prior_was_flat,
        prior_commit=prior_commit,
        had_prior_manifest=had_prior_manifest,
        remove_stale_marketplace=not has_marketplace,
    )

    try:
        for name in dir_names:
            preparation._remaining(deadline)
            src_dir = staged / name
            dst_dir = target / name
            _fs.ordinary(src_dir)
            _fs.ordinary(dst_dir)
            if not src_dir.is_dir():
                raise _fs.LocalPromotionError(f"Staged footprint is missing directory: {src_dir}")
            had_prior = os.path.lexists(dst_dir)
            if not had_prior:
                _fs.rename_directory(src_dir, dst_dir, deadline=deadline)
                txn.dirs.append(_DirRecord(name=name, had_prior=False, used_exchange=False))
                continue

            live_stat = dst_dir.lstat()
            live_identity_before = (live_stat.st_dev, live_stat.st_ino)
            exchanged = False
            try:
                exchanged = _publish._exchange_directories(src_dir, dst_dir)
            except BaseException:
                if os.path.lexists(src_dir):
                    src_stat = src_dir.lstat()
                    if (src_stat.st_dev, src_stat.st_ino) == live_identity_before:
                        # Exchange completed before interruption; preserve old live tree for rollback.
                        _fs.rename_directory(src_dir, backup_staging / name, deadline=deadline)
                        txn.dirs.append(_DirRecord(name=name, had_prior=True, used_exchange=True))
                raise

            if exchanged:
                # src_dir now atomically holds the previous live dst_dir; move into backup_staging.
                _fs.rename_directory(src_dir, backup_staging / name, deadline=deadline)
                txn.dirs.append(_DirRecord(name=name, had_prior=True, used_exchange=True))
            else:
                shutil.copytree(dst_dir, backup_staging / name, symlinks=False)
                txn.dirs.append(_DirRecord(name=name, had_prior=True, used_exchange=False))
                _publish._sync_directory_in_place(src_dir, dst_dir, deadline=deadline)

        for name in file_names:
            preparation._remaining(deadline)
            src_file = staged / name
            dst_file = target / name
            _fs.ordinary(src_file)
            _fs.ordinary(dst_file)
            if not src_file.is_file():
                raise _fs.LocalPromotionError(f"Staged footprint is missing file: {src_file}")
            had_prior = os.path.lexists(dst_file)
            if had_prior:
                _publish._write_temp_bytes(backup_staging / name, dst_file.read_bytes(), mode=0o600)
            txn.files.append(_FileRecord(name=name, had_prior=had_prior))
            _publish._write_file_atomic(dst_file, src_file.read_bytes(), mode=0o600, deadline=deadline)

        # If prior flat footprint had a marketplace and new commit ships none, preserve it in backup.
        if not has_marketplace and prior_was_flat:
            prior_mp = target / _OPTIONAL_MARKETPLACE_DIR
            prior_receipt = target / _OPTIONAL_MARKETPLACE_RECEIPT
            if os.path.lexists(prior_mp) and prior_mp.is_dir():
                shutil.copytree(prior_mp, backup_staging / _OPTIONAL_MARKETPLACE_DIR, symlinks=False)
            if os.path.lexists(prior_receipt) and prior_receipt.is_file():
                _publish._write_temp_bytes(
                    backup_staging / _OPTIONAL_MARKETPLACE_RECEIPT,
                    prior_receipt.read_bytes(),
                    mode=0o600,
                )

        return txn
    except BaseException:
        try:
            txn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
