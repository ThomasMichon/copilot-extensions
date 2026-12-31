"""Replay only work that follows a verified squash merge."""

from dataclasses import dataclass
from pathlib import Path

import pytest

from agent_worktrees import finalize_open_pr_gate, git_collab, git_ops, pr_ops, providers, tracking
from agent_worktrees.config import Config, PRConfig
from agent_worktrees.pr_merged_boundary import _is_exact_squash_result
from agent_worktrees.providers.base import ProviderError, PullResult

UPSTREAM = "origin/master"
HEADING = "### State model"
PARAGRAPH = "The state describes the current work."
STATUS_FILES = {"progress.txt", "status.txt"}


@dataclass(frozen=True)
class SquashCase:
    config: Config
    worktree_id: str
    path: Path
    anchor: Path
    base: str
    head: str
    squash: str


def _git(*args: str, cwd: Path) -> str:
    return git_ops.git(*args, cwd=cwd).stdout.strip()


def _commit(path: Path, message: str, **files: str) -> str:
    for name, contents in files.items():
        (path / name).write_text(contents, encoding="utf-8", newline="\n")
    _git("add", "--", *files, cwd=path)
    _git("commit", "-m", message, cwd=path)
    return _git("rev-parse", "HEAD", cwd=path)


def _record(case: SquashCase) -> tracking.WorktreeRecord:
    record = tracking.load_record_by_id(case.worktree_id)
    assert record is not None
    return record


@pytest.fixture
def squash_history(pr_repo: tuple[Config, str, Path, Path]) -> SquashCase:
    config, worktree_id, path, _ = pr_repo
    anchor = Path(config.default_repo.anchor)
    # Repeated blank lines let plain rebase insert a second copy without a conflict.
    readme = f"# Project\n\n### Notes\n\nGeneral notes.\n\n{HEADING}\n\n\n\n"
    base = _commit(anchor, "Set up the README", **{"README.md": readme})
    _git("reset", "--hard", base, cwd=path)
    first = readme.replace(HEADING, f"{HEADING} (current implementation)\n\n{PARAGRAPH}\n")
    _commit(path, "Describe the state model", **{"README.md": first})
    final = first.replace(f"{HEADING} (current implementation)", HEADING).replace(
        PARAGRAPH, f"**Current implementation.** {PARAGRAPH}",
    )
    head = _commit(path, "Keep the heading anchor", **{"README.md": final})
    _git("merge", "--squash", head, cwd=anchor)
    _git("commit", "-m", "Squash state model changes", cwd=anchor)
    squash = _git("rev-parse", "HEAD", cwd=anchor)
    _git("push", "origin", "master", cwd=anchor)

    return SquashCase(config, worktree_id, path, anchor, base, head, squash)


def _track_boundary(
    case: SquashCase, head: str, *, state: str, provider_confirmed: bool = True,
) -> None:
    record = _record(case)
    record.prs.append(tracking.PRRecord(
        state=state,
        head_sha=head,
        base_sha=case.base,
        provider_confirmed_terminal=provider_confirmed,
    ))
    tracking.save_record(record)


@pytest.fixture
def squash_case(squash_history: SquashCase) -> SquashCase:
    _track_boundary(squash_history, squash_history.head, state="merged")
    return squash_history


def _status_commit(path: Path) -> str:
    return _commit(path, "Update status", **{"progress.txt": "progress\n", "status.txt": "status\n"})


def _assert_status_only(path: Path) -> None:
    assert _git("rev-list", "--count", f"{UPSTREAM}..HEAD", cwd=path) == "1"
    assert set(_git("diff", "--name-only", UPSTREAM, "HEAD", cwd=path).splitlines()) == STATUS_FILES
    assert _git("show", "HEAD:README.md", cwd=path).count(PARAGRAPH) == 1


def _assert_recovery(path: Path, original: str) -> None:
    refs = _git(
        "for-each-ref", "--format=%(refname) %(objectname)", "refs/agent-worktrees/recovery",
        cwd=path,
    )
    assert any(line.endswith(f"/local {original}") for line in refs.splitlines())
    git_dir = Path(_git("rev-parse", "--absolute-git-dir", cwd=path))
    assert not (git_dir / "agent-worktrees-pr-recovery-pending.json").exists()


