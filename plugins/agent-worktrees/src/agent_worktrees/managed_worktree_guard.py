"""Removal-safety guard for managed (``system``/``bridge``) worktrees.

``remove-system`` used to unconditionally force-remove a managed worktree --
no check for uncommitted changes, unmerged/unpushed branch content, an open
PR, or a live outbound resource claim. This module is the guard that closes
that gap, split out from ``__main__.py`` to keep this repo's per-module
line-count cap honest (see ``tools/check-module-size.py``) rather than
growing an already very large file further.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from functools import wraps
from pathlib import Path

from . import config as cfg, finalize as fin, git_ops, tracking
from .retirement_safety import pending_prs
from .finalize_lock import FinalizeLock


def foreign_publication_guard(
    function: Callable[..., tuple[bool, list[str]]],
) -> Callable[..., tuple[bool, list[str]]]:
    @wraps(function)
    def guarded(
        rec: tracking.WorktreeRecord, repo: cfg.RepoConfig, tracking_path: Path, *, force: bool = False,
    ) -> tuple[bool, list[str]]:
        from . import launch_seed_state, retirement_safety
        from .receiving_allocation import serialized_receipt

        path = tracking_path / f"{rec.worktree_id}.yaml"
        try:
            with launch_seed_state.removal_transaction(path):
                fresh = tracking.load_record(path)
                fields = ("worktree_id", "worktree_path", "branch", "machine", "creation_nonce")
                if (
                    any(getattr(fresh, name) != getattr(rec, name) for name in fields)
                    or serialized_receipt(fresh) != serialized_receipt(rec)
                ):
                    return False, ["managed removal owner changed"]
                retirement_safety.require_publication_settled(fresh)
                return function(fresh, repo, tracking_path, force=force)
        except (OSError, ValueError, TimeoutError) as exc:
            return False, [str(exc)]
    return guarded


def _resolve_repo(config: cfg.Config, record: tracking.WorktreeRecord) -> cfg.RepoConfig | None:
    """Resolve a record's repository with the legacy/default fallback.

    A small local duplicate of ``__main__._repo_for_record`` -- kept here
    (rather than imported) to avoid a circular import back into
    ``__main__``, which imports this module.

    Returns ``None`` (unresolved) for a non-empty, unknown ``record.repo`` --
    the caller must fail closed rather than silently substituting
    ``config.default_repo``, which would check/remove against the wrong
    repo's anchor entirely (e.g. after a repo entry is renamed/removed, a
    same-named branch in the invoking default repo could be inspected and
    deleted instead).
    """
    repos: dict[str, cfg.RepoConfig] = getattr(config, "repos", {})
    record_repo = getattr(record, "repo", "")
    repo = repos.get(record_repo) if hasattr(repos, "get") else None
    if repo is not None:
        return repo
    if not record_repo or record_repo == getattr(config, "repo_name", None):
        try:
            return config.default_repo
        except (AttributeError, KeyError, ValueError):
            return None
    return None


def owner_ref_blocker(
    rec: tracking.WorktreeRecord, *, content_confirmed_merged: bool,
    resolve_alive: Callable[[str], bool | None] | None = None,
) -> str | None:
    """Return a blocker string when ``rec``'s inbound ``owner_ref`` claim still
    looks live, or ``None`` when it's safe to ignore.

    Shared by :func:`blockers_for` (``remove-system``'s guard) and
    ``reap_cli``'s managed-worktree gc recheck, so both apply the identical
    "provably moved on" bar (``rec.status == "finalized"`` or
    ``content_confirmed_merged``, else :func:`claimant.resolve_claimant_alive`)
    instead of one path treating a set ``owner_ref`` as an unconditional,
    permanent block regardless of whether the owner itself is still resolvable.

    ``resolve_alive`` (default: :func:`claimant.resolve_claimant_alive`) is
    injectable so a caller that already resolved liveness OUTSIDE a lock
    (``reap_cli``'s pass-1 sweep, before it acquires either the repo
    lifecycle lock or the record lock) can pass a cheap ``lambda ref:
    cached_value`` for its locked recheck instead of re-running a genuine
    cross-machine SSH probe (up to the remote-probe timeout) while holding
    both locks -- which would otherwise serialize every other finalize/gc/
    record-write caller behind a single unreachable remote owner.
    """
    if not rec.owner_ref:
        return None
    owner_moved_on = rec.status == "finalized" or content_confirmed_merged
    if owner_moved_on:
        return None
    if resolve_alive is None:
        from . import claimant

        resolve_alive = claimant.resolve_claimant_alive

    alive = resolve_alive(rec.owner_ref)
    if alive is not False:
        why = "claimant alive" if alive else "claimant liveness unconfirmed"
        return (
            f"owned as a resource by {rec.owner_ref} ({why}) -- removing "
            "it could discard a resource its owner still expects"
        )
    return None


def blockers_for(rec: tracking.WorktreeRecord, repo: cfg.RepoConfig) -> list[str]:
    """Reasons a managed (system/bridge) worktree is not safe to discard.

    Mirrors the checks ``cleanup`` already applies to ordinary worktrees --
    uncommitted changes and unpushed commits -- plus two checks
    ``cleanup``/``finalize`` apply that ``remove-system`` historically
    skipped for *managed* worktrees entirely: an open PR and a still-live
    outbound resource claim. A managed worktree is exactly as capable of
    holding real, never-landed content as an ordinary one -- ``kind`` alone
    is not evidence the worktree is disposable, and neither is a missing
    checkout directory: the branch ref (and any unpushed commits on it)
    lives in the shared repo regardless of whether the working directory
    still exists, so the merge check below runs unconditionally.
    """
    blockers: list[str] = []
    from .checkout_hydration_catalog import is_dehydrated

    if is_dehydrated(rec):
        blockers.append("checkout is dehydrated -- rehydrate it before discarding")
    from . import pr_foreign_receipts
    if pr_foreign_receipts.owner_receipts(rec)[1]:
        blockers.append("Foreign PR creation is unverified; reconcile it before removal.")
    checkout_exists = bool(rec.worktree_path) and Path(rec.worktree_path).exists()
    if checkout_exists:
        info = git_ops.classify_worktree(
            rec.worktree_path,
            rec.branch,
            fetch=False,
            remote=repo.remote,
            default_branch=repo.default_branch,
        )
        if info.dirty:
            blockers.append(
                f"{info.dirty} uncommitted change(s) in the working tree"
            )
        elif info.state in (
            git_ops.WorktreeState.UNKNOWN,
            git_ops.WorktreeState.GONE,
            git_ops.WorktreeState.ORPHAN,
        ):
            # UNKNOWN: classify_worktree's own git calls timed out -- an
            # honest "couldn't tell", not "clean". GONE here specifically
            # means the checkout directory exists but has no .git entry (a
            # zombie from a partial/aborted creation) -- it can still hold
            # real, uninspected files. ORPHAN means no merge-base could be
            # established (unrelated history) -- ahead/behind can't be
            # trusted. None of these are safe to wave through unclassified.
            blockers.append(
                f"could not safely classify the working tree's git state "
                f"({info.state.value}) -- inspect it manually before removing"
            )
        if info.branch_drift:
            # The checkout was switched to a different branch than the
            # tracked one (e.g. an unpushed feature branch). The merge check
            # below only looks at rec.branch -- if the drifted branch itself
            # carries unmerged commits, forced removal would silently
            # discard them. Refuse until the drift is reconciled.
            blockers.append(
                f"checkout is on branch {info.current_branch!r}, not the "
                f"tracked {rec.branch!r} -- reconcile the drift before removing"
            )
        elif info.current_branch is None and info.state not in (
            git_ops.WorktreeState.UNKNOWN,
            git_ops.WorktreeState.GONE,
            git_ops.WorktreeState.ORPHAN,
        ):
            # A detached HEAD reports current_branch=None, which is falsy --
            # branch_drift above never fires for it, so this checkout could
            # carry unmerged commits under no branch name at all while only
            # rec.branch (a completely different ref) gets merge-checked.
            # Can't compare a detached HEAD to the tracked branch, so refuse
            # rather than assume it's equivalent.
            blockers.append(
                "checkout HEAD is detached (not on the tracked branch) -- "
                "reconcile it before removing"
            )
    branch_is_merged = True
    if rec.branch:
        # Run against the anchor's shared repo, not the (possibly-missing)
        # checkout -- the branch ref and its commits outlive the working
        # directory, so a missing checkout must not silently skip this.
        # Squash-aware (tree/patch-id comparison, not commit-SHA identity):
        # a worktree branch intentionally keeps its pre-squash commits after
        # its content is squash-merged upstream, so a raw SHA-ancestry check
        # would refuse every already-landed worktree forever.
        upstream = f"{repo.remote}/{repo.default_branch}"
        branch_is_merged = git_ops.is_branch_merged(rec.branch, upstream, cwd=repo.anchor)
        if not branch_is_merged:
            where = "" if checkout_exists else " (checkout directory is missing)"
            blockers.append(
                f"{rec.branch} has content not merged into {upstream}{where}"
            )
    # A live PR is `has_live_pr()`'s notion of non-terminal -- open, creating,
    # AND the empty ("" -- not yet populated) state, matching the predicate
    # cleanup/gc already use. An unpopulated-but-real PR record is exactly as
    # much a recovery source as an open one; only skip terminal (merged/
    # closed) PRs.
    if live_prs := pending_prs(rec, live_only=True):
        blockers.append(
            "in-progress or open PR(s): "
            + ", ".join(
                p.url or (f"#{p.number}" if p.number else "(unopened)")
                for p in live_prs
            )
        )
    live_claims = rec.live_resources
    if live_claims:
        blockers.append(
            "unsettled outbound resource claim(s): "
            + ", ".join(f"{c.kind}:{c.ref}" for c in live_claims if c.ref)
        )
    # Inbound claim: this worktree is itself another worktree's outbound
    # resource (rec.owner_ref). prune.assess() spares exactly this case --
    # a live, or not-confirmed-gone, claimant may still be using it -- unless
    # this resource has demonstrably finished (its own status is finalized,
    # OR its branch content is already merged upstream, matching prune's
    # merged/completed-local owner-moved-on categories). remove-system had
    # no equivalent check at all, so it could discard a live resource out
    # from under its parent even though prune.py already refuses to.
    #
    # `branch_is_merged` is trivially true for a branch with zero commits
    # beyond upstream (a just-created, still-empty scaffold) -- that must
    # NOT count as "moved on": prune._content_verdict deliberately keeps the
    # claimant guard for its `empty` category, since the parent may still be
    # about to populate it. Only treat the merge as "moved on" when the
    # checkout actually has real content (state isn't UNUSED/CONVO); a
    # missing checkout can't be told apart from an empty one here, so it
    # does not count as moved on either -- fail closed.
    content_confirmed_merged = branch_is_merged and checkout_exists and info.state not in (
        git_ops.WorktreeState.UNUSED,
        git_ops.WorktreeState.CONVO,
    )
    owner_blocker = owner_ref_blocker(rec, content_confirmed_merged=content_confirmed_merged)
    if owner_blocker:
        blockers.append(owner_blocker)
    if rec.kind == "bridge" and blockers:
        blockers.append(
            "this is a bridge-owned worktree -- its owning agent-bridge session "
            "may have its own cleanup/teardown path (e.g. `agent-bridge stop`/"
            "`end`); check that before discarding the worktree out from under it"
        )
    return blockers


def refusal_message(
    wt_id: str, blockers: list[str], *, appeared_after_initial_check: bool = False
) -> str:
    """Format the refusal message ``remove-system`` reports for ``wt_id``."""
    joined = "; ".join(blockers)
    if appeared_after_initial_check:
        return (
            f"refusing to remove system worktree {wt_id}: {joined} "
            "(appeared after the initial check). Resolve this state first, "
            "or pass --force to discard it anyway."
        )
    return (
        f"refusing to remove system worktree {wt_id}: {joined}. Resolve this "
        "state first (commit+push+land the work, close/merge the PR, settle "
        "the claim), or pass --force to discard it anyway once you've "
        "confirmed that's correct."
    )


def landed_branch_oid(rec: tracking.WorktreeRecord, repo: cfg.RepoConfig) -> str:
    """Capture a squash-aware landed branch before physical teardown."""
    if not rec.branch:
        return ""
    head = git_ops.git(
        "rev-parse", "--verify", "--quiet", f"refs/heads/{rec.branch}^{{commit}}",
        cwd=repo.anchor, check=False,
    )
    if head.returncode == 1:
        return ""
    if head.returncode or not head.stdout.strip():
        raise ValueError("branch content recheck failed")
    oid = head.stdout.strip()
    if not git_ops.is_branch_merged(oid, f"{repo.remote}/{repo.default_branch}", cwd=repo.anchor):
        raise ValueError("branch gained local commits before removal")
    return oid


@dataclasses.dataclass
class GuardedRemoval:
    """Outcome of :func:`perform`."""

    ok: bool
    message: str = ""
    removed: bool = False
    warnings: list[str] = dataclasses.field(default_factory=list)
    rec: object = None


def _perform(
    wt_id: str, yaml_path: Path, config: cfg.Config, *, force: bool,
    remove_fn: Callable[..., tuple[bool, list[str]]], tracking_path: Path,
) -> GuardedRemoval:
    """Run the full guarded remove-system flow.

    Checks blockers (unless ``force``), then serializes against other
    finalize/gc/remove-system callers with the same repo-wide lock the
    managed gc sweep uses, takes the per-worktree lifecycle lease, reloads
    the tracking record fresh, and rechecks
    blockers immediately before removing -- closing the gap between an
    initial check and the actual removal, where a claim/PR/dirty change
    could otherwise land unnoticed. ``remove_fn`` performs the actual git +
    tracking-record teardown (``__main__._remove_managed_worktree``,
    injected to avoid a circular import back into ``__main__``).
    """
    rec = tracking.load_record(yaml_path)
    repo = _resolve_repo(config, rec)
    if repo is None:
        return GuardedRemoval(
            ok=False,
            message=(
                f"could not resolve a configured repository for {wt_id} "
                f"(record repo {rec.repo!r} is not registered) -- refusing "
                "rather than falling back to the invoking context's default repo"
            ),
        )
    if not force:
        blockers = blockers_for(rec, repo)
        if blockers:
            return GuardedRemoval(ok=False, message=refusal_message(wt_id, blockers))

    from contextlib import ExitStack
    from .pr_transport_fence import cleanup_lifecycle_guard
    from .launch_seed_state import removal_transaction
    from .launch_admission import LaunchAdmissionBusy
    from .retirement_safety import record_paths

    lock_type: type[FinalizeLock] = getattr(fin, "FinalizeLock")
    lifecycle_lock = lock_type(
        Path(repo.worktree_root) / ".finalize.lock", timeout=3, stale_after=3600,
    )
    removal_locks = ExitStack()
    try:
        lifecycle_lock.acquire()
        removal_locks.callback(lifecycle_lock.release)
        removal_locks.enter_context(cleanup_lifecycle_guard(yaml_path))
        locked_paths = record_paths(tracking.load_record(yaml_path), tracking_path)
        removal_locks.enter_context(removal_transaction(yaml_path, record_paths=locked_paths))
    except (TimeoutError, LaunchAdmissionBusy):
        removal_locks.close()
        return GuardedRemoval(
            ok=False,
            message=f"could not acquire lifecycle exclusion for {wt_id}; try again",
        )
    except BaseException:
        removal_locks.close()
        raise
    try:
        rec = tracking.load_record(yaml_path)
        if record_paths(rec, tracking_path) != locked_paths:
            return GuardedRemoval(ok=False, message=f"retirement owners changed for {wt_id}; retry before removal")
        repo = _resolve_repo(config, rec)
        if repo is None:
            return GuardedRemoval(
                ok=False,
                message=(
                    f"could not resolve a configured repository for {wt_id} "
                    f"(record repo {rec.repo!r} is not registered) -- refusing"
                ),
            )
        from .pr_transport_fence import cleanup_guard
        removal_locks.enter_context(cleanup_guard(rec, repo))
        if not force:
            blockers = blockers_for(rec, repo)
            if blockers:
                return GuardedRemoval(
                    ok=False,
                    message=refusal_message(
                        wt_id, blockers, appeared_after_initial_check=True
                    ),
                )
        removed, warnings = remove_fn(rec, repo, tracking_path, force=force)
    finally:
        removal_locks.close()
    return GuardedRemoval(ok=True, removed=removed, warnings=warnings, rec=rec)


def perform(
    wt_id: str, yaml_path: Path, config: cfg.Config, *, force: bool,
    remove_fn: Callable[..., tuple[bool, list[str]]], tracking_path: Path,
) -> GuardedRemoval:
    """Qualify retained attempts without bypassing the native removal guards."""
    from .pr_retirement_consumers import managed_removal
    return managed_removal(
        wt_id, yaml_path, config, force=force, remove_fn=remove_fn, tracking_path=tracking_path,
    )
