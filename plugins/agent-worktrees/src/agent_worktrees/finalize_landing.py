"""Where a PR-mode worktree's work landed: every base it may be on, and the
evidence for each.

A PR targets the branch the provider says it does, which need not be the repo's
configured default branch (a repo whose PRs land on ``dev`` and are promoted to
``main`` later). ``finalize``'s precondition validates the worktree's content
against both: the configured ``<remote>/<default>`` first, then the PR's own
base when it differs. Each check's verdicts are kept (:class:`~agent_worktrees.
finalize_ref.Landing`) so a refusal says what was tested, and
``finalize --explain-landing`` reports it without finalizing.

Split out of ``finalize.py`` (module-size guard).
"""

from __future__ import annotations

from typing import Any

from . import git_fetch, git_ops, output, tracking_session_registry
from .finalize_ref import (
    Landing,
    creation_point,
    landing,
    report_history_snapshot,
    symbolic_base_aliases,
)


def resolve_finalize_fetch(
    repo: Any,
    record: Any,
    *,
    pr_mode: bool,
    worktree_path: str,
    anchor: str,
    wt_exists: bool,
    upstream: str,
) -> tuple[str | None, dict[str, str], bool]:
    """Fetch remote refs for finalize, falling back to verified ``FETCH_HEAD`` on ref locks.

    Returns ``(effective_upstream, upstream_overrides, used_fetch_head)``.
    On failure, emits a structured diagnostic via :func:`output.err` and returns
    ``(None, {}, False)`` so ``finalize`` never crashes with an unhandled
    ``GitError`` traceback (#16932).
    """
    fallback_cwd = worktree_path if wt_exists else anchor
    fetched = git_fetch.fetch_upstream_or_fetch_head(
        repo.remote,
        repo.default_branch,
        fetch_cwd=anchor,
        fallback_cwd=fallback_cwd,
        upstream=upstream,
        operation="finalize",
    )
    if fetched.error:
        output.err(fetched.error)
        return None, {}, False
    if not fetched.used_fetch_head:
        if record and record.repo:
            tracking_session_registry.record_repo_fetch_confirmed(record.repo)
        return upstream, {}, False

    output.warn(fetched.warning)
    # A historical target absent from this map cannot authorize cleanup.
    # Its local tracking ref was not refreshed by the fallback fetch.
    overrides = {remote_ref(repo, repo.default_branch): fetched.upstream_ref}
    if pr_mode and record is not None:
        other_ref = pr_base(record, repo)
        if other_ref:
            prefix = f"refs/remotes/{repo.remote}/"
            other_branch = other_ref.removeprefix(prefix)
            try:
                overrides[other_ref] = git_fetch.fetch_branch_head_sha(
                    repo.remote, other_branch, cwd=fallback_cwd,
                )
            except git_ops.GitError as exc:
                # Never abort default-branch containment when a non-default PR base
                # (e.g. a deleted release/feature base branch) cannot be fetched,
                # and never fall back to the stale local tracking ref: map it to ""
                # so landing checks only consult verified bases.
                overrides[other_ref] = ""
                output.warn(
                    f"finalize: could not fetch non-default PR base '{repo.remote}/{other_branch}' "
                    f"during ref-lock fallback ({exc}); verifying against verified "
                    f"'{repo.remote}/{repo.default_branch}' only."
                )
        strategy = (getattr(getattr(repo, "pr", None), "strategy", "") or "keep-alive").strip().lower()
        feature_branch = (getattr(getattr(record, "pr", None), "branch", "") or "").strip()
        if strategy == "detach" and feature_branch:
            detach_key = f"detach:{remote_ref(repo, feature_branch)}"
            try:
                overrides[detach_key] = git_fetch.fetch_branch_head_sha(
                    repo.remote, feature_branch, cwd=fallback_cwd,
                )
            except git_ops.GitError:
                overrides[detach_key] = ""
    return fetched.upstream_ref, overrides, True


