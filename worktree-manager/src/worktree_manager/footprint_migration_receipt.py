"""Suite registry ``footprint.json`` receipt synthesis and rollback for ``footprint migrate``."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .footprint_migration_copy import first_indirect, move_aside, write_json_private, write_private

SUITE_FOOTPRINT_RECEIPT = "footprint.json"
SUITE_FOOTPRINT_SCHEMA = "copilot-extensions.suite-footprint"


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
    projects_doc: dict[str, Any], projects: dict[str, Any], repos: dict[str, Any],
) -> str:
    for key in ("default_project", "default"):
        explicit = projects_doc.get(key)
        if isinstance(explicit, str) and explicit in projects:
            return explicit
    names = sorted(str(name) for name in projects)
    for name in names:
        entry = projects.get(name)
        if isinstance(entry, dict) and (entry.get("default") is True or entry.get("primary") is True):
            return name
    for name in names:
        repo_entry = repos.get(name)
        if not isinstance(repo_entry, dict):
            return name
        if repo_entry.get("class") != "knowledge" and repo_entry.get("role") != "knowledge":
            return name
    return names[0]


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


def ensure_suite_footprint_receipt(
    home: Path, suite: Path, folder: Path, journal: dict[str, Any],
) -> dict[str, Any] | None:
    """Ensure ``<suite>/registry/footprint.json`` exists after a forward migration copy."""
    registry = suite / "registry"
    receipt_path = registry / SUITE_FOOTPRINT_RECEIPT
    link = first_indirect(suite, receipt_path)
    if link is not None:
        raise RuntimeError(f"destination passes through a symlink or junction: {link}")
    projects_doc = _read_yaml(registry / "projects.yaml")
    projects = projects_doc.get("projects")
    if not isinstance(projects, dict) or not projects:
        return None
    existing_default = _valid_existing_receipt(receipt_path, suite, projects)
    if existing_default is not None:
        record: dict[str, Any] = {
            "path": str(receipt_path), "created": False, "preserved": True,
            "defaultProject": existing_default,
        }
        journal["suiteFootprintReceipt"] = record
        return record
    repos_doc = _read_yaml(registry / "repos.yaml")
    raw_repos = repos_doc.get("repos")
    repos: dict[str, Any] = raw_repos if isinstance(raw_repos, dict) else {}
    config_doc = _read_yaml(registry / "config.yaml")
    default_project = _select_default_project(projects_doc, projects, repos)
    srcroot = _select_srcroot(home, config_doc, repos, default_project)
    had_prior = os.path.lexists(receipt_path)
    displaced_to: str | None = None
    if had_prior:
        dest = folder / "displaced" / "registry-footprint.json"
        move_aside(receipt_path, dest)
        displaced_to = str(dest)
    write_json_private(receipt_path, {
        "schema": SUITE_FOOTPRINT_SCHEMA,
        "version": 1,
        "root": str(suite),
        "default_project": default_project,
        "srcroot": srcroot,
    })
    record = {
        "path": str(receipt_path),
        "created": not had_prior,
        "defaultProject": default_project,
        "srcroot": srcroot,
        **({"displacedTo": displaced_to} if displaced_to is not None else {}),
    }
    journal["suiteFootprintReceipt"] = record
    return record


def restore_suite_footprint_receipt(journal: dict[str, Any] | None) -> dict[str, Any] | None:
    """Undo a migration-synthesized ``registry/footprint.json`` on rollback or failed apply."""
    if not isinstance(journal, dict):
        return None
    record = journal.get("suiteFootprintReceipt")
    if not isinstance(record, dict) or record.get("preserved") is True:
        return None
    raw_path = record.get("path")
    if not isinstance(raw_path, str) or not raw_path:
        return None
    target = Path(raw_path)
    displaced = record.get("displacedTo")
    if isinstance(displaced, str) and displaced and Path(displaced).is_file():
        write_private(target, Path(displaced).read_bytes())
        return {"path": raw_path, "restoredFrom": displaced}
    if record.get("created") is True:
        target.unlink(missing_ok=True)
        return {"path": raw_path, "removed": True}
    return None