def _publish(case: SquashCase) -> None:
    result = pr_ops.create_pr(case.worktree_id, case.config, title="Update status")
    assert result["success"], result
    assert result["surviving_commits"] == 1
    _assert_status_only(case.path)
    published = f"origin/{result['branch']}"
    assert set(_git("diff", "--name-only", UPSTREAM, published, cwd=case.path).splitlines()) == STATUS_FILES


def test_sync_then_publish_a_new_status_commit(squash_case: SquashCase) -> None:
    case = squash_case
    assert git_collab.sync_forward(case.worktree_id, case.config)
    assert _git("rev-parse", "HEAD", cwd=case.path) == case.squash
    assert _git("show", "HEAD:README.md", cwd=case.path).count(PARAGRAPH) == 1
    _assert_recovery(case.path, case.head)

    _status_commit(case.path)
    _publish(case)


def test_sync_preserves_a_status_commit_made_before_sync(squash_case: SquashCase) -> None:
    case = squash_case
    status_head = _status_commit(case.path)

    assert git_collab.sync_forward(case.worktree_id, case.config)
    _assert_status_only(case.path)
    _assert_recovery(case.path, status_head)


def test_publish_without_prior_sync(squash_case: SquashCase) -> None:
    _status_commit(squash_case.path)
    _publish(squash_case)


def test_sync_finds_a_squash_behind_the_upstream_tip(squash_case: SquashCase) -> None:
    case = squash_case
    _commit(case.anchor, "Add notes", **{"notes.txt": "notes\n"})
    upstream = _commit(case.anchor, "Add a license", **{"LICENSE": "license\n"})
    _git("push", "origin", "master", cwd=case.anchor)

    assert git_collab.sync_forward(case.worktree_id, case.config)
    assert _git("rev-parse", "HEAD", cwd=case.path) == upstream
    assert _git("show", "HEAD:README.md", cwd=case.path).count(PARAGRAPH) == 1
    _assert_recovery(case.path, case.head)


def _track_live_pr(case: SquashCase, head: str) -> str:
    record = _record(case)
    branch = "feature/live"
    _git("push", "origin", f"{head}:refs/heads/{branch}", cwd=case.path)
    record.prs.append(tracking.PRRecord(
        state="open", number=1, branch=branch, repo="example/project",
        head_sha=head, base_sha=case.base, provider="gitea", remote="origin",
    ))
    tracking.save_record(record)
    return branch


def _mock_provider(
    monkeypatch: pytest.MonkeyPatch, *, merged: bool,
) -> list[int | None]:
    calls: list[int | None] = []

    class Provider:
        def get_pull(
            self, repo: str, number: int | None, *, api_base: str, token: str,
        ) -> PullResult:
            assert repo == "example/project"
            calls.append(number)
            return PullResult(state="closed" if merged else "open", merged=merged)

    def trusted_target(
        pr: tracking.PRRecord, policy: PRConfig, fallback: str,
    ) -> tuple[Provider, str]:
        return Provider(), pr.repo

    monkeypatch.setattr(finalize_open_pr_gate, "trusted_target", trusted_target)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_: "")
    return calls


