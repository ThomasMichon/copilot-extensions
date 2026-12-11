"""Suite registry ``footprint.json`` receipt synthesis and rollback for ``footprint migrate``."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Any

from .footprint_migration_copy import (
    first_indirect, json_bytes, move_aside, sha256, write_private,
)

SUITE_FOOTPRINT_RECEIPT = "footprint.json"
SUITE_FOOTPRINT_SCHEMA = "copilot-extensions.suite-footprint"
_DISPLACED_NAME = "registry-footprint.json"


def _read_yaml(path: Path) -> dict[str, Any]:
    import yaml

    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        value = yaml.safe_load(text)
    except yaml.YAMLError:
        return {}
    return value if isinstance(value, dict) else {}


def _expand(configured: str, home: Path) -> Path:
    if configured == "~" or configured.startswith(("~/", "~\\")):
        return home / configured[2:]
    return Path(os.path.expanduser(configured))


def _valid_existing_receipt(path: Path, suite: Path, projects: dict[str, Any]) -> str | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if (data.get("schema"), data.get("version"), data.get("root")) != (
        SUITE_FOOTPRINT_SCHEMA, 1, str(suite),
    ):
        return None
    default = data.get("default_project")
    return default if isinstance(default, str) and default in projects else None


def _select_default_project(
    projects_doc: dict[str, Any],
    projects: dict[str, Any],
    repos: dict[str, Any],
    config_doc: dict[str, Any],
) -> tuple[str | None, list[str]]:
    configured = config_doc.get("repo_name")
    if isinstance(configured, str) and configured in projects:
        return configured, []
    for key in ("default_project", "default"):
        explicit = projects_doc.get(key)
        if isinstance(explicit, str) and explicit in projects:
            return explicit, []
    names = sorted(str(name) for name in projects)
    marked = [
        name for name in names
        if isinstance(projects.get(name), dict)
        and (projects[name].get("default") is True or projects[name].get("primary") is True)
    ]
    if len(marked) == 1:
        return marked[0], []
    if len(marked) > 1:
        return None, marked
    non_knowledge = [
        name for name in names
        if not isinstance(repos.get(name), dict)
        or (repos[name].get("class") != "knowledge" and repos[name].get("role") != "knowledge")
    ]
    if len(non_knowledge) == 1:
        return non_knowledge[0], []
    if len(names) == 1:
        return names[0], []
    return None, non_knowledge or names


def _select_srcroot(
    home: Path, config_doc: dict[str, Any], repos: dict[str, Any], default_project: str,
) -> str:
    configured = config_doc.get("srcroot")
    if isinstance(configured, str) and configured.strip():
        return str(_expand(configured.strip(), home))
    repo_entry = repos.get(default_project)
    if isinstance(repo_entry, dict):
        for key in ("windows", "linux", "wsl", "macos", "anchor", "path"):
            raw = repo_entry.get(key)
            if isinstance(raw, str) and raw.strip():
                candidate = _expand(raw.strip(), home)
                if candidate.is_absolute() and candidate.parent != candidate:
                    return str(candidate.parent)
    return str(home / "src")


def _validated_paths(home: Path, suite: Path, folder: Path) -> tuple[Path, Path]:
    target = suite / "registry" / SUITE_FOOTPRINT_RECEIPT
    link = first_indirect(home, target)
    if link is not None:
        raise RuntimeError(f"destination passes through a symlink or junction: {link}")
    displaced = folder / "displaced" / _DISPLACED_NAME
    backup_link = first_indirect(home, displaced)
    if backup_link is not None:
        raise RuntimeError(f"displaced backup passes through a symlink or junction: {backup_link}")
    for label, candidate in (("destination receipt", target), ("displaced backup", displaced)):
        if os.path.lexists(candidate) and not stat.S_ISREG(os.lstat(candidate).st_mode):
            raise RuntimeError(f"{label} is not a regular file: {candidate}")
    return target, displaced


def _origin_migration_id(mid: str, record: dict[str, Any]) -> str:
    raw = record.get("originMigrationId")
    if isinstance(raw, str) and raw and Path(raw).name == raw and raw not in (".", ".."):
        return raw
    return mid


def _carried_record(
    origin: tuple[str, dict[str, Any]], *, default_project: str | None = None,
) -> dict[str, Any]:
    origin_mid, origin_rec = origin
    record: dict[str, Any] = {
        "state": "carried",
        "created": bool(origin_rec.get("created")),
        "displaced": bool(origin_rec.get("displaced")),
        "originMigrationId": origin_mid,
    }
    if isinstance(origin_rec.get("sha256After"), str):
        record["sha256After"] = origin_rec["sha256After"]
    if default_project is not None:
        record["defaultProject"] = default_project
    return record


def _reconcile_prior_unreverted(
    home: Path,
    suite: Path,
    prior_journals: list[dict[str, Any]],
    folder_for: Callable[[str], Path],
    current_journal: dict[str, Any],
) -> tuple[tuple[str, dict[str, Any]] | None, bool]:
    """Undo a leftover receipt from an earlier failed apply or interrupted/errored rollback."""
    by_id = {
        str(item["migrationId"]): item
        for item in prior_journals
        if isinstance(item.get("migrationId"), str) and item.get("migrationId")
    }
    errors: list[str] = []
    unresolved: tuple[str, dict[str, Any]] | None = None
    operator_owned = False

    def _note_operator_owned(record: Any) -> None:
        nonlocal operator_owned
        if isinstance(record, dict) and (
            record.get("preservedEdited") is True or record.get("preserved") is True
        ):
            operator_owned = True

    def _try_restore(mid: str, source: dict[str, Any]) -> None:
        nonlocal unresolved
        try:
            outcome = restore_suite_footprint_receipt(
                home, suite, folder_for(mid), source, folder_for=folder_for,
            )
            _note_operator_owned(outcome)
        except (OSError, ValueError, RuntimeError) as error:
            errors.append(f"{mid}: {type(error).__name__}: {error}")
            raw_rec = source.get("suiteFootprintReceipt")
            if (unresolved is None and isinstance(raw_rec, dict)
                    and raw_rec.get("preserved") is not True
                    and raw_rec.get("state") != "skipped"):
                unresolved = (_origin_migration_id(mid, raw_rec), dict(raw_rec))

    for prior in reversed(prior_journals):
        direction = prior.get("direction")
        state = prior.get("state")
        if direction == "new-to-legacy" and state in ("copied", "switched", "rolled-back"):
            if (prior.get("preservedReceiptOperatorOwned") is True
                    or (isinstance(prior.get("preservedReceiptSha256"), str)
                        and bool(prior["preservedReceiptSha256"]))):
                operator_owned = True
            reverted_id = prior.get("revertsMigrationId")
            if isinstance(reverted_id, str) and reverted_id in by_id:
                _note_operator_owned(by_id[reverted_id].get("suiteFootprintReceipt"))
                if state != "rolled-back" or prior.get("suiteFootprintReceiptError"):
                    _try_restore(reverted_id, by_id[reverted_id])
            break
        if direction != "legacy-to-new":
            continue
        if state in ("switched", "applied"):
            _note_operator_owned(prior.get("suiteFootprintReceipt"))
            break
        mid = prior.get("migrationId")
        if isinstance(mid, str) and mid and isinstance(prior.get("suiteFootprintReceipt"), dict):
            _try_restore(mid, prior)
    if errors:
        current_journal["priorReceiptCleanupErrors"] = errors
    return unresolved, operator_owned


def _preserve_edited_receipt(
    suite: Path, receipt_path: Path, projects: dict[str, Any] | None, *, digest: str | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "state": "preserved",
        "created": False,
        "preserved": True,
        "preservedEdited": True,
    }
    if digest is not None:
        record["sha256"] = digest
    from . import registered_suite

    try:
        default_name, _anchors = registered_suite.registrations(suite)
        record["defaultProject"] = default_name
        if not isinstance(projects, dict) or default_name not in projects:
            record["compatibilityWarning"] = (
                f"Preserved receipt default {default_name!r} is not in migrated projects.yaml"
            )
    except (OSError, ValueError) as warning:
        record["compatibilityWarning"] = str(warning)
    if "compatibilityWarning" not in record and _valid_existing_receipt(
        receipt_path, suite, projects or {},
    ) is None:
        record["compatibilityWarning"] = "Preserved receipt conflicts with migrated registry"
    return record


def ensure_suite_footprint_receipt(
    home: Path,
    suite: Path,
    folder: Path,
    journal: dict[str, Any],
    *,
    persist: Callable[[], object],
    prior_journals: Sequence[dict[str, Any]] = (),
    folder_for: Callable[[str], Path] | None = None,
) -> dict[str, Any] | None:
    """Ensure ``<suite>/registry/footprint.json`` exists after a forward migration copy."""
    if prior_journals and folder_for is not None:
        unresolved, operator_owned = _reconcile_prior_unreverted(
            home, suite, list(prior_journals), folder_for, journal,
        )
    else:
        unresolved, operator_owned = None, False
    receipt_path, displaced_path = _validated_paths(home, suite, folder)
    current_digest: str | None = None
    read_error: str | None = None
    if os.path.lexists(receipt_path):
        try:
            current_digest = sha256(receipt_path)
        except OSError as error:
            read_error = f"{type(error).__name__}: {error}"
    if unresolved is not None and read_error is not None:
        record = _carried_record(unresolved)
        record["compatibilityWarning"] = (
            f"Existing receipt could not be verified ({read_error}); kept in place"
        )
        journal["suiteFootprintReceipt"] = record
        return record
    preserved_edited = operator_owned and os.path.lexists(receipt_path)
    if unresolved is not None and current_digest is not None:
        expected_hash = unresolved[1].get("sha256After")
        prior_hash = unresolved[1].get("sha256Before")
        if isinstance(expected_hash, str) and current_digest != expected_hash:
            is_prior_receipt = (
                unresolved[1].get("displaced") is True
                and isinstance(prior_hash, str)
                and current_digest == prior_hash
            )
            unresolved = None
            if not is_prior_receipt:
                preserved_edited = True
    registry = suite / "registry"
    projects_doc = _read_yaml(registry / "projects.yaml")
    projects = projects_doc.get("projects")
    if not isinstance(projects, dict) or not projects:
        if preserved_edited and os.path.lexists(receipt_path):
            record = _preserve_edited_receipt(suite, receipt_path, None, digest=current_digest)
            journal["suiteFootprintReceipt"] = record
            return record
        if unresolved is not None:
            record = _carried_record(unresolved)
            journal["suiteFootprintReceipt"] = record
            return record
        return None
    existing_default = _valid_existing_receipt(receipt_path, suite, projects)
    if existing_default is not None:
        if unresolved is not None:
            record = _carried_record(unresolved, default_project=existing_default)
            journal["suiteFootprintReceipt"] = record
            return record
        record = {
            "state": "preserved", "created": False, "preserved": True,
            "defaultProject": existing_default,
        }
        if preserved_edited:
            record["preservedEdited"] = True
            if current_digest is not None:
                record["sha256"] = current_digest
        journal["suiteFootprintReceipt"] = record
        return record
    if preserved_edited and os.path.lexists(receipt_path):
        record = _preserve_edited_receipt(suite, receipt_path, projects, digest=current_digest)
        journal["suiteFootprintReceipt"] = record
        return record
    repos_doc = _read_yaml(registry / "repos.yaml")
    raw_repos = repos_doc.get("repos")
    repos: dict[str, Any] = raw_repos if isinstance(raw_repos, dict) else {}
    config_doc = _read_yaml(registry / "config.yaml")
    default_project, ambiguous = _select_default_project(projects_doc, projects, repos, config_doc)
    if default_project is None:
        if unresolved is not None:
            record = _carried_record(unresolved)
            record["reason"] = "ambiguous-default-project"
            record["candidates"] = ambiguous
            journal["suiteFootprintReceipt"] = record
            return record
        record = {
            "state": "skipped", "created": False,
            "reason": "ambiguous-default-project", "candidates": ambiguous,
        }
        journal["suiteFootprintReceipt"] = record
        return record
    srcroot = _select_srcroot(home, config_doc, repos, default_project)
    had_prior = os.path.lexists(receipt_path)
    payload = json_bytes({
        "schema": SUITE_FOOTPRINT_SCHEMA,
        "version": 1,
        "root": str(suite),
        "default_project": default_project,
        "srcroot": srcroot,
    })
    planned_digest = hashlib.sha256(payload).hexdigest()
    # Persist undo intent and exact planned digest before moving or writing so
    # retry after a crash never deletes or overwrites a recovery-created receipt.
    if unresolved is not None:
        origin_mid, origin_rec = unresolved
        created_flag = bool(origin_rec.get("created"))
        displaced_flag = bool(origin_rec.get("displaced"))
        should_move_prior = False
        record = {
            "state": "pending",
            "created": created_flag,
            "displaced": displaced_flag,
            "defaultProject": default_project,
            "srcroot": srcroot,
            "sha256After": planned_digest,
            "originMigrationId": origin_mid,
        }
    else:
        should_move_prior = had_prior
        record = {
            "state": "pending",
            "created": not had_prior,
            "displaced": had_prior,
            "defaultProject": default_project,
            "srcroot": srcroot,
            "sha256After": planned_digest,
        }
        if had_prior and current_digest is not None:
            record["sha256Before"] = current_digest
    journal["suiteFootprintReceipt"] = record
    persist()
    if should_move_prior:
        move_aside(receipt_path, displaced_path)
    write_private(receipt_path, payload)
    record["state"] = "written"
    from . import registered_suite

    try:
        registered_suite.registrations(suite)
    except ValueError as warning:
        record["compatibilityWarning"] = str(warning)
    return record


def restore_suite_footprint_receipt(
    home: Path,
    suite: Path,
    folder: Path,
    journal: dict[str, Any] | None,
    *,
    folder_for: Callable[[str], Path] | None = None,
) -> dict[str, Any] | None:
    """Undo an unchanged migration-owned ``registry/footprint.json`` on rollback or revert."""
    if not isinstance(journal, dict):
        return None
    record = journal.get("suiteFootprintReceipt")
    if not isinstance(record, dict) or record.get("state") == "skipped":
        return None
    if record.get("preserved") is True:
        if record.get("preservedEdited") is True and isinstance(record.get("sha256"), str):
            return {
                "path": str(suite / "registry" / SUITE_FOOTPRINT_RECEIPT),
                "preservedEdited": True,
                "sha256": record["sha256"],
            }
        return None
    backup_folder = folder
    raw_origin = record.get("originMigrationId")
    if isinstance(raw_origin, str) and raw_origin:
        if Path(raw_origin).name != raw_origin or raw_origin in (".", ".."):
            raise ValueError(f"invalid originMigrationId: {raw_origin!r}")
        backup_folder = folder_for(raw_origin) if folder_for is not None else folder.parent / raw_origin
    target, displaced = _validated_paths(home, suite, backup_folder)
    expected_hash = record.get("sha256After")
    prior_hash = record.get("sha256Before")
    if target.is_file() and isinstance(expected_hash, str):
        actual_hash = sha256(target)
        if actual_hash != expected_hash:
            if (record.get("displaced") is True
                    and isinstance(prior_hash, str) and actual_hash == prior_hash):
                return {"path": str(target), "alreadyAtPrior": True}
            return {"path": str(target), "preservedEdited": True, "sha256": actual_hash}
    if record.get("displaced") is True and displaced.is_file():
        write_private(target, displaced.read_bytes())
        return {"path": str(target), "restoredFrom": str(displaced)}
    if record.get("created") is True and os.path.lexists(target):
        target.unlink(missing_ok=True)
        return {"path": str(target), "removed": True}
    return None


def safe_restore_suite_footprint_receipt(
    home: Path,
    suite: Path,
    folder: Path,
    source_journal: dict[str, Any] | None,
    target_journal: dict[str, Any],
    *,
    folder_for: Callable[[str], Path] | None = None,
) -> None:
    """Best-effort receipt cleanup that never masks primary rollback or compensation."""
    try:
        outcome = restore_suite_footprint_receipt(
            home, suite, folder, source_journal, folder_for=folder_for,
        )
        if isinstance(outcome, dict) and outcome.get("preservedEdited") is True:
            target_journal["preservedReceiptOperatorOwned"] = True
            if isinstance(outcome.get("sha256"), str):
                target_journal["preservedReceiptSha256"] = outcome["sha256"]
    except (OSError, ValueError, RuntimeError) as error:
        target_journal["suiteFootprintReceiptError"] = f"{type(error).__name__}: {error}"
