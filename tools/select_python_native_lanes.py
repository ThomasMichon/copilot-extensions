#!/usr/bin/env python3
"""Select affected subsystems for .github/workflows/python-selection-native.yml.

Reads changed paths from git (merge-base diff on pull_request) and emits boolean
outputs for each subsystem so narrow PRs do not run the full native portfolio.
Fails closed (all=true) on workflow_dispatch, shared-library changes, workflow
edits, or unavailable diff history.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

SUBSYSTEMS: tuple[str, ...] = (
    "command_bootstrap",
    "darwin_caller_owned",
    "index",
    "mcp",
    "codespaces",
    "containers",
    "ssh",
    "logger",
    "pull_requests",
    "worktrees",
    "dispatch",
    "machines",
    "bridge",
    "vault",
)

# Plugin directory prefixes -> affected subsystem(s).
_PLUGIN_PREFIX_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("plugins/agent-bridge/", ("bridge",)),
    ("plugins/agent-codespaces/", ("codespaces",)),
    ("plugins/agent-containers/", ("containers",)),
    ("plugins/agent-dispatch/", ("dispatch", "command_bootstrap")),
    ("plugins/agent-index/", ("index",)),
    ("plugins/agent-logger/", ("logger",)),
    ("plugins/agent-machines/", ("machines",)),
    ("plugins/agent-mcp/", ("mcp",)),
    ("plugins/agent-pull-requests/", ("pull_requests",)),
    ("plugins/agent-ssh/", ("ssh",)),
    ("plugins/agent-vault/", ("vault", "command_bootstrap")),
    ("plugins/agent-worktrees/", ("worktrees",)),
)

# Exact payload-invocation test files that exercise more than one subsystem
# (checked before generic filename prefixes).
_EXACT_PAYLOAD_TEST_MAP: dict[str, tuple[str, ...]] = {
    "libs/payload-invocation/tests/test_ssh_installer_registry.py": ("ssh", "bridge"),
}

# Exact native test inputs, not production code or shared test helpers.
_EXACT_NATIVE_TEST_MAP: dict[str, tuple[str, ...]] = {
    "libs/agent-procutil/tests/test_daemon_instances_linux.py": ("command_bootstrap",),
    "libs/agent-procutil/tests/test_daemon_python_selection.py": ("command_bootstrap",),
    "libs/agent-procutil/tests/test_darwin_caller_owned.py": ("darwin_caller_owned",),
}

# Payload-invocation test filename prefixes -> affected subsystem(s).
_PAYLOAD_TEST_PREFIX_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("libs/payload-invocation/tests/test_bridge_", ("bridge",)),
    ("libs/payload-invocation/tests/test_codespaces_", ("codespaces",)),
    ("libs/payload-invocation/tests/test_containers_", ("containers",)),
    ("libs/payload-invocation/tests/test_dispatch_", ("dispatch", "command_bootstrap")),
    ("libs/payload-invocation/tests/test_index_", ("index",)),
    ("libs/payload-invocation/tests/test_logger_", ("logger",)),
    ("libs/payload-invocation/tests/test_machines_", ("machines",)),
    ("libs/payload-invocation/tests/test_mcp_", ("mcp",)),
    ("libs/payload-invocation/tests/test_pull_requests_", ("pull_requests",)),
    ("libs/payload-invocation/tests/test_ssh_", ("ssh",)),
    ("libs/payload-invocation/tests/test_vault_", ("vault", "command_bootstrap")),
    ("libs/payload-invocation/tests/test_worktrees_", ("worktrees",)),
)


# Non-executable repository metadata and documentation paths that frequently
# accompany normal single-plugin PRs and do not affect native Python selection.
_IGNORED_METADATA_PREFIXES: tuple[str, ...] = (
    ".changefiles/",
    "docs/",
    "efforts/",
    "visions/",
)

_IGNORED_METADATA_PATHS: frozenset[str] = frozenset({
    "tools/module-size-baseline.json",
    "tools/periodic-integration-inventory.json",
    "tools/typecheck-projects.json",
})

_WORKFLOW_PATH = ".github/workflows/python-selection-native.yml"


def _is_ignored_metadata(path: str) -> bool:
    if path.startswith(_IGNORED_METADATA_PREFIXES):
        return True
    if path in _IGNORED_METADATA_PATHS:
        return True
    if path.startswith(".github/workflows/") and path != _WORKFLOW_PATH:
        return True
    return False

# Shared multi-plugin test files that exercise cross-lane behavior and must
# fail closed to all lanes even when their filename starts with a plugin prefix.
_SHARED_TEST_FILES: frozenset[str] = frozenset({
    "libs/payload-invocation/tests/test_bridge_service_source.py",
    "libs/payload-invocation/tests/test_bridge_windows_service_source.py",
    "libs/payload-invocation/tests/test_codespaces_installer_bootstrap.py",
    "libs/payload-invocation/tests/test_codespaces_owner_source.py",
    "libs/payload-invocation/tests/test_codespaces_windows_owner_source.py",
    "libs/payload-invocation/tests/test_logger_installer_bootstrap.py",
    "libs/payload-invocation/tests/test_logger_installer_construction.py",
    "libs/payload-invocation/tests/test_logger_installer_feed.py",
    "libs/payload-invocation/tests/test_vault_service_source.py",
    "libs/payload-invocation/tests/test_vault_windows_service_source.py",
    "plugins/agent-codespaces/tests/test_bootstrap_check_reconcile_always_on.py",
    "plugins/agent-ssh/tests/test_bootstrap_check_reconcile_always_on.py",
    "plugins/agent-vault/tests/test_bootstrap_check_reconcile_always_on.py",
})


def classify_paths(changed_paths: Sequence[str], *, trigger_paths: Sequence[str] | None = None) -> dict[str, bool]:
    """Map changed repository paths to subsystem flags, failing closed to all=True."""
    del trigger_paths  # reserved for callers that pre-filter
    selected: dict[str, bool] = {"all": False, **{name: False for name in SUBSYSTEMS}}
    effective = [
        raw.replace("\\", "/").strip()
        for raw in changed_paths
        if raw.replace("\\", "/").strip()
        and not _is_ignored_metadata(raw.replace("\\", "/").strip())
    ]
    if not effective:
        selected["all"] = True
        for name in SUBSYSTEMS:
            selected[name] = True
        return selected

    for path in effective:
        if path in _SHARED_TEST_FILES:
            selected["all"] = True
            for name in SUBSYSTEMS:
                selected[name] = True
            return selected
        matched = _EXACT_NATIVE_TEST_MAP.get(path) or _EXACT_PAYLOAD_TEST_MAP.get(path)
        if matched is None:
            for prefix, targets in _PLUGIN_PREFIX_MAP:
                if path.startswith(prefix):
                    matched = targets
                    break
        if matched is None:
            for prefix, targets in _PAYLOAD_TEST_PREFIX_MAP:
                if path.startswith(prefix):
                    matched = targets
                    break
        if matched is None:
            # Shared library, workflow file, tooling, or unclassified path -> fail closed.
            selected["all"] = True
            for name in SUBSYSTEMS:
                selected[name] = True
            return selected
        for target in matched:
            selected[target] = True

    return selected


def changed_files_from_git(event: str, base: str, head: str, repo: Path) -> list[str] | None:
    """Return changed file paths for pull_request via merge-base, else None (fail closed)."""
    if event != "pull_request" or not base or not head:
        return None
    try:
        merge_base = subprocess.check_output(
            ["git", "merge-base", base, head],
            cwd=repo,
            text=True,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip()
        if not merge_base:
            return None
        diff_output = subprocess.check_output(
            ["git", "diff", "--no-renames", "--name-only", "-z", merge_base, head],
            cwd=repo,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if diff_output and not diff_output.endswith(b"\0"):
            return None
        return [path for path in diff_output.decode("utf-8").split("\0") if path]
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", required=True)
    parser.add_argument("--base", default="")
    parser.add_argument("--head", default="")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT", ""))
    args = parser.parse_args(argv)

    changed = changed_files_from_git(args.event, args.base, args.head, Path(args.repo))
    selection = classify_paths(changed or [])
    if args.github_output:
        with Path(args.github_output).open("a", encoding="utf-8") as handle:
            for key, value in selection.items():
                handle.write(f"{key}={'true' if value else 'false'}\n")
    print(json.dumps(selection, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
