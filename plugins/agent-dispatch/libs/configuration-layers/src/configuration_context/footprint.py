"""Read-only path arithmetic for the standalone application footprint.

An application slot runs at ``<suite>/apps/<application>/versions/<v>/.venv``.
Its Worktrees configuration owner is the sibling application root and its
registry is ``<suite>/registry``. Detection follows the running interpreter,
never inherited root variables, so an invocation stays on its own footprint.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from configuration_layers import ConfigurationError

SUITE_DIRECTORY = ".copilot-extensions"
LEGACY_REGISTRY_DIRECTORY = ".agent-worktrees"  # marketplace-isolation: allow registry
_FOLLOW_SCHEMA = "copilot-extensions.footprint-follow"
_PROJECT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_FOLLOW_BOUND = 256 * 1024


def application_root(
    application: str, *, prefix: str | os.PathLike[str] | None = None,
    origin: str | os.PathLike[str] | None = None,
) -> Path | None:
    """The running application-footprint root, or None for any other layout.

    ``origin`` (normally the caller's ``__file__``) must be installed in the
    running environment, so a source checkout never borrows a slot's identity.
    """
    environment = Path(sys.prefix if prefix is None else prefix)
    slot = environment.parent
    root = slot.parent.parent
    if (
        environment.name != ".venv" or slot.parent.name != "versions"
        or root.name != application or root.parent.name != "apps"
    ):
        return None
    if origin is not None and not Path(origin).resolve().is_relative_to(environment.resolve()):
        return None
    return root


def worktrees_runtime_root(application: Path) -> Path:
    """The sibling Worktrees application root that owns configuration reads."""
    return application.parent / "agent-worktrees"


def registry_root(application: Path) -> Path:
    """The suite registry that replaces the legacy ``~/.agent-worktrees`` registry."""
    return application.parent.parent / "registry"


def retained_runtime_sdk(prefix: str | os.PathLike[str] | None = None) -> Path | None:
    """The executing slot's retained runtime resolver, never a borrowed copy."""
    environment = Path(sys.prefix if prefix is None else prefix)
    # Only a nested version-slot ``.venv`` keeps the SDK beside it; a legacy
    # POSIX ``<root>/.venv -> versions/<v>`` link keeps it inside the target.
    nested = environment.name == ".venv" and environment.parent.parent.name == "versions"
    slot = environment.parent if nested else environment
    path = slot / ".runtime-bootstrap" / "versioned_runtime.py"
    return path if path.is_file() and not path.is_symlink() else None


def _cell_key(cell: object) -> str:
    path = Path(os.path.abspath(str(cell)))
    # The footprint migration relocates <profile>/.agent-worktrees to
    # <profile>/.copilot-extensions/registry; both name the same native cell.
    if path.name == "registry" and path.parent.name == SUITE_DIRECTORY:
        path = path.parent.parent / LEGACY_REGISTRY_DIRECTORY
    return os.path.normcase(str(path))


def same_installation_cell(first: object, second: object) -> bool:
    """Whether two native registry cells are the same cell on either footprint."""
    return _cell_key(first) == _cell_key(second)


def same_owner(fresh: Mapping[str, Any], delivered: Mapping[str, Any]) -> bool:
    """Whether a delivered context names the same repository and native cell."""
    return fresh["repository_id"] == delivered["repository_id"] and same_installation_cell(
        fresh["installation_cell"], delivered["installation_cell"],
    )


def _ordinary_below_home(home: Path, path: Path) -> bool:
    """Allow the profile's physical ancestry, not redirection within the profile."""
    relative = path.relative_to(home)
    if ".." in relative.parts:
        return False
    current = home
    for part in relative.parts:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            return False
    return True


def _small_file(home: Path, path: Path, bound: int) -> bytes:
    if not _ordinary_below_home(home, path):
        raise ValueError("routing metadata is redirected within the profile")
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
        or info.st_size > bound
        or (hasattr(os, "getuid") and info.st_uid != os.getuid())
    ):
        raise ValueError("routing metadata is not a small ordinary owned file")
    with path.open("rb") as stream:
        data = stream.read(bound + 1)
    if len(data) > bound:
        raise ValueError("routing metadata exceeds its read budget")
    return data


def _selected(suite: Path) -> str:
    try:
        raw = _small_file(suite.parent, suite / "install-footprint", 8)
    except FileNotFoundError:
        return "legacy"
    for side in (b"legacy", b"new"):
        if raw in (side, side + b"\n", side + b"\r\n"):
            return side.decode("ascii")
    raise ValueError("invalid install footprint selector")