def _rebase_boundaries(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    real_rebase = git_ops.rebase
    boundaries: list[str | None] = []

    def rebase(onto: str, *, cwd: str | Path, after: str | None = None) -> bool:
        boundaries.append(after)
        return real_rebase(onto, cwd=cwd, after=after)

    monkeypatch.setattr(git_ops, "rebase", rebase)
    return boundaries


@pytest.mark.parametrize("merged", [True, False], ids=["confirmed-merged", "still-open"])
def test_sync_checks_provider_when_live_pr_matches_squash(
    squash_history: SquashCase, monkeypatch: pytest.MonkeyPatch, merged: bool,
) -> None:
    case = squash_history
    remote_branch = _track_live_pr(case, case.head)
    calls = _mock_provider(monkeypatch, merged=merged)
    boundaries = _rebase_boundaries(monkeypatch)

    assert git_collab.sync_forward(case.worktree_id, case.config)
    assert calls == [1]
    assert boundaries == [case.head if merged else None]
    pr = _record(case).pr
    assert pr is not None
    assert pr.state == ("merged" if merged else "open")
    assert _git("rev-parse", f"origin/{remote_branch}", cwd=case.path) == case.head
    if merged:
        assert _git("rev-parse", "HEAD", cwd=case.path) == case.squash
    else:
        assert _git("rev-list", "--count", f"{UPSTREAM}..HEAD", cwd=case.path) == "2"
        assert _git("show", "HEAD:README.md", cwd=case.path).count(PARAGRAPH) == 2
    _assert_recovery(case.path, case.head)


@pytest.mark.parametrize("state", ["closed", "abandoned"])
def test_sync_does_not_exclude_a_pr_closed_without_merge(
    squash_history: SquashCase, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    case = squash_history
    _track_boundary(case, case.head, state=state)
    boundaries = _rebase_boundaries(monkeypatch)

    assert git_collab.sync_forward(case.worktree_id, case.config)
    assert boundaries == [None]
    assert _git("rev-list", "--count", f"{UPSTREAM}..HEAD", cwd=case.path) == "2"


def test_matching_patch_id_does_not_allow_dropping_an_unlanded_tree(
    squash_history: SquashCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = squash_history
    readme = (case.path / "README.md").read_text(encoding="utf-8")
    unlanded = _commit(
        case.path, "Adjust paragraph spacing",
        **{"README.md": readme.replace(PARAGRAPH, PARAGRAPH.replace("state", "state ", 1))},
    )
    assert pr_ops._patch_id(case.base, unlanded, cwd=str(case.path), ignore_context=True) == (
        pr_ops._patch_id(case.base, case.squash, cwd=str(case.path), ignore_context=True)
    )
    assert not _is_exact_squash_result(case.base, unlanded, case.squash, cwd=str(case.path))
    _track_boundary(case, unlanded, state="merged")
    boundaries = _rebase_boundaries(monkeypatch)

    git_collab.sync_forward(case.worktree_id, case.config)
    assert boundaries == [None]
    assert "state  describes" in _git("show", "HEAD:README.md", cwd=case.path)


@pytest.mark.parametrize("relationship", ["same", "unrelated", "descendant"])
def test_sync_respects_stacked_live_pr(
    squash_case: SquashCase, monkeypatch: pytest.MonkeyPatch, relationship: str,
) -> None:
    case = squash_case
    if relationship == "unrelated":
        _git("switch", "--create", "side", case.base, cwd=case.path)
        published = _status_commit(case.path)
        _git("switch", f"worktree/{case.worktree_id}", cwd=case.path)
        _git("merge", "--no-ff", "side", cwd=case.path)
    else:
        published = case.head if relationship == "same" else _status_commit(case.path)
    _track_live_pr(case, published)
    calls = _mock_provider(monkeypatch, merged=False)
    boundaries = _rebase_boundaries(monkeypatch)

    assert git_collab.sync_forward(case.worktree_id, case.config)
    assert boundaries == [case.head if relationship == "descendant" else None]
    assert calls == ([1] if relationship == "same" else [])
    if relationship == "descendant":
        _assert_status_only(case.path)
    elif relationship == "unrelated":
        assert _git("show", "HEAD:status.txt", cwd=case.path) == "status"
    else:
        assert _git("rev-list", "--count", f"{UPSTREAM}..HEAD", cwd=case.path) == "2"


@pytest.mark.parametrize("diverged", [True, False], ids=["diverged", "already-current"])
@pytest.mark.parametrize("operation", ["sync", "publish"])
def test_ordinary_rebase_when_merged_head_is_already_upstream_ancestor(
    pr_repo: tuple[Config, str, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    diverged: bool,
    operation: str,
) -> None:
    """With M -> B (-> C) on upstream and M -> B -> local in the worktree,
    never pass M as --onto because that would replay the shared commit B."""
    config, worktree_id, path, _ = pr_repo
    anchor = Path(config.default_repo.anchor)
    base = _git("rev-parse", "origin/master", cwd=anchor)

    # M lands directly on upstream (ancestor of upstream, not squashed).
    merged_head = _commit(anchor, "Land PR M", **{"m.txt": "from M\n"})
    # Shared upstream commit B modifies shared.txt after M.
    shared_b = _commit(anchor, "Shared upstream B", **{"shared.txt": "line from B\n"})
    if diverged:
        # C edits shared.txt further on upstream so replaying B would conflict.
        _commit(anchor, "Later upstream C", **{"shared.txt": "line from B\nline from C\n"})
    _git("push", "origin", "master", cwd=anchor)

    # Worktree sits at M -> B -> local (status commit).
    _git("fetch", "origin", cwd=path)
    _git("reset", "--hard", shared_b, cwd=path)
    _status_commit(path)

    record = tracking.load_record_by_id(worktree_id)
    assert record is not None
    record.prs.append(tracking.PRRecord(
        state="merged",
        head_sha=merged_head,
        base_sha=base,
        provider_confirmed_terminal=True,
    ))
    tracking.save_record(record)

    boundaries = _rebase_boundaries(monkeypatch)
    if operation == "sync":
        assert git_collab.sync_forward(worktree_id, config)
        assert boundaries == [None]
        assert _git("rev-list", "--count", f"{UPSTREAM}..HEAD", cwd=path) == "1"
        assert set(_git("diff", "--name-only", UPSTREAM, "HEAD", cwd=path).splitlines()) == STATUS_FILES
    else:
        result = pr_ops.create_pr(worktree_id, config, title="Update status")
        assert result["success"], result
        assert boundaries == [None]
        assert result["surviving_commits"] == 1
        assert set(_git("diff", "--name-only", UPSTREAM, "HEAD", cwd=path).splitlines()) == STATUS_FILES
        published = f"origin/{result['branch']}"
        assert set(_git("diff", "--name-only", UPSTREAM, published, cwd=path).splitlines()) == STATUS_FILES
    expected_shared = "line from B\nline from C" if diverged else "line from B"
    assert _git("show", "HEAD:shared.txt", cwd=path) == expected_shared


@pytest.mark.parametrize("provider_outcome", ["open", "unavailable"])
def test_direct_publish_does_not_trust_missing_branch_inference_when_unconfirmed(
    squash_history: SquashCase,
    monkeypatch: pytest.MonkeyPatch,
    provider_outcome: str,
) -> None:
    """Missing-branch fallback (#1984) retires a deleted branch without provider
    confirmation. Even when an older upstream squash commit matches, create_pr
    must not exclude those commits (e.g., when the squash was reverted)."""
    case = squash_history
    # Upstream reverts the earlier squash so re-applying the branch's work is intended.
    _git("revert", "--no-edit", case.squash, cwd=case.anchor)
    _git("push", "origin", "master", cwd=case.anchor)

    remote_branch = _track_live_pr(case, case.head)
    # Delete the remote PR head branch so create_pr's #1984 missing-branch fallback runs.
    _git("push", "origin", "--delete", remote_branch, cwd=case.path)

    class Provider:
        def get_pull(
            self, repo: str, number: int | None, *, api_base: str, token: str,
        ) -> PullResult:
            assert repo == "example/project"
            if provider_outcome == "unavailable":
                raise ProviderError("provider unavailable")
            return PullResult(state="open", merged=False)

    def trusted_target(
        pr: tracking.PRRecord, policy: PRConfig, fallback: str,
    ) -> tuple[Provider, str]:
        return Provider(), pr.repo

    monkeypatch.setattr(finalize_open_pr_gate, "trusted_target", trusted_target)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_: "")
    boundaries = _rebase_boundaries(monkeypatch)

    result = pr_ops.create_pr(case.worktree_id, case.config, title="Reapply state model")
    assert result["success"], result
    assert boundaries == [None]

    retired = _record(case).prs[0]
    assert retired.state == "merged"
    assert retired.provider_confirmed_terminal is False
    # The reverted work was preserved in the new PR instead of being silently dropped.
    published = f"origin/{result['branch']}"
    assert _git("show", f"{published}:README.md", cwd=case.path).count(PARAGRAPH) == 1


def test_sync_does_not_exclude_unconfirmed_inferred_merged_record(
    squash_history: SquashCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A persisted state='merged' record lacking provider_confirmed_terminal
    (such as one written by #1984 branch-retirement inference) is never trusted
    as an --onto exclusion boundary."""
    case = squash_history
    _track_boundary(case, case.head, state="merged", provider_confirmed=False)
    boundaries = _rebase_boundaries(monkeypatch)

    assert git_collab.sync_forward(case.worktree_id, case.config)
    assert boundaries == [None]
    assert _git("rev-list", "--count", f"{UPSTREAM}..HEAD", cwd=case.path) == "2"
