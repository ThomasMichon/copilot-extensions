"""Retire a system worktree whose tracking record was truncated to 0 bytes.

An unclean shutdown can leave a just-created record empty. ``list_records``
skips an unparseable record, so the managed sweep never reaps it, and
``remove-system`` previously crashed loading it. The record holds no data, so
it is removable once no checkout remains for the id in any configured
repository; a remaining checkout is reported rather than guessed at.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from . import git_ops, worktree_lifecycle

SYSTEM_PREFIX = "sys-"


def is_empty(yaml_path: Path) -> bool:
    try:
        return not yaml_path.read_bytes().strip()
    except OSError:
        return False


def _path_key(path: str | Path) -> str:
    # realpath: git reports a worktree's physical path, while worktree_root may
    # reach it through a symlink or junction.
    return os.path.normcase(os.path.realpath(path))


def _remaining_checkout(wt_id: str, config: Any) -> str | None:
    """The first configured checkout path still present for ``wt_id``."""
    for repo in getattr(config, "repos", {}).values():
        candidate = Path(repo.worktree_root) / wt_id
        key = _path_key(candidate)
        registered = {
            _path_key(path)
            for path in git_ops.list_worktree_paths(
                cwd=repo.anchor, fail_on_error=True, isolated_repository=True,
            )
        }
        if key in registered or candidate.exists():
            return str(candidate)
    return None


def remove(wt_id: str, yaml_path: Path, config: Any) -> tuple[bool, str]:
    """Remove an empty system record. Returns ``(removed, message)``."""
    if not wt_id.startswith(SYSTEM_PREFIX):
        return False, (
            f"tracking record for {wt_id} is empty; only a system worktree's "
            "empty record can be removed by remove-system"
        )
    try:
        checkout = _remaining_checkout(wt_id, config)
    except Exception as exc:
        return False, (
            f"could not check for a remaining checkout of {wt_id}: {exc}; record retained"
        )
    if checkout is not None:
        return False, (
            f"tracking record for {wt_id} is empty (truncated by an unclean "
            f"shutdown) but its checkout {checkout} remains; inspect it for "
            "uncommitted work and remove it (git worktree remove, without "
            "--force) before rerunning"
        )
    try:
        # relocation=True: the relocation check loads the record, and with no
        # checkout left there is nothing to relocate.
        with worktree_lifecycle.guard(yaml_path, relocation=True):
            if not is_empty(yaml_path):
                return False, f"tracking record for {wt_id} changed; rerun"
            yaml_path.unlink()
    except TimeoutError as exc:
        return False, f"could not acquire lifecycle exclusion for {wt_id}: {exc}"
    except OSError as exc:
        return False, f"could not remove empty tracking record for {wt_id}: {exc}"
    return True, (
        f"removed empty tracking record for {wt_id}; branch worktree/{wt_id}, "
        "if present, is left in place"
    )
