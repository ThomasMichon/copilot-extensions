"""Git-collaboration primitives -- the invariant-bearing operations that sit
below the high-level push-changes/create-pr/finalize lifecycle and above raw
git.  See the ``git-collaboration`` skill for the command surface and the
forbidden/wrapped/blessed-direct boundary.

So far:

- :func:`sync_forward` -- pull the worktree branch forward onto the updated
  remote default branch (build on top of a just-merged PR).
- :func:`manage_feature_branch` -- create/update, push, or sync a durable shared
  feature branch (host publishes; delegates sync).
- :func:`merge_to_feature` -- rebase the worktree branch onto a shared feature
  branch and ff-merge + push it (the delegate handoff).
"""

from __future__ import annotations

from pathlib import Path

from . import git_ops, hooks, output, tracking
from .config import Config


def sync_forward(worktree_id: str, config: Config, *, dry_run: bool = False) -> bool:
    """Rebase the worktree branch forward onto the updated remote default branch.

    Fetches the remote and rebases the *current* worktree branch onto
    ``<remote>/<default>``.  When a merged PR head is verified upstream,
    replay starts after that head, preserving newer local commits.

    Mid-flight only: it never finalizes, prunes, merges to the default branch, or
    pushes.  A dirty tree, a detached HEAD, a missing worktree/upstream, or a true
    rebase conflict stops it with a clear message rather than guessing -- on a
    conflict the rebase is auto-aborted so the branch is left untouched.

    Returns True on success (including already-up-to-date), False on any blocker.
    """
    repo = config.default_repo
    remote = repo.remote
    upstream = f"{remote}/{repo.default_branch}"
    worktree_path = tracking.resolve_worktree_path(worktree_id, repo.worktree_root)

    if not Path(worktree_path).exists():
        output.err(f"Worktree path not found: {worktree_path}")
        return False

    branch = git_ops._get_current_branch_safe(worktree_path)
    if branch is None:
        output.err("Worktree is in a detached HEAD state; checkout a branch first.")
        return False

    if not git_ops.is_clean(cwd=worktree_path):
        dirty = git_ops.get_dirty_files(cwd=worktree_path)
        listing = "\n  ".join(dirty[:20])
        output.err(
            "Worktree has uncommitted changes; make it clean before syncing:\n  "
            + listing
        )
        return False

    if dry_run:
        output.dry_run(f"Would fetch from {remote}")
        output.dry_run(
            f"Would rebase {branch} onto {upstream} "
            "(skipping verified merged PR history)"
        )
        return True

    print(f"Fetching from {remote}...")
    try:
        git_ops.fetch(remote, cwd=worktree_path)
    except Exception as e:
        output.err(f"Fetch from {remote} failed: {e}")
        return False

    if not git_ops.ref_exists(upstream, cwd=worktree_path):
        output.err(f"Upstream {upstream} not found after fetch.")
        return False

    from . import config as cfg, pr_merged_boundary, pr_ops, pr_recovery, pr_routine_recovery
    from .providers.base import ProviderError
    try:
        record_path = cfg.tracking_dir() / f"{worktree_id}.yaml"
        record = tracking.load_record(record_path)
        pr_routine_recovery.reconcile(config, record, cwd=worktree_path)
        record = tracking.load_record(record_path)
        pr = pr_recovery.selected_pr(worktree_id, branch, record)
        if (
            record is not None and repo.pr.enabled and pr is not None
            and pr.state == "open" and pr.number and pr.head_sha
            and git_ops.is_commit_ancestor(pr.head_sha, branch, cwd=worktree_path)
            and not git_ops.is_commit_ancestor(pr.head_sha, upstream, cwd=worktree_path)
            and pr_merged_boundary.matches_upstream_squash(pr.head_sha, upstream, cwd=worktree_path)
        ):
            pr_ops._reconcile_pr(record, pr, config, best_effort=True)
            record = tracking.load_record(record_path)
        recovery = pr_recovery.prepare(
            worktree_id, branch, upstream, record, cwd=worktree_path,
        )
    except (OSError, ValueError, git_ops.GitError, ProviderError) as exc:
        output.err(f"Could not prepare backed sync; nothing rebased: {exc}")
        return False
    print(f"Pre-sync HEAD retained at {recovery.local_ref}.")
    print(f"Revisit it with: git switch --detach {recovery.local_head}")

    behind = git_ops.git(
        "rev-list", "--count", f"{branch}..{upstream}",
        cwd=worktree_path, check=False,
    ).stdout.strip()

    print(f"Rebasing {branch} onto {upstream}...")
    try:
        pr_recovery.check_start(recovery, cwd=worktree_path)
        merged_after: str | None = None
        if not git_ops.is_commit_ancestor(recovery.target_head, recovery.local_head, cwd=worktree_path):
            merged_pr = pr_merged_boundary.verified_merged_pr_head(
                worktree_id, branch, recovery.target_head, record=record, cwd=worktree_path,
            )
            if merged_pr is not None:
                merged_head, _ = merged_pr
                published = recovery.published_head
                if not published or (
                    merged_head != published
                    and git_ops.is_commit_ancestor(merged_head, published, cwd=worktree_path)
                ):
                    merged_after = merged_head
    except (OSError, ValueError, git_ops.GitError) as exc:
        output.err(f"Nothing rebased: {exc}")
        return False
    if not git_ops.rebase(recovery.target_head, after=merged_after, cwd=worktree_path):
        output.err(
            f"Rebase of {branch} onto {upstream} hit a conflict and was aborted; "
            f"the branch is unchanged. Resolve by hand in the worktree "
            f"(git rebase {upstream}), then retry."
        )
        return False

    head = git_ops.git(
        "rev-parse", "--short", "HEAD", cwd=worktree_path, check=False,
    ).stdout.strip()
    from . import pr_rebase
    try:
        pr_recovery.complete(recovery, cwd=worktree_path)
        pr_rebase.record_synced(worktree_id, config, worktree_path)
    except (OSError, ValueError, git_ops.GitError) as exc:
        output.err(f"Sync completed but its recovery result could not be recorded: {exc}")
        return False
    suffix = f" (was {behind} behind)" if behind and behind != "0" else ""
    print(f"[OK] {branch} synced onto {upstream}{suffix}; HEAD now {head}.")
    return True


