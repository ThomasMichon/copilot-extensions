"""Landing proof for a retained feature branch whose PR used another base."""
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from agent_worktrees import finalize, finalize_landing, providers
from agent_worktrees.config import PRConfig, RepoConfig
from agent_worktrees.providers import PullResult
from agent_worktrees.tracking import PRRecord, WorktreeRecord
from test_finalize_landing import _commit, _git, _identity

pytestmark = pytest.mark.usefixtures("git_only_mux")


@dataclass
class Provider:
    pulls: dict[int, PullResult | Exception]
    reads: list[int] = field(default_factory=list)

    def get_pull(self, repo: str, number: int, **kwargs: object) -> PullResult:
        self.reads.append(number)
        result = self.pulls[number]
        if isinstance(result, Exception):
            raise result
        return result


@dataclass
class SplitTarget:
    clone: Path
    active: PRRecord
    old: PRRecord
    old_target: str
    record: WorktreeRecord
    repo: RepoConfig
    provider: Provider

    @property
    def cwd(self) -> str:
        return str(self.clone)


ACTIVE_REF = "worktree/landing"
MAIN = "refs/remotes/origin/main"
DEV = "refs/remotes/origin/dev"


@pytest.fixture
def split_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SplitTarget:
    clone = tmp_path
    _git("init", "-q", "--template=", "-b", ACTIVE_REF, cwd=clone)
    _identity(clone)
    _commit(clone, "initial.txt", "initial\n")
    initial = _git("rev-parse", "HEAD", cwd=clone)
    _commit(clone, "current.txt", "current work\n")
    active_head = _git("rev-parse", "HEAD", cwd=clone)
    _git("update-ref", DEV, active_head, cwd=clone)
    _git("branch", "pr/current", active_head, cwd=clone)

    _git("checkout", "-qb", "pr/older", initial, cwd=clone)
    _commit(clone, "older.txt", "earlier work\n")
    old_head = _git("rev-parse", "HEAD", cwd=clone)
    _git("checkout", "-q", "--detach", initial, cwd=clone)
    _git("merge", "--no-ff", "-qm", "Merge earlier work", old_head, cwd=clone)
    old_target = _git("rev-parse", "HEAD", cwd=clone)
    _git("update-ref", MAIN, old_target, cwd=clone)
    _git("branch", "-f", "pr/older", old_target, cwd=clone)
    _git("checkout", "-q", ACTIVE_REF, cwd=clone)

    old = PRRecord(branch="pr/older", state="merged", number=6,
                   provider="github", repo="owner/repo", head_sha=old_head)
    active = replace(old, branch="pr/current", number=7, head_sha=active_head)
    record = WorktreeRecord(
        worktree_id="landing", branch=ACTIVE_REF, worktree_path=str(clone), repo="owner/repo",
        machine="", platform="", started_at="", last_resumed_at="", resume_count=0,
        title=None, status="active", completed_at=None, prs=[old, active],
    )
    repo = RepoConfig(anchor=str(clone), worktree_root=str(clone), default_branch="dev",
                      pr=PRConfig(enabled=True, provider="github"))
    provider = Provider({
        6: PullResult(state="merged", merged=True, head_sha=old_head, base_ref="refs/heads/main"),
        7: PullResult(state="merged", merged=True, head_sha=active_head, base_ref="dev"),
    })
    monkeypatch.setattr(providers, "get_provider", lambda _name: provider)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *a, **kw: None)
    return SplitTarget(clone, active, old, old_target, record, repo, provider)


