"""Branch-level classification memo: idle worktrees spawn only the dirty check."""

from __future__ import annotations

import typing
from pathlib import Path

import pytest

from agent_worktrees import git_classification_memo
from agent_worktrees import git_ops as go
from agent_worktrees.git_state_types import WorktreeState, WorktreeStateInfo

_REAL_GIT = go.git


@pytest.fixture(autouse=True)
def _fresh_memo() -> typing.Iterator[None]:
    git_classification_memo.clear()
    yield
    git_classification_memo.clear()


def _git(cwd: Path, *args: str) -> None:
    result = _REAL_GIT(*args, cwd=str(cwd), check=False)
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"


def _commit(cwd: Path, name: str, message: str) -> None:
    (cwd / name).write_text(f"{name}\n", encoding="utf-8")
    _git(cwd, "add", name)
    _git(cwd, "commit", "-q", "-m", message)


@pytest.fixture
def checkout(tmp_path: Path) -> tuple[Path, Path]:
    """A linked worktree on ``worktree/x`` one commit ahead of ``origin/main``."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for setting, value in (
        ("user.email", "t@example.com"), ("user.name", "Test"), ("commit.gpgsign", "false"),
    ):
        _git(repo, "config", setting, value)
    _git(repo, "checkout", "-q", "-b", "main")
    _commit(repo, "base.txt", "Base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "worktree/x", str(worktree), "origin/main")
    _commit(worktree, "feature.txt", "Add feature")
    return repo, worktree


def _classify(
    monkeypatch: pytest.MonkeyPatch, path: Path, *, fail: str | None = None,
) -> tuple[WorktreeStateInfo, list[str]]:
    calls: list[str] = []

    def counting_git(*args: str, **options: typing.Any) -> typing.Any:
        command = args[1] if args[0] == "--no-pager" else args[0]
        calls.append(command)
        result = _REAL_GIT(*args, **options)
        if command == fail:
            result.returncode = 1
        return result

    monkeypatch.setattr(go, "git", counting_git)
    info = go._classify_git_state(
        path, "worktree/x", "origin/main", fetch=False, remote="origin",
        default_branch="main", actual_branch="worktree/x", drift=False,
    )
    monkeypatch.setattr(go, "git", _REAL_GIT)
    return info, calls


def test_unchanged_refs_reuse_branch_classification(
    monkeypatch: pytest.MonkeyPatch, checkout: tuple[Path, Path],
) -> None:
    _repo, worktree = checkout
    first, first_calls = _classify(monkeypatch, worktree)
    second, second_calls = _classify(monkeypatch, worktree)

    assert first.state == WorktreeState.WIP
    assert {"rev-list", "log", "cherry", "merge-base"} <= set(first_calls)
    assert second_calls == ["status"]
    assert second == first


@pytest.mark.parametrize("move", ["new_commit", "upstream_after_pack"])
def test_moved_ref_recomputes(
    monkeypatch: pytest.MonkeyPatch, checkout: tuple[Path, Path], move: str,
) -> None:
    repo, worktree = checkout
    if move == "upstream_after_pack":
        _git(repo, "pack-refs", "--all")
    _classify(monkeypatch, worktree)
    _unchanged, unchanged_calls = _classify(monkeypatch, worktree)
    if move == "new_commit":
        _commit(worktree, "more.txt", "More work")
    else:
        _git(repo, "update-ref", "refs/remotes/origin/main", "refs/heads/worktree/x")

    info, calls = _classify(monkeypatch, worktree)

    assert unchanged_calls == ["status"]
    assert "rev-list" in calls
    if move == "new_commit":
        assert (info.state, info.ahead) == (WorktreeState.WIP, 2)
    else:
        assert (info.state, info.ahead, info.behind) == (WorktreeState.COMPLETED, 0, 0)


def test_dirty_count_is_current_on_a_memo_hit(
    monkeypatch: pytest.MonkeyPatch, checkout: tuple[Path, Path],
) -> None:
    _repo, worktree = checkout
    (worktree / "a.txt").write_text("a\n", encoding="utf-8")
    first, _ = _classify(monkeypatch, worktree)
    (worktree / "b.txt").write_text("b\n", encoding="utf-8")
    second, calls = _classify(monkeypatch, worktree)
    (worktree / "a.txt").unlink()
    (worktree / "b.txt").unlink()
    clean, clean_calls = _classify(monkeypatch, worktree)

    assert (first.state, first.dirty) == (WorktreeState.DIRTY, 1)
    assert (second.state, second.dirty, calls) == (WorktreeState.DIRTY, 2, ["status"])
    assert (clean.state, clean.dirty) == (WorktreeState.WIP, 0)
    assert "rev-list" in clean_calls


def test_failed_probe_is_not_memoized(
    monkeypatch: pytest.MonkeyPatch, checkout: tuple[Path, Path],
) -> None:
    _repo, worktree = checkout
    degraded, _ = _classify(monkeypatch, worktree, fail="log")
    info, calls = _classify(monkeypatch, worktree)

    assert degraded.title == ""
    assert "rev-list" in calls
    assert info.title == "Add feature"


def test_ambiguous_branch_name_is_not_memoized(
    monkeypatch: pytest.MonkeyPatch, checkout: tuple[Path, Path],
) -> None:
    repo, worktree = checkout
    _git(repo, "tag", "worktree/x", "main")
    _classify(monkeypatch, worktree)
    _info, calls = _classify(monkeypatch, worktree)

    assert "rev-list" in calls


def test_failed_dirty_check_neither_reads_nor_writes_the_memo(
    monkeypatch: pytest.MonkeyPatch, checkout: tuple[Path, Path],
) -> None:
    _repo, worktree = checkout
    _classify(monkeypatch, worktree, fail="status")
    _cold, cold_calls = _classify(monkeypatch, worktree)
    _failed, failed_calls = _classify(monkeypatch, worktree, fail="status")

    assert "rev-list" in cold_calls
    assert "rev-list" in failed_calls


def test_inherited_storage_selector_disables_the_memo(
    monkeypatch: pytest.MonkeyPatch, checkout: tuple[Path, Path],
) -> None:
    _repo, worktree = checkout
    monkeypatch.setenv("GIT_REPLACE_REF_BASE", "refs/alternate-replace/")
    _classify(monkeypatch, worktree)
    _info, calls = _classify(monkeypatch, worktree)

    assert "rev-list" in calls


def test_changed_config_injection_is_part_of_the_memo_key(
    monkeypatch: pytest.MonkeyPatch, checkout: tuple[Path, Path],
) -> None:
    _repo, worktree = checkout
    _classify(monkeypatch, worktree)
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.abbrev'='12'")
    _changed, changed_calls = _classify(monkeypatch, worktree)
    _warm, warm_calls = _classify(monkeypatch, worktree)

    assert "rev-list" in changed_calls
    assert warm_calls == ["status"]


def test_attributes_change_invalidates_the_memo(
    monkeypatch: pytest.MonkeyPatch, checkout: tuple[Path, Path],
) -> None:
    repo, worktree = checkout
    _classify(monkeypatch, worktree)
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text("*.txt binary\n", encoding="utf-8")
    _changed, changed_calls = _classify(monkeypatch, worktree)
    _warm, warm_calls = _classify(monkeypatch, worktree)

    assert "cherry" in changed_calls
    assert warm_calls == ["status"]


def test_entries_expire_after_the_maximum_age(
    monkeypatch: pytest.MonkeyPatch, checkout: tuple[Path, Path],
) -> None:
    _repo, worktree = checkout
    _classify(monkeypatch, worktree)
    monkeypatch.setattr(git_classification_memo, "MAX_AGE_SECONDS", 0.0)
    _info, calls = _classify(monkeypatch, worktree)

    assert "rev-list" in calls