# --- Shared feature branch -------------------------------------------------
#
# A *shared* feature branch (``feature/<name>``) is a durable remote branch that
# several agent-bridge agents build on for one effort.  It is distinct from the
# local-only ``worktree/<id>`` base and from the per-worktree ``feature/<slug>``
# branch that ``create-pr`` derives.  The worktree always stays on its own
# ``worktree/<id>`` branch; the shared feature branch is manipulated as a ref via
# fetch / ``git branch -f`` / push, never checked out into the worktree.
#
# Ownership: every delegate may **ff-push** its slice to the shared feature
# branch (that is the handoff).  Only the **host** opens PRs from it.  No one
# force-pushes it.


def _feature_ref(name: str) -> str:
    """Normalize a shared-branch name to its ``feature/<name>`` ref."""
    name = name.strip().strip("/")
    return name if name.startswith("feature/") else f"feature/{name}"


def _is_ancestor(maybe_ancestor: str, ref: str, *, cwd: str | Path) -> bool:
    """Return True if *maybe_ancestor* is an ancestor of *ref*."""
    r = git_ops.git(
        "merge-base", "--is-ancestor", maybe_ancestor, ref, cwd=cwd, check=False,
    )
    return r.returncode == 0


def _dehydrated_feature(feature: str, worktree_path: str | Path, config: Config) -> bool:
    """Refuse moving a branch retained by a dehydrated checkout (its only HEAD copy)."""
    from . import checkout_hydration_catalog

    holder = checkout_hydration_catalog.dehydrated_branch_holder(worktree_path, feature, config)
    if holder:
        output.err(f"{feature} is retained by dehydrated worktree {holder}; rehydrate it first.")
        return True
    return False