def detach_feature_ready(
    remote: str,
    feature: str,
    content_ref: str | None,
    *,
    cwd: str,
    upstream_overrides: dict[str, str] | None = None,
) -> tuple[bool, str | None] | None:
    """Detach-mode early-ok check against the remote PR feature branch.

    Returns ``(ok, err)`` when a decision is made, or ``None`` when the remote
    feature branch is absent (caller falls through to its standard not-upstream
    guidance). When *upstream_overrides* is active (ref-lock fallback), never
    consults the unrefreshed ``origin/<feature>`` tracking ref: verifies both
    the live *content_ref* and any local *feature* snapshot branch against the
    invocation-owned fetched SHA, or fails closed.
    """
    if not feature or not git_ops.remote_branch_exists(remote, feature, cwd=cwd):
        return None
    if upstream_overrides:
        verified_remote = upstream_overrides.get(f"detach:refs/remotes/{remote}/{feature}", "")
        if not verified_remote:
            return False, (
                f"Cannot verify remote feature branch '{remote}/{feature}' during "
                f"ref-lock fallback -- refusing detach-mode finalize. Resolve the "
                f"stale lock and retry."
            )
        refs_to_check = [
            ref for ref in dict.fromkeys((content_ref or "", feature))
            if ref and git_ops.ref_exists(ref, cwd=cwd)
        ]
        if not refs_to_check:
            return False, (
                f"Cannot resolve local content ref for '{feature}' during "
                f"ref-lock fallback -- refusing detach-mode finalize."
            )
        for local_ref in refs_to_check:
            ahead = git_ops.git(
                "rev-list", "--count", "--end-of-options", f"{verified_remote}..{local_ref}", "--",
                cwd=cwd, check=False,
            )
            count = ahead.stdout.strip()
            if ahead.returncode != 0 or not count.isascii() or not count.isdigit():
                return False, (
                    f"Could not compare '{local_ref}' against verified remote head "
                    f"for '{remote}/{feature}' -- refusing detach-mode finalize."
                )
            if count != "0":
                return False, (
                    f"Feature branch '{feature}' (ref '{local_ref}') has unpushed commits. Run "
                    f"'agent-worktrees push-changes' to update the PR branch, "
                    f"then finalize."
                )
        return True, None

    local = git_ops.git("rev-parse", feature, cwd=cwd, check=False)
    remote_tracking = git_ops.git("rev-parse", f"{remote}/{feature}", cwd=cwd, check=False)
    if local.returncode == 0 and remote_tracking.returncode == 0:
        ahead = git_ops.git(
            "rev-list", "--count", f"{remote}/{feature}..{feature}",
            cwd=cwd, check=False,
        )
        if ahead.returncode == 0 and ahead.stdout.strip() not in ("", "0"):
            return False, (
                f"Feature branch '{feature}' has unpushed commits. Run "
                f"'agent-worktrees push-changes' to update the PR branch, "
                f"then finalize."
            )
    return True, None


def remote_ref(repo: Any, branch: str) -> str:
    """*branch* on the repo's remote, fully qualified: an abbreviated ``origin/dev``
    resolves to a same-named local branch or tag first, which can hold unpublished
    commits."""
    return f"refs/remotes/{repo.remote}/{branch}"


def tracks_pr(record: Any, repo: Any) -> bool:
    """Whether ``finalize`` decides this worktree through its tracked PR: PRs are
    enabled and a PR is tracked by its head branch **or** its number. A PR recorded
    without its branch (``set-pr`` with only ``--url``/``--number``, for work pushed
    from a hand-made branch) is still a PR: its merge and its base are read from the
    provider, and the content is the live checkout. Shared by ``finalize`` and
    ``--explain-landing`` so the two never disagree."""
    pr = getattr(record, "pr", None) if record else None
    return bool(getattr(getattr(repo, "pr", None), "enabled", False) and pr
                and ((getattr(pr, "branch", "") or "").strip() or getattr(pr, "number", None)))