@pytest.mark.parametrize("case", [
    "landed", "shared-base", "later-commit", "closed", "open", "unavailable", "missing-head",
    "missing-base", "missing-target-ref", "live-checkout", "active-feature", "tracked-branch",
    "other-historical-branch", "checked-out-historical-branch",
])
def test_historical_landing_target_is_verified_and_scoped(split_target: SplitTarget, case: str) -> None:
    s = split_target
    pulls = s.provider.pulls
    if case == "shared-base":
        _git("branch", "-f", s.old.branch, s.old.head_sha, cwd=s.clone)
    elif case == "later-commit":
        _git("checkout", "-q", s.old.branch, cwd=s.clone)
        _commit(s.clone, "later.txt", "unpublished\n")
        _git("checkout", "-q", ACTIVE_REF, cwd=s.clone)
    elif case in ("closed", "open"):
        pulls[6] = PullResult(state=case, head_sha=s.old.head_sha, base_ref="main")
    elif case == "unavailable":
        pulls[6] = RuntimeError("provider unavailable")
    elif case == "missing-head":
        s.old.head_sha = ""
        pulls[6] = PullResult(state="merged", merged=True, base_ref="main")
    elif case == "missing-base":
        pulls[6] = PullResult(state="merged", merged=True, head_sha=s.old.head_sha)
    elif case == "missing-target-ref":
        _git("update-ref", "-d", MAIN, cwd=s.clone)
        _git("branch", "origin/main", s.old_target, cwd=s.clone)
    elif case == "live-checkout":
        _git("reset", "-q", "--hard", s.old_target, cwd=s.clone)
    elif case == "active-feature":
        _git("branch", "-f", s.active.branch, s.old_target, cwd=s.clone)
    elif case == "tracked-branch":
        s.record.branch = s.old.branch
    elif case == "checked-out-historical-branch":
        _git("checkout", "-q", s.old.branch, cwd=s.clone)
    elif case == "other-historical-branch":
        other = replace(s.old, branch="pr/another", number=5)
        _git("branch", other.branch, s.old_target, cwd=s.clone)
        s.record.prs.insert(1, other)
        pulls[5] = PullResult(state="merged", merged=True, head_sha=other.head_sha, base_ref="dev")

    before = _git("show-ref", "--head", cwd=s.clone)
    landed = case in ("landed", "shared-base")
    report = finalize_landing.explain(s.record, s.repo, s.cwd, s.cwd)
    assert report["landed"] is landed, report["message"]
    assert report["bases"] == ["origin/dev"] and report["missing_bases"] == []
    assert s.provider.reads.count(6) <= 1
    if case in ("landed", "later-commit", "closed", "open", "unavailable", "missing-head",
                "missing-base", "missing-target-ref"):
        assert s.provider.reads.count(6) == 1
    if case == "shared-base":
        assert s.provider.reads == [7]  # explain reads the active base, not the historical PR

    s.provider.reads.clear()
    assert finalize._pr_finalize_precondition(s.record, s.repo, s.cwd, s.cwd) == (
        landed, report["message"],
    )
    assert s.provider.reads.count(6) <= 1
    if case == "shared-base":
        assert not s.provider.reads
    if case == "later-commit":
        assert "ref 'pr/older' has 1 commit(s)" in report["message"]
        assert f"{DEV}, {MAIN}." in report["message"]
    if case in ("closed", "open", "unavailable", "missing-head", "missing-base", "missing-target-ref"):
        assert "merge boundary can't be verified" in report["message"]
    if case in ("live-checkout", "active-feature", "tracked-branch", "checked-out-historical-branch"):
        assert "further commits" in report["message"]
        assert "origin/main" not in report["message"]
    if case == "other-historical-branch":
        assert "ref 'pr/another' has 1 commit(s)" in report["message"]
        assert "origin/main" not in report["message"]
    assert _git("show-ref", "--head", cwd=s.clone) == before
    assert not _git("status", "--porcelain", cwd=s.clone)


@pytest.mark.parametrize("override", ["verified", "stale-symbolic", "absent", "failed"])
def test_historical_landing_target_during_ref_lock_fallback(split_target: SplitTarget, override: str) -> None:
    s = split_target
    overrides = {DEV: s.active.head_sha}
    if override == "verified":
        # The fetched SHA is sufficient even if the tracking ref does not exist.
        _git("update-ref", "-d", MAIN, cwd=s.clone)
        overrides[MAIN] = s.old_target
    elif override == "stale-symbolic":
        # The symbolic ref contains the work but the fetched target does not.
        overrides[MAIN] = overrides[DEV]
    elif override == "failed":
        overrides[MAIN] = ""
    ok, message, _ = finalize_landing.pr_content_landed(
        s.record, s.repo, ACTIVE_REF, cwd=s.cwd, upstream_overrides=overrides,
    )
    assert ok is (override == "verified"), message
    if override in ("absent", "failed"):
        assert message is not None and "merge boundary can't be verified" in message