def manage_feature_branch(
    worktree_id: str,
    config: Config,
    name: str,
    *,
    push: bool = False,
    sync: bool = False,
    dry_run: bool = False,
) -> bool:
    """Create/update, push, or sync a durable shared feature branch.

    Modes (the worktree stays on its ``worktree/<id>`` branch throughout):

    - **default** -- ensure a local ``feature/<name>`` exists. Create it at the
      worktree HEAD if absent; if it already exists, fast-forward it to HEAD only
      when HEAD descends from it (else refuse -- diverged, use ``--sync`` /
      ``merge-to-feature``).
    - ``--push`` -- also push ``feature/<name>`` to the remote (plain, ff-only;
      a non-ff push is refused -- ``--sync`` first).
    - ``--sync`` -- fetch and fast-forward the local ``feature/<name>`` to
      ``<remote>/feature/<name>`` (pull the shared branch forward).
    """
    repo = config.default_repo
    remote = repo.remote
    feature = _feature_ref(name)
    remote_feature = f"{remote}/{feature}"
    worktree_path = tracking.resolve_worktree_path(worktree_id, repo.worktree_root)

    if not Path(worktree_path).exists():
        output.err(f"Worktree path not found: {worktree_path}")
        return False
    branch = git_ops._get_current_branch_safe(worktree_path)
    if branch is None:
        output.err("Worktree is in a detached HEAD state; checkout a branch first.")
        return False
    if branch == feature:
        output.err(
            f"Worktree is on '{feature}' itself; shared-branch commands operate on "
            f"it as a ref from the worktree branch, not while it is checked out."
        )
        return False
    if _dehydrated_feature(feature, worktree_path, config):
        return False

    # --- sync: pull the shared branch forward -----------------------------
    if sync:
        if dry_run:
            output.dry_run(f"Would fetch from {remote}")
            output.dry_run(f"Would fast-forward local {feature} to {remote_feature}")
            return True
        print(f"Fetching from {remote}...")
        try:
            git_ops.fetch(remote, cwd=worktree_path)
        except Exception as e:
            output.err(f"Fetch from {remote} failed: {e}")
            return False
        if not git_ops.ref_exists(remote_feature, cwd=worktree_path):
            output.err(
                f"No {remote_feature} to sync from. Has the host pushed the shared "
                f"branch yet (feature-branch {name} --push)?"
            )
            return False
        if git_ops.local_branch_exists(feature, cwd=worktree_path) and not _is_ancestor(
            feature, remote_feature, cwd=worktree_path
        ):
            output.err(
                f"Local {feature} has diverged from {remote_feature}; refusing to "
                f"force it. Resolve by hand."
            )
            return False
        # Fresh reservation check + ref write under the reservation lock: a
        # dehydration that ran during the fetch must still win.
        refused = git_ops.force_branch(feature, remote_feature, cwd=worktree_path, config=config)
        if refused:
            output.err(refused)
            return False
        print(f"[OK] {feature} synced to {remote_feature}.")
        return True

    # --- default: ensure local feature exists / ff to HEAD ----------------
    exists = git_ops.local_branch_exists(feature, cwd=worktree_path)
    if dry_run:
        if exists:
            output.dry_run(f"Would fast-forward {feature} to worktree HEAD (if descended)")
        else:
            output.dry_run(f"Would create {feature} at worktree HEAD")
        if push:
            output.dry_run(f"Would push {feature} to {remote} (ff-only)")
        return True

    if exists:
        if not _is_ancestor(feature, "HEAD", cwd=worktree_path):
            output.err(
                f"{feature} has commits not in this worktree's HEAD; advancing it "
                f"would drop them. Run 'git feature-branch {name} --sync' or "
                f"'git merge-to-feature {name}' instead."
            )
            return False
        refused = git_ops.force_branch(feature, "HEAD", cwd=worktree_path, config=config)
        if refused:
            output.err(refused)
            return False
    else:
        r = git_ops.git("branch", feature, "HEAD", cwd=worktree_path, check=False)
        if r.returncode != 0:
            output.err(f"Failed to set {feature}: {r.stderr.strip()}")
            return False
    print(f"[OK] {feature} {'updated to' if exists else 'created at'} worktree HEAD.")

    if push:
        print(f"Pushing {feature} to {remote}...")
        with hooks.allow_pr_push():
            pushed = git_ops.push(remote, feature, cwd=worktree_path)
        if not pushed:
            output.err(f"Push of {feature} to {remote} failed.")
            if pushed.stderr:
                output.err(pushed.stderr.strip())
            if pushed.retryable:
                output.err(
                    f"Run 'git feature-branch {name} --sync' to pull the shared "
                    "branch forward, then retry."
                )
            return False
        print(f"[OK] {feature} pushed to {remote}.")
    return True


