"""finalize fetches only the branches it compares against, and its landing
checks never fault in missing blobs on a partial clone."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_worktrees import finalize_landing, finalize_ref, git_lazy_fetch, git_ops


def test_landing_checks_never_lazy_fetch_blobs(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, str]] = []

    def fake_git(*_args: str, **_kw: object) -> SimpleNamespace:
        seen.append(git_lazy_fetch.env())
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(git_ops, "git", fake_git)
    finalize_ref.landing("feature", "refs/remotes/origin/main", ".", explain=True)
    assert seen
    assert all(env == {"GIT_NO_LAZY_FETCH": "1"} for env in seen)
    assert git_lazy_fetch.env() == {}


def test_finalize_fetches_only_the_landing_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched: list[str | None] = []

    def fake_fetch(remote: str, *, cwd: str, branch: str | None = None, **_kw: object) -> None:
        fetched.append(branch)

    monkeypatch.setattr(git_ops, "fetch", fake_fetch)
    monkeypatch.setattr(finalize_landing, "tracks_pr", lambda record, repo: False)
    repo = SimpleNamespace(remote="origin", default_branch="main", pr=SimpleNamespace(strategy="detach"))
    record = SimpleNamespace(pr=SimpleNamespace(branch="feature/x"))
    finalize_landing.fetch_landing_refs(repo, record, cwd=".")
    assert fetched == ["main", "feature/x"]
