"""Physical checkout removal and guarded tracking-record retirement."""

from __future__ import annotations

import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast

from . import activity, config as cfg, disposition_history, git_ops, handoff_trace
from . import permissions, procs, tracking, venv_reclaim
from .checkout_data import preservation_hint, preservation_reason
from .retirement_safety import retirement_blocker, same_pair


def _fetched_repo_names(
    config: cfg.Config,
    repo: cfg.RepoConfig,
) -> tuple[str, ...]:
    """Return the configured repository key(s) backed by *repo*."""
    configured_repos = getattr(config, "repos", None) or {}
    matching: set[str] = set()
    for name, cfg_repo in configured_repos.items():
        if name and (
            cfg_repo is repo
            or cfg_repo == repo
            or (
                getattr(cfg_repo, "anchor", None) == repo.anchor
                and getattr(cfg_repo, "remote", None) == repo.remote
                and getattr(cfg_repo, "default_branch", None) == repo.default_branch
            )
        ):
            matching.add(name)

    selected = getattr(config, "repo_name", "") or ""
    if selected and (not configured_repos or selected in matching):
        matching.add(selected)

    return tuple(sorted(matching))


def record_cleanup_fetch_freshness(
    config: cfg.Config,
    repo: cfg.RepoConfig,
) -> None:
    """Record confirmed fetch freshness for the configured repo(s) backed by *repo*."""
    record_confirmed = cast(
        Callable[[str], None],
        getattr(tracking, "record_repo_fetch_confirmed"),
    )
    for repo_name in _fetched_repo_names(config, repo):
        record_confirmed(repo_name)


def fetch_cleanup_target(
    config: cfg.Config,
    repo: cfg.RepoConfig,
    *,
    require_remote: bool = True,
) -> str | None:
    """Fetch *repo*'s default branch for cleanup and record freshness on success.

    Returns ``None`` when the fetch succeeded (or was skipped because no remote
    is configured and *require_remote* is ``True``). Returns an error reason
    when :func:`git_ops.fetch` raises :class:`git_ops.GitError`.
    """
    if require_remote and not git_ops.has_remote(repo.remote, cwd=repo.anchor):
        return None
    branch = repo.default_branch or None
    try:
        git_ops.fetch(repo.remote, cwd=repo.anchor, branch=branch)
    except git_ops.GitError as exc:
        return f"git fetch failed: {exc}"
    if branch:
        record_cleanup_fetch_freshness(config, repo)
    return None


def reap_worktree(
    rec: tracking.WorktreeRecord,
    info: git_ops.WorktreeStateInfo,
    repo: cfg.RepoConfig,
    tracking_path: Path,
) -> tuple[int, list[str]]:
    """Reload and fence responsibility under the caller's finalization lock."""
    path = tracking_path / f"{rec.worktree_id}.yaml"
    try:
        with tracking._RecordLock(path, require_sidecar=True):
            latest = tracking.load_record(path)
            if (
                latest.worktree_path != rec.worktree_path
                or latest.branch != rec.branch
                or latest.checkout_managed != rec.checkout_managed
                or not same_pair(rec, latest)
            ):
                return 1, [f"Cannot retire {rec.worktree_id}: checkout identity changed; retry cleanup"]
            return _reap_locked(latest, info, repo, tracking_path)
    except (OSError, ValueError) as exc:
        return 1, [f"Cannot retire {rec.worktree_id}: {exc}"]


def _remove_nudge_stamp(tracking_path: Path, worktree_id: str) -> None:
    """Best-effort removal of an ordinary non-symlink bind-nudge cooldown stamp."""
    try:
        stamp = tracking_path / f"{worktree_id}.bind-nudge-at"
        if not stamp.is_symlink() and stamp.is_file():
            stamp.unlink(missing_ok=True)
    except OSError:
        pass


def _retire_record_only(
    rec: tracking.WorktreeRecord, tracking_path: Path, event: str,
    *, defer_as_failure: bool = False,
) -> tuple[int, list[str]]:
    """Retire the tracking record without touching its path or branch."""
    try:
        retired = tracking.retire_record(rec, tracking_path)
    except ValueError as exc:
        return 1, [str(exc)]
    if not retired:
        return int(defer_as_failure), [
            f"Tracking record for {rec.worktree_id} changed or is busy "
            "-- retirement deferred to a later pass."
        ]
    if defer_as_failure:
        permissions.remove_trusted_folder(rec.worktree_path)
    disposition_history.remove(rec.worktree_id, tracking_path=tracking_path)
    _remove_nudge_stamp(tracking_path, rec.worktree_id)
    handoff_trace.remove_trace(cfg.active_project(), rec.worktree_id)
    activity.log_event(event, worktree_id=rec.worktree_id, path=rec.worktree_path)
    return 0, []