def merge_to_feature(
    worktree_id: str,
    config: Config,
    name: str,
    *,
    push: bool = True,
    dry_run: bool = False,
) -> bool:
    """Rebase the worktree branch onto the shared feature branch and ff-merge.

    The delegate handoff: rebase this worktree's ``worktree/<id>`` branch onto the
    latest ``feature/<name>`` (so the merge is a strict fast-forward), advance
    ``feature/<name>`` to the rebased HEAD (no two-parent merge node), and -- by
    default -- push the shared branch back to the remote so the host can sync
    forward.  ``--no-push`` stops after the local ff (rare).

    A dirty tree or a true rebase conflict stops with a clear message (the rebase
    auto-aborts, leaving the worktree branch untouched).
    """
    repo = config.default_repo
    remote = repo.remote
    feature = _feature_ref(name)
    remote_feature = f"{remote}/{feature}"
    worktree_path = tracking.resolve_worktree_path(worktree_id, repo.worktree_root)

    if not Path(worktree_path).exists():
        output.err(f"Worktree path not found: {worktree_path}")
        return False
    branch = git_ops._get_current_branch_safe(worktree_path)
    if branch is None:
        output.err("Worktree is in a detached HEAD state; checkout a branch first.")
        return False
    if branch == feature:
        output.err(f"Worktree is on '{feature}' itself; nothing to merge.")
        return False
    if _dehydrated_feature(feature, worktree_path, config):
        return False
    if not git_ops.is_clean(cwd=worktree_path):
        dirty = git_ops.get_dirty_files(cwd=worktree_path)
        output.err(
            "Worktree has uncommitted changes; commit or stash before merging:\n  "
            + "\n  ".join(dirty[:20])
        )
        return False

    if dry_run:
        output.dry_run(f"Would fetch from {remote}")
        output.dry_run(f"Would rebase {branch} onto {feature} (from {remote_feature})")
        output.dry_run(f"Would fast-forward {feature} to {branch}")
        if push:
            output.dry_run(f"Would push {feature} to {remote}")
        return True

    print(f"Fetching from {remote}...")
    try:
        git_ops.fetch(remote, cwd=worktree_path)
    except Exception as e:
        output.err(f"Fetch from {remote} failed: {e}")
        return False
    if not git_ops.remote_branch_exists(remote, feature, cwd=worktree_path):
        output.err(
            f"Shared branch {feature} is not on {remote}. The host must publish it "
            f"first (feature-branch {name} --push)."
        )
        return False

    # Track the latest remote feature locally (force-update is safe: it is not
    # checked out, and we are about to rebase onto it).
    refused = git_ops.force_branch(feature, remote_feature, cwd=worktree_path, config=config)
    if refused:
        output.err(refused)
        return False

    print(f"Rebasing {branch} onto {feature}...")
    if not git_ops.rebase(feature, cwd=worktree_path):
        output.err(
            f"Rebase of {branch} onto {feature} hit a conflict and was aborted; the "
            f"branch is unchanged. Resolve by hand (git rebase {feature}), then retry."
        )
        return False

    # ff-merge: feature is now an ancestor of HEAD, so advancing it is a pure ff.
    refused = git_ops.force_branch(feature, "HEAD", cwd=worktree_path, config=config)
    if refused:
        output.err(refused)
        return False
    print(f"[OK] {feature} fast-forwarded to {branch}.")

    if push:
        print(f"Pushing {feature} to {remote}...")
        with hooks.allow_pr_push():
            pushed = git_ops.push(remote, feature, cwd=worktree_path)
        if not pushed:
            output.err(f"Push of {feature} to {remote} failed.")
            if pushed.stderr:
                output.err(pushed.stderr.strip())
            if pushed.retryable:
                output.err(
                    f"Run 'git merge-to-feature {name}' again to rebase onto the "
                    "latest and retry."
                )
            return False
        print(f"[OK] {feature} pushed to {remote}.")
    return True
