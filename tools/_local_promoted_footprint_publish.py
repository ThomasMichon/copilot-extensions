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

from collections.abc import Callable
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import time
from typing import Any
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
    backup_path: Path | None = None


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
    prior_backup_eligible: bool
    prior_commit: str | None
    had_prior_manifest: bool
    remove_stale_marketplace: bool
    prior_marker: bytes | None = None
    dirs: list[_DirRecord] = field(default_factory=list)
    files: list[_FileRecord] = field(default_factory=list)
    committed: bool = False
    rolled_back: bool = False
    retained_paths: list[Path] = field(default_factory=list)

    def commit(self, *, save_backup: bool = True) -> Path | None:
        """Finalize after selector replacement; optionally archive prior snapshot for rollback."""
        if self.committed or self.rolled_back:
            return None
        self.committed = True
        if self.remove_stale_marketplace:
            _publish.remove_persistent_marketplace(self.target)
        try:
            (self.target / _fs.IN_PROGRESS_MARKER_NAME).unlink(missing_ok=True)
        except OSError:
            pass
        saved_backup: Path | None = None
        if (
            save_backup
            and self.prior_backup_eligible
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
            backup_dir = dir_rec.backup_path or (self.backup_staging / dir_rec.name)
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
                if dir_rec.had_prior and os.path.lexists(backup_dir):
                    self.retained_paths.append(backup_dir)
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

        marker = self.target / _fs.IN_PROGRESS_MARKER_NAME
        if self.prior_marker is None:
            try:
                marker.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            _publish._write_file_atomic(
                marker, self.prior_marker, mode=0o600, deadline=cleanup_deadline,
            )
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


def repair_windows_footprint_acls(target: Path, *, deadline: float) -> bool:
    """Repair legacy Windows ACLs on an existing unchanged promoted footprint."""
    return _publish.repair_windows_footprint_acls(target, deadline=deadline)


def begin_constant_target_mirror(
    target: Path,
    staged: Path,
    *,
    has_marketplace: bool,
    deadline: float,
    retained_out: list[Path] | None = None,
    verify_prior_marketplace: bool = False,
) -> ConstantTargetTransaction:
    """Mirror verified ``staged`` directories and receipts into constant ``target`` transactionally."""
    preparation._remaining(deadline)
    had_prior_manifest, prior_was_flat, prior_commit, prior_manifest_bytes = _inspect_prior_manifest(target)
    marker = target / _fs.IN_PROGRESS_MARKER_NAME
    prior_marker = None
    if os.path.lexists(marker):
        _fs.ordinary(marker)
        if not stat.S_ISREG(marker.lstat().st_mode):
            raise _fs.LocalPromotionError(f"Invalid interrupted promotion marker: {marker}")
        with marker.open("rb") as stream:
            prior_marker = stream.read(16385)
        if len(prior_marker) > 16384:
            raise _fs.LocalPromotionError(f"Interrupted promotion marker exceeds size budget: {marker}")
    prior_backup_eligible = prior_marker is None and prior_was_flat
    if verify_prior_marketplace and prior_backup_eligible and prior_manifest_bytes is not None:
        try:
            _verify_existing_marketplace(target, json.loads(prior_manifest_bytes), deadline=deadline)
        except (OSError, UnicodeError, _fs.LocalPromotionError):
            prior_backup_eligible = False
            # The old bytes can still be needed for transaction rollback, but copying them
            # must not traverse links or read non-ordinary entries.
            prior_marketplace = target / _OPTIONAL_MARKETPLACE_DIR
            _fs.ordinary(prior_marketplace)
            if prior_marketplace.is_dir():
                _fs.ordinary_tree(prior_marketplace, deadline=deadline)
            prior_receipt = target / _OPTIONAL_MARKETPLACE_RECEIPT
            _fs.ordinary(prior_receipt)
            if os.path.lexists(prior_receipt):
                receipt_mode = prior_receipt.lstat().st_mode
                if not has_marketplace and stat.S_ISDIR(receipt_mode):
                    _fs.ordinary_tree(prior_receipt, deadline=deadline)
                elif not stat.S_ISREG(receipt_mode):
                    raise _fs.LocalPromotionError(f"Invalid incumbent marketplace receipt: {prior_receipt}")

    _publish._ensure_windows_explicit_user_dir_acl(target)
    nonce = uuid.uuid4().hex[:12]
    backup_staging = target.parent / f".{target.name}.backup-{nonce}"
    procutil_module("_daemon_instance_owner").mkdir_private(backup_staging)

    if prior_manifest_bytes is not None:
        _publish._write_temp_bytes(backup_staging / _fs.MANIFEST_NAME, prior_manifest_bytes, mode=0o600)

    # Persist crash-detectable transaction marker BEFORE mutating any live directory so a
    # hard termination (SIGKILL/power loss) mid-mirror fails closed for all readers.
    marker_payload = (
        json.dumps({"nonce": nonce, "backup": str(backup_staging)}, sort_keys=True) + "\n"
    ).encode("utf-8")
    _publish._write_file_atomic(
        marker, marker_payload, mode=0o600, deadline=deadline,
    )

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
        prior_backup_eligible=prior_backup_eligible,
        prior_commit=prior_commit,
        had_prior_manifest=had_prior_manifest,
        remove_stale_marketplace=not has_marketplace,
        prior_marker=prior_marker,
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
                        # Record rollback ownership immediately at src_dir before attempting any move.
                        rec = _DirRecord(
                            name=name, had_prior=True, used_exchange=True, backup_path=src_dir,
                        )
                        txn.dirs.append(rec)
                        try:
                            _fs.rename_directory(src_dir, backup_staging / name, deadline=deadline)
                            rec.backup_path = backup_staging / name
                        except BaseException:
                            pass
                raise

            if exchanged:
                # Record rollback ownership immediately at src_dir so a failed move never loses the old tree.
                rec = _DirRecord(
                    name=name, had_prior=True, used_exchange=True, backup_path=src_dir,
                )
                txn.dirs.append(rec)
                _fs.rename_directory(src_dir, backup_staging / name, deadline=deadline)
                rec.backup_path = backup_staging / name
            else:
                backup_dst = backup_staging / name
                shutil.copytree(dst_dir, backup_dst, symlinks=False)
                txn.dirs.append(
                    _DirRecord(name=name, had_prior=True, used_exchange=False, backup_path=backup_dst)
                )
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
        if not txn.rolled_back:
            for dir_rec in txn.dirs:
                if (
                    dir_rec.had_prior
                    and dir_rec.backup_path is not None
                    and os.path.lexists(dir_rec.backup_path)
                    and dir_rec.backup_path not in txn.retained_paths
                ):
                    txn.retained_paths.append(dir_rec.backup_path)
            if retained_out is not None:
                retained_out.extend(txn.retained_paths)
        raise


def _verify_existing_marketplace(
    staged: Path,
    manifest: dict[str, object],
    *,
    deadline: float,
) -> tuple[str, ...]:
    """Verify an existing marketplace, returning only unlisted Python bytecode paths."""
    import _local_promoted_marketplace as _marketplace

    preparation._remaining(deadline)
    if manifest.get("marketplace_dir") is None:
        _marketplace.verify_marketplace_absent(staged)
        return ()

    source_commit = manifest.get("source_commit")
    source_tree = manifest.get("source_tree")
    composition_tree = manifest.get("composition_tree")
    if (
        not isinstance(source_commit, str)
        or not isinstance(source_tree, str)
        or not isinstance(composition_tree, str)
    ):
        raise _fs.LocalPromotionError("Rollback backup manifest is missing source/composition provenance")
    market_root = staged / _marketplace.MARKETPLACE_DIR
    manifest_files = []
    for rel in _marketplace._MARKETPLACE_JSON_CANDIDATES:
        catalog = market_root / rel
        _fs.ordinary(catalog)
        if catalog.is_file():
            manifest_files.append(rel)
    if not manifest_files:
        raise _fs.LocalPromotionError(f"Rollback backup marketplace is missing marketplace.json: {market_root}")
    expected = _marketplace._parse_marketplace_plugins(
        (market_root / manifest_files[0]).read_text(encoding="utf-8"), label=manifest_files[0],
    )
    for secondary in manifest_files[1:]:
        if (
            _marketplace._parse_marketplace_plugins(
                (market_root / secondary).read_text(encoding="utf-8"), label=secondary,
            )
            != expected
        ):
            raise _fs.LocalPromotionError("Rollback backup marketplace catalogs disagree")
    return _marketplace.verify_marketplace(
        staged,
        source_commit=source_commit,
        source_tree=source_tree,
        composition_tree=composition_tree,
        expected_plugins=expected,
        deadline=deadline,
        allow_unlisted_bytecode=True,
    )


def restore_constant_target(
    output: Path,
    backup_dir: Path,
    *,
    validator: Any,
    verify_contents: Callable[..., Any],
    project_key_for_component: Callable[[str], str],
    replace_selector: Callable[[Path, Path], None],
    selector_confirms_unpublished: Callable[[Path, tuple[int, int] | None], bool],
    deadline: float,
) -> dict[str, Any]:
    """Transactionally restore constant-target ``output`` from a verified rollback backup."""
    preparation._remaining(deadline)
    target = output.absolute()
    backup = backup_dir.absolute()
    _fs.ordinary(target)
    _fs.ordinary(backup)
    if not backup.is_dir():
        raise _fs.LocalPromotionError(f"Rollback backup directory does not exist: {backup}")
    validated = validator.validate_promoted_directory(backup, deadline=deadline)
    if validated.get("kind") != _fs.LOCAL_KIND:
        raise _fs.LocalPromotionError(f"Rollback backup is not a {_fs.LOCAL_KIND} footprint: {backup}")
    backup_manifest = validated.get("manifest")
    if not isinstance(backup_manifest, dict) or backup_manifest.get("generation_dir") is not None:
        raise _fs.LocalPromotionError(
            f"Rollback backup must be a constant-target footprint without generation_dir: {backup}"
        )
    raw_apps = backup_manifest.get("apps")
    raw_components = backup_manifest.get("components")
    if (
        not isinstance(raw_apps, list)
        or not isinstance(raw_components, list)
        or not all(isinstance(item, str) for item in (*raw_apps, *raw_components))
    ):
        raise _fs.LocalPromotionError(f"Rollback backup manifest lacks valid apps/components: {backup}")
    selected_apps = tuple(raw_apps)
    expected_project_keys = frozenset(project_key_for_component(comp) for comp in raw_components)

    lock_path = target.parent / f".{target.name}.promote.lock"
    with _fs.promotion_lock(lock_path, deadline=deadline):
        _fs.assert_safe_replace_target(target)
        staged = target.parent / f".{target.name}.restore-{uuid.uuid4().hex[:12]}"
        temp_manifest: Path | None = None
        temp_manifest_identity: tuple[int, int] | None = None
        mirror_txn: ConstantTargetTransaction | None = None
        retained_paths: list[Path] = []
        published = False
        try:
            shutil.copytree(backup, staged, symlinks=False)
            _fs.ordinary_tree(staged, deadline=deadline)
            verify_contents(
                staged,
                selected_apps=selected_apps,
                expected_project_keys=expected_project_keys,
                source_commit=backup_manifest["source_commit"],
                source_tree=backup_manifest["source_tree"],
                deadline=deadline,
            )
            for rel in _verify_existing_marketplace(staged, backup_manifest, deadline=deadline):
                _fs.relative_member(staged / _OPTIONAL_MARKETPLACE_DIR, rel, label="unlisted bytecode").unlink()
            has_marketplace = backup_manifest.get("marketplace_dir") is not None
            with _fs.hold_footprint_lease(target, exclusive=True, deadline=deadline):
                created_target = False
                created_owner_marker = False
                try:
                    created_target = not os.path.lexists(target)
                    if created_target:
                        preparation._private_output_directory(target)
                    owner_marker = target / _fs.OWNER_MARKER_NAME
                    if not os.path.lexists(target / _fs.MANIFEST_NAME):
                        created_owner_marker = not os.path.lexists(owner_marker)
                        _fs.write_owner_marker(target)
                    mirror_txn = begin_constant_target_mirror(
                        target, staged, has_marketplace=has_marketplace, deadline=deadline,
                        retained_out=retained_paths,
                    )
                    temp_manifest = _fs.write_selector_temp(target, backup_manifest)
                    temp_stat = temp_manifest.lstat()
                    temp_manifest_identity = (temp_stat.st_dev, temp_stat.st_ino)
                    replace_selector(temp_manifest, target / _fs.MANIFEST_NAME)
                    temp_manifest = None
                    published = True
                    owner_marker.unlink(missing_ok=True)
                    mirror_txn.commit(save_backup=False)
                    mirror_txn = None
                    validator.validate_promoted_directory(target, deadline=deadline)
                finally:
                    if temp_manifest is not None:
                        temp_manifest.unlink(missing_ok=True)
                    if not published:
                        definitely_unpublished = selector_confirms_unpublished(
                            target, temp_manifest_identity,
                        )
                        if not definitely_unpublished:
                            (target / _fs.OWNER_MARKER_NAME).unlink(missing_ok=True)
                            if mirror_txn is not None:
                                try:
                                    mirror_txn.commit(save_backup=False)
                                except Exception:  # noqa: BLE001
                                    (target / _fs.IN_PROGRESS_MARKER_NAME).unlink(missing_ok=True)
                        elif mirror_txn is not None:
                            try:
                                mirror_txn.rollback()
                            except Exception:  # noqa: BLE001
                                pass
                            if not mirror_txn.rolled_back:
                                retained_paths.extend(mirror_txn.retained_paths)
                        if (
                            definitely_unpublished
                            and created_owner_marker
                            and os.path.lexists(target / _fs.OWNER_MARKER_NAME)
                        ):
                            (target / _fs.OWNER_MARKER_NAME).unlink(missing_ok=True)
                        if (
                            definitely_unpublished
                            and created_target
                            and not os.path.lexists(target / _fs.MANIFEST_NAME)
                            and os.path.lexists(target)
                        ):
                            shutil.rmtree(target, ignore_errors=True)
            return {
                "action": "restored",
                "output": str(target),
                "backup": str(backup),
                "manifest": backup_manifest,
            }
        finally:
            if temp_manifest is not None:
                temp_manifest.unlink(missing_ok=True)
            retained_in_staged = any(
                os.path.lexists(p) and p.resolve().is_relative_to(staged.resolve())
                for p in retained_paths
            )
            if not retained_in_staged and os.path.lexists(staged):
                shutil.rmtree(staged, ignore_errors=True)