def pr_base(record: Any, repo: Any) -> str:
    """The PR's base on the remote (:func:`remote_ref`) when the tracked PR targets
    a branch other than the configured default one (read from the provider); ""
    otherwise or unknown."""
    from . import finalize_open_pr_gate as fopg, pr_creation_reconcile, pr_creation_state
    pr = getattr(record, "pr", None)
    if pr is None or pr_creation_state.cancelled(pr) or pr_creation_reconcile.retired(pr):
        return ""
    try:
        base = fopg.pr_base_ref(pr, repo)
    except Exception:
        return ""
    return remote_ref(repo, base) if base and base != repo.default_branch else ""


def describe(evidence: list[Landing]) -> str:
    return "Landing checks: " + "; ".join(e.describe() for e in evidence) if evidence else ""


def pr_content_landed(
    record: Any, repo: Any, content_ref: str | None, *, cwd: str,
    upstream_overrides: dict[str, str] | None = None, live_checkout: bool | None = None,
) -> tuple[bool | None, str | None, list[Landing]]:
    """Steps (1) and (2) of ``finalize._pr_finalize_precondition`` on every base
    the PR's work may have landed on.

    1. **Fast path** -- *content_ref*'s content is on a base, gated on the
       tracked merged head (#4400, ``upstream_match_is_trustworthy``).
    2. **Authoritative** -- the PR merged, and *content_ref* carries no commits
       beyond its merged head that aren't on one of the bases.

    Returns ``(True, None, evidence)`` when landed; ``(False, message, evidence)``
    when the PR merged but its content can't be certified; ``(None, None,
    evidence)`` when the PR isn't (confirmed) merged -- the caller's later steps
    decide. The active target lookup stays lazy. A historical target is
    considered only for its own retained branch, with at most one provider
    read per tracked PR in the decision."""
    from . import finalize_open_pr_gate as fopg
    with fopg.one_read_per_pr():
        return _pr_content_landed(
            record, repo, content_ref, cwd=cwd,
            upstream_overrides=upstream_overrides, live_checkout=live_checkout,
        )


def _pr_content_landed(
    record: Any, repo: Any, content_ref: str | None, *, cwd: str,
    checked: dict[str, Landing] | None = None,
    existing_bases: set[str] | None = None,
    upstream_overrides: dict[str, str] | None = None,
    live_checkout: bool | None = None,
) -> tuple[bool | None, str | None, list[Landing]]:
    """Use base availability from this read-only report, or probe it fresh."""
    from . import finalize_open_pr_gate as fopg
    evidence: list[Landing] = []
    overrides = upstream_overrides or {}

    def resolve_base(symbolic_ref: str) -> str:
        if not symbolic_ref:
            return ""
        # When ref-lock fallback overrides are active, only bases with a verified
        # fetched SHA may be consulted; never fall back to an unfetched symbolic
        # tracking ref (e.g. a PR base whose lookup failed during fetch and later
        # recovered). Symbolic identities remain bound via symbolic_base_aliases.
        return overrides.get(symbolic_ref, "") if overrides else symbolic_ref

    def fast(upstream: str) -> bool:
        if content_ref is None or not upstream:
            return False
        if checked is not None:
            complete = checked.get(upstream)
            if complete is None:
                return False
            result = Landing(
                complete.ref, complete.upstream, ancestor=complete.ancestor,
                cherry=None if complete.ancestor else complete.cherry,
                squash=None if complete.ancestor or complete.cherry else complete.squash,
                blobs=None if complete.ancestor or complete.cherry or complete.squash
                else complete.blobs,
            )
        else:
            result = landing(content_ref, upstream, cwd)
            if result.ancestor is None:
                return False
        evidence.append(result)
        return result.landed and fopg.upstream_match_is_trustworthy(
            record, content_ref, upstream, cwd=cwd, repo=repo,
            upstream_overrides=upstream_overrides, live_checkout=live_checkout,
        )

    default_ref = remote_ref(repo, repo.default_branch)
    default = resolve_base(default_ref)
    active_aliases = {default_ref: default} if overrides and default else {}
    with symbolic_base_aliases(active_aliases):
        if fast(default):
            return True, None, evidence
    # Keep the active base lookup lazy and historical aliases out of live evidence.
    other_ref = pr_base(record, repo)
    other = resolve_base(other_ref)
    if overrides and other:
        active_aliases[other_ref] = other
    with symbolic_base_aliases(active_aliases):
        if fast(other):
            return True, None, evidence
        if fopg.pr_merge_status(record, repo) is not True:
            return None, None, evidence
        bases = [
            b for b in (default, other)
            if b and (b in existing_bases if existing_bases is not None
                      else git_ops.ref_exists(b, cwd=cwd))
        ] or ([default] if default else [])
        # The shared bases cover the live checkout. An additional historical
        # target can only cover its own cleanup branch.
        if bases and not fopg.merged_content_exceeds(
            record, content_ref, tuple(bases), cwd=cwd, repo=repo,
            upstream_overrides=upstream_overrides, live_checkout=live_checkout,
        ):
            return True, None, evidence
        message = fopg.merged_pr_block_message(
            record, content_ref, tuple(bases), cwd=cwd, repo=repo,
            upstream_overrides=upstream_overrides, live_checkout=live_checkout,
        )
        detail = describe(evidence)
        return False, f"{message}\n{detail}" if detail else message, evidence


