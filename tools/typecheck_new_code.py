"""Whole-file strict selection without admitting an unchanged legacy project."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from tools.typecheck_bootstrap_views import INPUTS, SELECTOR_INPUTS, require_bootstrap_version
from tools.typecheck_programs import _run, git_environment
from tools.typecheck_source_views import (
    HARNESS_PREFIX, INSTALLATION_ENTRY, SourceViewError, _reject_directives,
)

if TYPE_CHECKING:
    from tools.typecheck import Project


def unchanged_cold_toolkit_moves(
    root: Path, base: str, head: str | None, changes: set[str],
) -> set[str]:
    """Keep generated source coverage across the byte-identical toolkit relocation."""
    old = "plugins/agent-worktrees/scripts/_runtime_admission/"
    new = "plugins/agent-worktrees/_runtime_admission/"
    if not any(path.startswith(new) for path in changes):
        return set()

    def moves(*revisions: str) -> set[str]:
        result = _run(
            ["git", "diff", "--name-status", "-z", "--find-renames=100%", "--diff-filter=R",
             *revisions, "--", old, new],
            root, env=git_environment(),
        )
        if result.returncode:
            raise SourceViewError(result.stderr.strip() or "Git toolkit relocation comparison failed")
        fields = result.stdout.rstrip("\0").split("\0") if result.stdout else []
        return {
            target
            for status, source, target in zip(fields[::3], fields[1::3], fields[2::3])
            if status == "R100" and source.startswith(old) and target == new + source[len(old):]
        }

    working = moves(base)
    return working if head is None else working & moves(base, head)


def select_new_code(
    root: Path, owners: dict[str, Project], changes: tuple[str, ...],
) -> dict[str, tuple[str, ...]]:
    """Expand changed physical files to the existing complete program contracts."""
    touched = set(changes)
    selected: dict[str, tuple[str, ...]] = {}
    projects = {owner.name: owner for owner in owners.values()}
    invocation = bool(touched.intersection((*INPUTS, *SELECTOR_INPUTS))) or any(
        path.startswith("libs/payload-invocation/") and path.endswith((".tmpl", ".json"))
        for path in touched
    )
    harness = any(
        path.startswith(HARNESS_PREFIX) and path.endswith((".sh", ".ps1", ".json"))
        for path in touched
    )
    for name, needed in (
        ("lib-payload-invocation", invocation), ("copilot-extensions-maintainer", harness),
    ):
        if needed and name not in projects:
            raise SourceViewError(f"{name}: changed program inputs lack their physical owner")
    for name, project in projects.items():
        files = tuple(path for path, owner in owners.items() if owner.name == name)
        changed = tuple(path for path in files if path in touched)
        complete = False
        if name == "lib-payload-invocation":
            complete = bool(changed) or invocation
            if complete:
                require_bootstrap_version(
                    "strict", (project.python_version, *project.additional_python_versions),
                )
        elif name == "copilot-extensions-maintainer":
            complete = bool(changed) or harness
        if INSTALLATION_ENTRY in files and changed:
            complete = True
        if complete:
            changed = files
        selected_paths = set(changed)
        for entry in files:
            if not entry.endswith(("/installation_context.py", "/_installation_context.py")):
                continue
            prefix = entry.rsplit("/", 1)[0] + "/"
            members = {
                path for path in files if path == entry or (
                    path.startswith(prefix + "_installation_context_")
                    and "/" not in path[len(prefix):]
                    and not path.endswith("_installation_context_worker.py")
                )
            }
            if touched.intersection(members):
                selected_paths.update(members)
        changed = tuple(path for path in files if path in selected_paths)
        if changed:
            for path in changed:
                _reject_directives(path, root.joinpath(*path.split("/")).read_bytes())
            selected[project.name] = changed
    return selected