@pytest.mark.parametrize("mode", ["tracked-branch", "checked-out-branch"])
def test_protected_or_checked_out_historical_branch_refreshes_stale_head_without_widening_bases(
    split_target: SplitTarget, mode: str,
) -> None:
    """A protected or checked-out historical branch refreshes its stale recorded
    merged head so shared-base validation passes after a raw push + squash merge,
    without gaining access to the historical PR's separate landing target."""
    s = split_target
    # Make both active and historical recorded heads stale simultaneously so
    # merged_content_exceeds must refresh every merged entry without short-circuiting.
    _git("checkout", "-q", ACTIVE_REF, cwd=s.clone)
    _commit(s.clone, "active-raw-push.txt", "active raw push\n")
    active_pushed = _git("rev-parse", "HEAD", cwd=s.clone)
    _git("branch", "-f", s.active.branch, active_pushed, cwd=s.clone)
    s.provider.pulls[7] = PullResult(
        state="merged", merged=True, head_sha=active_pushed, base_ref="dev",
    )

    _git("checkout", "-q", s.old.branch, cwd=s.clone)
    _git("reset", "-q", "--hard", s.old.head_sha, cwd=s.clone)
    _commit(s.clone, "raw-push.txt", "raw pushed commit\n")
    pushed_head = _git("rev-parse", "HEAD", cwd=s.clone)
    if mode == "tracked-branch":
        _git("checkout", "-q", ACTIVE_REF, cwd=s.clone)
        s.record.branch = s.old.branch
    s.provider.pulls[6] = PullResult(
        state="merged", merged=True, head_sha=pushed_head, base_ref="refs/heads/main",
    )

    ok, message, _ = finalize_landing.pr_content_landed(
        s.record, s.repo, ACTIVE_REF, cwd=s.cwd,
    )
    assert ok is True, message
    assert s.active.head_sha == active_pushed
    assert s.old.head_sha == pushed_head

    # Even with a refreshed head, a commit beyond pushed_head that only exists
    # on origin/main must still refuse on a protected or checked-out branch.
    if mode == "checked-out-branch":
        _git("reset", "-q", "--hard", s.old_target, cwd=s.clone)
    else:
        _git("branch", "-f", s.old.branch, s.old_target, cwd=s.clone)
    ok_after, msg_after, _ = finalize_landing.pr_content_landed(
        s.record, s.repo, ACTIVE_REF, cwd=s.cwd,
    )
    assert ok_after is False
    assert msg_after is not None and "origin/main" not in msg_after


@pytest.mark.parametrize("case", [
    "detached-at-historical-merge",
    "detached-unpublished",
    "detached-missing-record-path",
    "detached-stale-record-path",
    "untracked-branch",
])
def test_detached_or_untracked_live_head_divergence_refuses(
    split_target: SplitTarget, case: str,
) -> None:
    """When live HEAD is detached at a historical merge (with or without extra
    unpublished commits, including when record.worktree_path is empty or stale
    while a resolved checkout exists) or on an untracked branch while
    resolve_precondition_ref selects the active worktree branch, explain and
    finalize must still validate live HEAD against active/default boundaries."""
    s = split_target
    if case == "detached-at-historical-merge":
        _git("checkout", "-q", "--detach", s.old_target, cwd=s.clone)
    elif case in ("detached-unpublished", "detached-missing-record-path", "detached-stale-record-path"):
        _git("checkout", "-q", "--detach", s.old_target, cwd=s.clone)
        _commit(s.clone, "detached-wip.txt", "unpublished detached commit\n")
        if case == "detached-missing-record-path":
            s.record.worktree_path = ""
        elif case == "detached-stale-record-path":
            s.record.worktree_path = str(s.clone / "nonexistent-stale-checkout")
    else:
        _git("checkout", "-qb", "side-wip", s.old_target, cwd=s.clone)
        _commit(s.clone, "side-wip.txt", "unpublished branch commit\n")

    report = finalize_landing.explain(s.record, s.repo, s.cwd, s.cwd)
    assert report["landed"] is False, report["message"]
    assert report["message"] is not None
    assert "ref 'HEAD'" in report["message"]
    assert "origin/main" not in report["message"]
    assert finalize._pr_finalize_precondition(s.record, s.repo, s.cwd, s.cwd) == (
        False, report["message"],
    )


def test_absent_checkout_anchor_only_ignores_anchor_head(split_target: SplitTarget) -> None:
    """When the worktree checkout is absent and finalize/explain fall back to
    the anchor repository, the anchor's own detached HEAD must not block a
    fully landed split-target worktree."""
    s = split_target
    _git("checkout", "-q", "--detach", s.old_target, cwd=s.clone)
    _commit(s.clone, "anchor-only.txt", "unrelated anchor commit\n")
    missing_checkout = str(s.clone / "already-deleted-worktree")
    s.record.worktree_path = missing_checkout

    report = finalize_landing.explain(s.record, s.repo, missing_checkout, s.cwd)
    assert report["landed"] is True, report["message"]
    assert finalize._pr_finalize_precondition(s.record, s.repo, missing_checkout, s.cwd) == (
        True, None,
    )