def _no_duplicates(entries: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in entries:
        if key in result:
            raise ValueError("ambiguous footprint routing metadata")
        result[key] = value
    return result


# The Manager's suite-root project map excludes these installation-owned children.
_SUITE_OWNED = frozenset({
    "apps", "registry", "repos", "footprint-migration", "footprint-writers", "maintenance",
    "maintenance.json", "install-footprint", "update", "update-driver", "installer-diagnostics",
    "bin", "logs",
})


def _project_pair(row: dict[str, Any], home: Path, suite: Path) -> tuple[Path, Path]:
    name, old, new = row.get("app"), row.get("legacy"), row.get("new")
    if (
        not isinstance(name, str) or not isinstance(old, str) or not isinstance(new, str)
        or _PROJECT_NAME.fullmatch(name) is None or name.endswith(".")
    ):
        raise ValueError("invalid project routing root")
    legacy, current = Path(old), Path(new)
    if (
        legacy.parent != home or legacy == home / LEGACY_REGISTRY_DIRECTORY
        or current != suite / "repos" / name or "only" in row
    ):
        raise ValueError("project pair is not within the default profile")
    skip = row.get("skip", [])
    if not isinstance(skip, list) or not all(isinstance(item, str) for item in skip):
        raise ValueError("invalid project routing exclusions")
    if (legacy == suite and set(skip) != _SUITE_OWNED) or (legacy != suite and skip):
        raise ValueError("unexpected project routing exclusions")
    return legacy, current


def _followed_project_root(
    home: Path, suite: Path, *, selected: str, root: Path | None,
) -> Path | None:
    old_registry, new_registry = home / LEGACY_REGISTRY_DIRECTORY, suite / "registry"
    raw = _small_file(home, suite / "footprint-migration" / "selected.json", _FOLLOW_BOUND)
    row = json.loads(raw, object_pairs_hook=_no_duplicates)
    if (
        not isinstance(row, dict) or row.get("schema") != _FOLLOW_SCHEMA
        or type(row.get("version")) is not int or row["version"] != 1
        or not isinstance(row.get("migrationId"), str) or not row["migrationId"]
        or not isinstance(row.get("roots"), list)
    ):
        raise ValueError("unrecognized footprint routing record")
    registries = 0
    projects: list[dict[str, Any]] = []
    for entry in row["roots"]:
        if not isinstance(entry, dict):
            raise ValueError("invalid footprint routing root")
        if entry.get("kind") == "registry":
            registries += (
                entry.get("app") == "agent-worktrees" and entry.get("legacy") == str(old_registry)
                and entry.get("new") == str(new_registry)
            )
        elif entry.get("kind") == "project":
            projects.append(entry)
    if registries != 1 or any(
        not _ordinary_below_home(home, path) for path in (old_registry, new_registry)
    ):
        raise ValueError("default registry pair is unconfirmed")
    if root is None:
        return None
    source, destination = ("legacy", "new") if selected == "new" else ("new", "legacy")
    matches = [
        entry for entry in projects
        if isinstance(entry.get(source), str) and Path(entry[source]) == root
    ]
    if not matches:
        if selected == "legacy" and root.is_relative_to(suite / "repos"):
            raise ValueError("selected project root has no verified reverse route")
        return root
    if len(matches) != 1:
        raise ValueError("ambiguous project root routing")
    legacy, current = _project_pair(matches[0], home, suite)
    target = current if selected == "new" else legacy
    if (
        sum(isinstance(entry.get(destination), str) and Path(entry[destination]) == target
            for entry in projects) != 1
        or any(not _ordinary_below_home(home, path) for path in (legacy, current))
    ):
        raise ValueError("project root route is ambiguous or redirected")
    return target


def route_delivered_report(report: dict[str, Any], home: Path) -> dict[str, Any]:
    """Follow a launch-time default-cell report through the Manager's published state map."""
    suite = home / SUITE_DIRECTORY
    context = report["context"]
    cell = Path(context["installation_cell"])
    old_registry, new_registry = home / LEGACY_REGISTRY_DIRECTORY, suite / "registry"
    if cell not in (old_registry, new_registry):
        return report
    try:
        selected = _selected(suite)
        if (selected == "new") == (cell == new_registry):
            return report
        raw = report.get("repository_machine_root")
        original_root = Path(raw) if isinstance(raw, str) else None
        root = _followed_project_root(
            home, suite, selected=selected, root=original_root,
        )
        result = {**report, "context": {
            **context, "installation_cell": str(new_registry if selected == "new" else old_registry),
        }}
        if root is not None and root != original_root:
            result["repository_machine_root"] = str(root)
        if _selected(suite) != selected:
            raise ValueError("footprint selection changed during configuration routing")
        return result
    except (OSError, ValueError, RuntimeError) as error:
        raise ConfigurationError(
            "Inherited configuration footprint routing is unconfirmed",
        ) from error
