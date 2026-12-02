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

from typing import Any, cast

from . import git_ops
from .finalize_ref import Landing, creation_point, landing, report_history_snapshot


def remote_ref(repo: Any, branch: str) -> str:
    """*branch* on the repo's remote, fully qualified: an abbreviated ``origin/dev``
    resolves to a same-named local branch or tag first, which can hold unpublished
    commits."""
    return f"refs/remotes/{repo.remote}/{branch}"


def fetch_landing_refs(repo: Any, record: Any, *, cwd: str) -> None:
    """Fetch only the refs finalize compares against: the default branch, plus
    the PR's head branch in ``detach`` mode (best effort, since a merged PR's
    branch is often deleted). Never every remote branch or tag."""
    git_ops.fetch(repo.remote, cwd=cwd, branch=repo.default_branch)
    extra = []
    base = pr_base(record, repo) if tracks_pr(record, repo) else ""
    if base:
        extra.append(base.removeprefix(f"refs/remotes/{repo.remote}/"))
    pr = getattr(record, "pr", None) if record else None
    feature = (getattr(pr, "branch", "") or "").strip()
    strategy = (getattr(getattr(repo, "pr", None), "strategy", "") or "").strip().lower()
    if strategy == "detach" and feature:
        extra.append(feature)
    for branch in dict.fromkeys(b for b in extra if b != repo.default_branch):
        try:
            git_ops.fetch(repo.remote, cwd=cwd, branch=branch)
        except git_ops.GitError:
            pass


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
    from . import finalize_open_pr_gate as fopg, pr_creation_state
    if pr_creation_state.cancelled(cast(Any, getattr(record, "pr", None))):
        return ""
    try:
        base = fopg.pr_base_ref(getattr(record, "pr", None), repo)
    except Exception:
        return ""
    return remote_ref(repo, base) if base and base != repo.default_branch else ""


def describe(evidence: list[Landing]) -> str:
    return "Landing checks: " + "; ".join(e.describe() for e in evidence) if evidence else ""


def pr_content_landed(
    record: Any, repo: Any, content_ref: str | None, *, cwd: str,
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
    decide. The provider is asked for the PR's base only when the default
    branch doesn't already hold the work, and each tracked PR is read from it at
    most once per call."""
    from . import finalize_open_pr_gate as fopg
    with fopg.one_read_per_pr():
        return _pr_content_landed(record, repo, content_ref, cwd=cwd)


def _pr_content_landed(
    record: Any, repo: Any, content_ref: str | None, *, cwd: str,
    checked: dict[str, Landing] | None = None,
    existing_bases: set[str] | None = None,
) -> tuple[bool | None, str | None, list[Landing]]:
    """Use base availability from this read-only report, or probe it fresh."""
    from . import finalize_open_pr_gate as fopg
    evidence: list[Landing] = []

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
            record, content_ref, upstream, cwd=cwd, repo=repo)

    default = remote_ref(repo, repo.default_branch)
    if fast(default):
        return True, None, evidence
    other = pr_base(record, repo)
    if fast(other):
        return True, None, evidence
    if fopg.pr_merge_status(record, repo) is not True:
        return None, None, evidence
    bases = [
        b for b in (default, other)
        if b and (b in existing_bases if existing_bases is not None
                  else git_ops.ref_exists(b, cwd=cwd))
    ] or [default]
    # Every validated base at once: a commit on any of them is published, so branches
    # pulled forward onto different bases (one PR onto main, another onto dev) all pass.
    if not cast(Any, fopg).merged_content_exceeds(record, content_ref, tuple(bases), cwd=cwd, repo=repo):
        return True, None, evidence
    message = fopg.merged_pr_block_message(record, content_ref, tuple(bases), cwd=cwd)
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
    cwd = worktree_path if worktree_path and Path(worktree_path).exists() else anchor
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
            record, repo, content_ref, cwd=cwd, checked=checks, existing_bases=existing_bases,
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