def _reap_locked(
    rec: tracking.WorktreeRecord,
    info: git_ops.WorktreeStateInfo,
    repo: cfg.RepoConfig,
    tracking_path: Path,
    *, before_remove: Callable[[], None] | None = None,
) -> tuple[int, list[str]]:
    """Keep the responsibility fence through removal and record retirement."""
    warnings: list[str] = []
    failures = 0
    from . import session_lease
    from . import paired_cleanup

    try:
        paired_cleanup.require_joint(rec)
    except ValueError as exc:
        return 1, [str(exc)]

    if session_lease.release_expired_finalized(rec):
        tracking.save_record(rec, tracking_path / f"{rec.worktree_id}.yaml")
    blocker = retirement_blocker(rec)
    if blocker is not None:
        return 1, [f"Cannot retire {rec.worktree_id}: {blocker.reason}"]

    if not rec.checkout_managed:
        return _retire_record_only(rec, tracking_path, "external_worktree_tracking_retired")
    if getattr(info, "retired_checkout", False) is True:
        # Admission proved its checkout was already retired under a former
        # root: whatever now exists at that path or under that branch is not
        # this record's to reap, so only the ledger may be retired.
        try:
            Path(rec.worktree_path).lstat()
        except FileNotFoundError:
            pass
        except OSError as exc:
            return 1, [
                f"Cannot retire {rec.worktree_id}: its retired path cannot be proven absent ({exc}); "
                "retirement deferred"
            ]
        else:
            return 1, [
                f"Cannot retire {rec.worktree_id}: a checkout now exists at its retired path; "
                "retirement deferred"
            ]
        # A refused tombstone is a deferral; trust is revoked only once retired.
        return _retire_record_only(
            rec, tracking_path, "retired_checkout_tracking_retired", defer_as_failure=True,
        )

    if rec.worktree_path and (reason := preservation_reason(rec.worktree_path)):
        return 1, [f"Cannot remove {rec.worktree_id}: {reason}"]
    if rec.worktree_path and Path(rec.worktree_path).exists():
        process_blocker = procs.checkout_retirement_blocker(rec.worktree_path)
        if process_blocker:
            return 1, [
                f"Cannot retire {rec.worktree_id}: {process_blocker}. "
                "Cleanup deferred; settle process use with its owner before retrying."
            ]
        # The bounded test-root walk runs only once nothing uses the checkout.
        if reason := venv_reclaim.data_blocker(rec.worktree_path):
            return 1, [f"Cannot remove {rec.worktree_id}: {reason}"]

        if before_remove is not None:
            before_remove()
        # Test venvs go first so a locked or deep venv defers with .git intact.
        if venv_blocker := venv_reclaim.predelete_blocker(rec.worktree_path):
            return 1, [f"Cannot retire {rec.worktree_id}: {venv_blocker}. Cleanup deferred."]
        removed_via_git = git_ops.remove_worktree(repo.anchor, rec.worktree_path)
        if not removed_via_git:
            warnings.append("Could not remove worktree via git -- forcing directory removal.")
        wt_dir = Path(rec.worktree_path)
        if wt_dir.exists():
            # preservation_reason() already cleared before git worktree remove; git may have
            # deleted .git partway before failing, so check preservation_hint() (.effort-agenda)
            # instead of rejecting a partially-removed directory for missing .git.
            if reason := preservation_hint(wt_dir):
                return 1, [f"Cannot remove {rec.worktree_id}: {reason}"]
            for attempt in range(4):
                if reason := preservation_hint(wt_dir):
                    return 1, [f"Cannot remove {rec.worktree_id}: {reason}"]
                if before_remove is not None:
                    before_remove()
                shutil.rmtree(venv_reclaim.native_path(wt_dir), onerror=venv_reclaim.clear_readonly_and_retry)
                if not wt_dir.exists():
                    break
                time.sleep(0.25 * (attempt + 1))
            if wt_dir.exists():
                warnings.append(f"Directory still present: {wt_dir}")
                failures += 1
        if not removed_via_git and not wt_dir.exists():
            git_ops.git(
                "-c", "core.fsmonitor=false", "worktree", "prune",
                cwd=repo.anchor, check=False,
            )

    if rec.branch and rec.branch != repo.default_branch and git_ops.local_branch_exists(rec.branch, cwd=repo.anchor):
        if not git_ops.delete_branch(rec.branch, cwd=repo.anchor, force=True):
            warnings.append(f"Could not delete branch {rec.branch}")
            failures += 1

    if rec.worktree_path and not Path(rec.worktree_path).exists():
        permissions.merge_permissions(repo.anchor, rec.worktree_path)
        permissions.remove_trusted_folder(rec.worktree_path)

    if failures or paired_cleanup.admitted(rec):
        return failures, warnings

    # Preserve the record on deferral or a newly observed responsibility hold.
    try:
        retired = tracking.retire_record(rec, tracking_path)
    except ValueError as exc:
        return failures + 1, [*warnings, str(exc)]
    if retired:
        disposition_history.remove(rec.worktree_id, tracking_path=tracking_path)
        _remove_nudge_stamp(tracking_path, rec.worktree_id)
        handoff_trace.remove_trace(cfg.active_project(), rec.worktree_id)
    else:
        warnings.append(
            f"Tracking record for {rec.worktree_id} changed or is busy "
            "-- worktree/branch removed; record will retire on a later pass."
        )

    activity.log_event(
        "worktree_reaped",
        worktree_id=rec.worktree_id,
        branch=rec.branch,
        state=info.state.value,
    )
    return failures, warnings
