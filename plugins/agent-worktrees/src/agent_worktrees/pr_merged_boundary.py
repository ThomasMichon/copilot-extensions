"""Verify recorded PR heads before excluding their commits from a replay."""

from __future__ import annotations

import re
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from agent_procutil import no_window_kwargs

from . import git_ops, tracking

_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _is_exact_squash_result(
    effective_base: str, pr_head: str, candidate: str, *, cwd: str
) -> bool:
    """Return whether ``candidate`` is the exact squash result for ``pr_head``."""
    parent = git_ops.git(
        "rev-parse", f"{candidate}^", cwd=cwd, check=False,
    )
    if parent.returncode != 0 or not parent.stdout.strip():
        return False

    env = git_ops.repository_identity_env()
    try:
        patch = subprocess.run(
            [
                "git", "diff", "--binary", "--full-index",
                effective_base, pr_head,
            ],
            cwd=cwd, env=env, capture_output=True, timeout=30, **no_window_kwargs(),
        )
        if patch.returncode != 0 or not patch.stdout:
            return False
        with tempfile.TemporaryDirectory(prefix="aw-pr-complete-") as tmp:
            env["GIT_INDEX_FILE"] = str(Path(tmp) / "index")
            read = subprocess.run(
                ["git", "read-tree", parent.stdout.strip()],
                cwd=cwd, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30, **no_window_kwargs(),
            )
            if read.returncode != 0:
                return False
            apply = subprocess.run(
                [
                    "git", "apply", "--cached", "--3way",
                    "--whitespace=nowarn",
                ],
                cwd=cwd, env=env, input=patch.stdout, capture_output=True,
                timeout=30, **no_window_kwargs(),
            )
            if apply.returncode != 0:
                return False
            written = subprocess.run(
                ["git", "write-tree"],
                cwd=cwd, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30, **no_window_kwargs(),
            )
    except (OSError, subprocess.SubprocessError):
        return False
    if written.returncode != 0:
        return False
    merged_tree = written.stdout.strip()
    candidate_tree = git_ops.git(
        "rev-parse", f"{candidate}^{{tree}}", cwd=cwd, check=False,
    )
    return (
        bool(merged_tree)
        and candidate_tree.returncode == 0
        and merged_tree == candidate_tree.stdout.strip()
    )


def _rev_count_checked(revspec: str, *, cwd: str) -> int | None:
    """Return a revision count, or ``None`` when Git cannot resolve it."""
    result = git_ops.git(
        "rev-list", "--count", revspec, cwd=cwd, check=False,
    )
    if result.returncode != 0:
        return None
    try:
        return int(result.stdout.strip())
    except ValueError:
        return None


def matches_upstream_squash(pr_head: str, upstream: str, *, cwd: str) -> bool:
    """Return whether upstream contains an exact squash of the PR's changes."""
    if not _COMMIT_SHA_RE.fullmatch(pr_head):
        return False
    return _matches_upstream_squash(pr_head, upstream, cwd=cwd, upstream_patch_ids={})


def _matches_upstream_squash(
    pr_head: str, upstream: str, *, cwd: str,
    upstream_patch_ids: dict[str, dict[str, set[str]]],
) -> bool:
    from . import pr_ops

    # A recorded creation-time base can be stale. Use the current merge base
    # and ignore unchanged context only when shortlisting candidate commits.
    result = git_ops.git("merge-base", upstream, pr_head, cwd=cwd, check=False)
    effective_base = result.stdout.strip()
    if result.returncode != 0 or not effective_base:
        return False
    patch_id = pr_ops._patch_id(effective_base, pr_head, cwd=cwd, ignore_context=True)
    if not patch_id:
        return False
    if effective_base not in upstream_patch_ids:
        upstream_patch_ids[effective_base] = pr_ops._commit_patch_ids(
            effective_base, upstream, cwd=cwd, ignore_context=True,
        )
    return any(
        _is_exact_squash_result(effective_base, pr_head, candidate, cwd=cwd)
        for candidate in upstream_patch_ids[effective_base].get(patch_id, ())
    )


def verified_merged_pr_head(
    worktree_id: str, branch: str, upstream: str, *, cwd: str,
    record: tracking.WorktreeRecord | None = None,
    require_provider_confirmed: bool = True,
) -> tuple[str, int] | None:
    """Return the tipmost verified merged PR head and its distance from ``branch``."""
    return _verified_merged_pr_head(
        worktree_id, branch, upstream, cwd=cwd, record=record,
        count=lambda revspec: _rev_count_checked(revspec, cwd=cwd),
        require_provider_confirmed=require_provider_confirmed,
    )


def _verified_merged_pr_head(
    worktree_id: str, branch: str, upstream: str, *, cwd: str,
    count: Callable[[str], int | None], record: tracking.WorktreeRecord | None = None,
    require_provider_confirmed: bool = False,
) -> tuple[str, int] | None:
    if record is None:
        record = tracking.load_record_by_id(worktree_id)
    if record is None:
        return None

    candidates: list[tuple[int, str]] = []
    upstream_patch_ids: dict[str, dict[str, set[str]]] = {}
    for pr in record.prs:
        head = pr.head_sha
        if (
            pr.state != "merged"
            or (require_provider_confirmed and not pr.provider_confirmed_terminal)
            or not _COMMIT_SHA_RE.fullmatch(head)
            or not git_ops.is_commit_ancestor(head, branch, cwd=cwd)
            or git_ops.is_commit_ancestor(head, upstream, cwd=cwd)
        ):
            continue
        if not _matches_upstream_squash(
            head, upstream, cwd=cwd, upstream_patch_ids=upstream_patch_ids,
        ):
            continue
        distance = count(f"{head}..{branch}")
        if distance is not None:
            candidates.append((distance, head))
    if not candidates:
        return None
    distance, head = min(candidates)
    return head, distance
