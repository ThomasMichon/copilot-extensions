"""Suite registry ``footprint.json`` receipt synthesis and rollback for ``footprint migrate``."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import hashlib
import json
import os
from pathlib import Path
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
    return target, displaced


def _reconcile_prior_unreverted(
    home: Path,
    suite: Path,
    prior_journals: list[dict[str, Any]],
    folder_for: Callable[[str], Path],
    current_journal: dict[str, Any],
) -> None:
    """Undo a leftover receipt from an earlier failed apply or interrupted/errored rollback."""
    by_id = {
        str(item["migrationId"]): item
        for item in prior_journals
        if isinstance(item.get("migrationId"), str) and item.get("migrationId")
    }
    errors: list[str] = []

    def _try_restore(mid: str, source: dict[str, Any]) -> None:
        try:
            restore_suite_footprint_receipt(home, suite, folder_for(mid), source)
        except (OSError, ValueError, RuntimeError) as error:
            errors.append(f"{mid}: {type(error).__name__}: {error}")

    for prior in reversed(prior_journals):
        direction = prior.get("direction")
        state = prior.get("state")
        if direction == "new-to-legacy" and state in ("copied", "switched", "rolled-back"):
            reverted_id = prior.get("revertsMigrationId")
            if isinstance(reverted_id, str) and reverted_id in by_id:
                if state != "rolled-back" or prior.get("suiteFootprintReceiptError"):
                    _try_restore(reverted_id, by_id[reverted_id])
            break
        if direction != "legacy-to-new":
            continue
        if state in ("switched", "applied"):
            break
        mid = prior.get("migrationId")
        if isinstance(mid, str) and mid and isinstance(prior.get("suiteFootprintReceipt"), dict):
            _try_restore(mid, prior)
    if errors:
        current_journal["priorReceiptCleanupErrors"] = errors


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
        _reconcile_prior_unreverted(home, suite, list(prior_journals), folder_for, journal)
    receipt_path, displaced_path = _validated_paths(home, suite, folder)
    registry = suite / "registry"
    projects_doc = _read_yaml(registry / "projects.yaml")
    projects = projects_doc.get("projects")
    if not isinstance(projects, dict) or not projects:
        return None
    existing_default = _valid_existing_receipt(receipt_path, suite, projects)
    if existing_default is not None:
        record: dict[str, Any] = {
            "state": "preserved", "created": False, "preserved": True,
            "defaultProject": existing_default,
        }
        journal["suiteFootprintReceipt"] = record
        return record
    repos_doc = _read_yaml(registry / "repos.yaml")
    raw_repos = repos_doc.get("repos")
    repos: dict[str, Any] = raw_repos if isinstance(raw_repos, dict) else {}
    config_doc = _read_yaml(registry / "config.yaml")
    default_project, ambiguous = _select_default_project(projects_doc, projects, repos, config_doc)
    if default_project is None:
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
    record = {
        "state": "pending",
        "created": not had_prior,
        "displaced": had_prior,
        "defaultProject": default_project,
        "srcroot": srcroot,
        "sha256After": planned_digest,
    }
    journal["suiteFootprintReceipt"] = record
    persist()
    if had_prior:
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
    home: Path, suite: Path, folder: Path, journal: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Undo an unchanged migration-owned ``registry/footprint.json`` on rollback or revert."""
    if not isinstance(journal, dict):
        return None
    record = journal.get("suiteFootprintReceipt")
    if not isinstance(record, dict) or record.get("preserved") is True or record.get("state") == "skipped":
        return None
    target, displaced = _validated_paths(home, suite, folder)
    expected_hash = record.get("sha256After")
    if target.is_file() and isinstance(expected_hash, str) and sha256(target) != expected_hash:
        return {"path": str(target), "preservedEdited": True}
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
) -> None:
    """Best-effort receipt cleanup that never masks primary rollback or compensation."""
    try:
        restore_suite_footprint_receipt(home, suite, folder, source_journal)
    except (OSError, ValueError, RuntimeError) as error:
        target_journal["suiteFootprintReceiptError"] = f"{type(error).__name__}: {error}"