def explain(record: Any, repo: Any, worktree_path: str, anchor: str) -> dict[str, Any]:
    """Read-only: what ``finalize`` would test to decide whether this PR-mode
    worktree's work landed, and every check's verdict -- nothing is fetched,
    finalized or recorded."""
    from . import finalize_open_pr_gate as fopg
    with fopg.one_read_per_pr(), report_history_snapshot():
        return _explain(record, repo, worktree_path, anchor)


def _explain(record: Any, repo: Any, worktree_path: str, anchor: str) -> dict[str, Any]:
    from pathlib import Path

    from . import finalize_open_pr_gate as fopg
    live_checkout = bool(worktree_path and Path(worktree_path).exists())
    cwd = worktree_path if live_checkout else anchor
    pr = getattr(record, "pr", None)
    content_ref = fopg.resolve_precondition_ref(
        getattr(pr, "branch", "") or "", record.worktree_id, worktree_path, cwd=cwd)
    bases = [b for b in (remote_ref(repo, repo.default_branch), pr_base(record, repo)) if b]
    existing_bases = {b for b in bases if git_ops.ref_exists(b, cwd=cwd)}
    checks = {b: landing(content_ref, b, cwd, explain=True)
              for b in bases if content_ref and b in existing_bases}
    # A read-only report already has complete checks; pruning still uses fresh reads.
    if tracks_pr(record, repo):
        ok, message, _ = _pr_content_landed(
            record, repo, content_ref, cwd=cwd, checked=checks,
            existing_bases=existing_bases, live_checkout=live_checkout,
        )
    else:
        ok, message = None, None
    return {
        "worktree_id": record.worktree_id,
        "content_ref": content_ref,
        "created_from": creation_point(content_ref, cwd, published_bases=tuple(bases)) if content_ref else "",
        "bases": [b.removeprefix("refs/remotes/") for b in bases],
        "missing_bases": [b.removeprefix("refs/remotes/") for b in bases
                          if b not in existing_bases],
        "checks": [check.to_dict() for check in checks.values()],
        "pr": {"number": getattr(pr, "number", None), "state": getattr(pr, "state", ""),
               "head_sha": getattr(pr, "head_sha", "")} if pr else None,
        "landed": ok,
        "message": message,
    }
