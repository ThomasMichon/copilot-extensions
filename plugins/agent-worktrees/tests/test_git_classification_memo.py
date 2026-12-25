"""Branch-level classification memo: idle worktrees spawn only the dirty check.

Policy cases run in-process against a hand-written repository layout and a
fake ``git``; one explicit-tier case checks the file-only key against real Git.
"""

from __future__ import annotations

import os
import subprocess
import typing
from pathlib import Path

import pytest

from agent_worktrees import git_classification_memo
from agent_worktrees import git_ops as go
from agent_worktrees.git_state_types import WorktreeState, WorktreeStateInfo

_REAL_GIT = go.git
_BASE = "1" * 40
_TIP = "2" * 40
_MOVED = "3" * 40
_BLOB = "4" * 40


@pytest.fixture(autouse=True)
def _fresh_memo(monkeypatch: pytest.MonkeyPatch) -> typing.Iterator[None]:
    # Inherited selectors (GIT_DIR, GIT_WORK_TREE, ...) must never redirect a
    # fixture, and inherited config injection must not perturb the key.
    for name in list(os.environ):
        if name.upper().startswith("GIT_"):
            monkeypatch.delenv(name)
    git_classification_memo.clear()
    yield
    git_classification_memo.clear()


def _ref(common: Path, name: str, oid: str) -> None:
    target = common / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"{oid}\n", encoding="utf-8")


@pytest.fixture
def layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    """``(common, git_dir, worktree)`` of a linked worktree on ``worktree/x``."""
    common = tmp_path / "repo.git"
    git_dir = common / "worktrees" / "x"
    git_dir.mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/worktree/x\n", encoding="utf-8")
    (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    _ref(common, "refs/heads/worktree/x", _TIP)
    _ref(common, "refs/remotes/origin/main", _BASE)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
    return common, git_dir, worktree


class _FakeGit:
    """Probe outputs for a branch one commit ahead whose file differs upstream."""

    def __init__(self) -> None:
        self.status = ""
        self.cherry = f"+ {_TIP}\n"
        self.upstream_blob = _MOVED
        self.fail: str | None = None
        self.calls: list[str] = []

    def __call__(self, *args: str, **_options: typing.Any) -> subprocess.CompletedProcess[str]:
        command = args[1] if args[0] == "--no-pager" else args[0]
        self.calls.append(command)
        stdout = {
            "status": self.status,
            "rev-list": "1\t0\n",
            "merge-base": f"{_BASE}\n",
            "log": "Add feature\n",
            "cherry": self.cherry,
            "diff": f":100644 100644 {_BASE} {_BLOB} M\0feature.txt\0",
            "ls-tree": f"100644 blob {self.upstream_blob}\tfeature.txt\0",
        }[command]
        code = 1 if command == self.fail else 0
        return subprocess.CompletedProcess(["git", *args], code, stdout, "")


def _classify(
    monkeypatch: pytest.MonkeyPatch, path: Path, fake: _FakeGit,
) -> tuple[WorktreeStateInfo, list[str]]:
    fake.calls = []
    monkeypatch.setattr(go, "git", fake)
    info = go._classify_git_state(
        path, "worktree/x", "origin/main", fetch=False, remote="origin",
        default_branch="main", actual_branch="worktree/x", drift=False,
    )
    monkeypatch.setattr(go, "git", _REAL_GIT)
    return info, fake.calls


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_unchanged_refs_reuse_branch_classification(
    monkeypatch: pytest.MonkeyPatch, layout: tuple[Path, Path, Path],
) -> None:
    _common, _git_dir, worktree = layout
    fake = _FakeGit()
    first, first_calls = _classify(monkeypatch, worktree, fake)
    second, second_calls = _classify(monkeypatch, worktree, fake)

    assert first.state == WorktreeState.WIP
    assert {"rev-list", "log", "cherry", "merge-base", "diff", "ls-tree"} <= set(first_calls)
    assert second_calls == ["status"]
    assert second == first


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize("move", ["branch", "packed_upstream", "tag_shadows_branch"])
def test_moved_or_ambiguous_ref_recomputes(
    monkeypatch: pytest.MonkeyPatch, layout: tuple[Path, Path, Path], move: str,
) -> None:
    common, _git_dir, worktree = layout
    fake = _FakeGit()
    _classify(monkeypatch, worktree, fake)
    if move == "branch":
        _ref(common, "refs/heads/worktree/x", _MOVED)
    elif move == "packed_upstream":
        (common / "refs" / "remotes" / "origin" / "main").unlink()
        (common / "packed-refs").write_text(
            f"# pack-refs with: peeled\n{_MOVED} refs/remotes/origin/main\n", encoding="utf-8",
        )
    else:
        _ref(common, "refs/tags/worktree/x", _BASE)
    _info, calls = _classify(monkeypatch, worktree, fake)

    assert "rev-list" in calls


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_packed_ref_names_are_matched_exactly(
    monkeypatch: pytest.MonkeyPatch, layout: tuple[Path, Path, Path],
) -> None:
    # Git allows Unicode whitespace in ref names; a twin must not shadow the upstream.
    common, _git_dir, worktree = layout
    (common / "refs" / "remotes" / "origin" / "main").unlink()

    def pack(upstream: str) -> None:
        (common / "packed-refs").write_text(
            f"{upstream} refs/remotes/origin/main\n{_BLOB} refs/remotes/origin/main\u00a0\n",
            encoding="utf-8",
        )

    pack(_BASE)
    fake = _FakeGit()
    _classify(monkeypatch, worktree, fake)
    pack(_MOVED)
    _info, calls = _classify(monkeypatch, worktree, fake)

    assert "rev-list" in calls


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_packed_refs_object_id_validation(tmp_path: Path) -> None:
    expected = {
        "refs/heads/sha1": "0123456789abcdef" * 2 + "01234567",
        "refs/heads/sha256\u00a0": "0123456789abcdef" * 4,
    }
    malformed = [
        *("a" * length for length in (39, 41, 63, 65)),
        "A" * 40,
        "a" * 39 + "g",
        "a" * 39 + "\uff10",
        "a" * 40 + "\t",
        "a" * 40 + "x",
        "a" * 64 + "x",
    ]
    lines = ["# pack-refs with: peeled", f"^{_BASE}"]
    lines.extend(f"{oid} {name}" for name, oid in expected.items())
    lines.extend(f"{oid} refs/heads/invalid-{index}" for index, oid in enumerate(malformed))
    (tmp_path / "packed-refs").write_text("\n".join(lines) + "\n", encoding="utf-8")

    assert git_classification_memo._packed_refs(tmp_path) == expected


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_dirty_count_is_current_on_a_memo_hit(
    monkeypatch: pytest.MonkeyPatch, layout: tuple[Path, Path, Path],
) -> None:
    _common, _git_dir, worktree = layout
    fake = _FakeGit()
    fake.status = "?? a.txt\n"
    first, _ = _classify(monkeypatch, worktree, fake)
    fake.status = "?? a.txt\n?? b.txt\n"
    second, calls = _classify(monkeypatch, worktree, fake)
    fake.status = ""
    clean, clean_calls = _classify(monkeypatch, worktree, fake)

    assert (first.state, first.dirty) == (WorktreeState.DIRTY, 1)
    assert (second.state, second.dirty, calls) == (WorktreeState.DIRTY, 2, ["status"])
    assert (clean.state, clean.dirty) == (WorktreeState.WIP, 0)
    assert "rev-list" in clean_calls


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize("failing", ["log", "status"])
def test_failed_probe_neither_reads_nor_writes_the_memo(
    monkeypatch: pytest.MonkeyPatch, layout: tuple[Path, Path, Path], failing: str,
) -> None:
    _common, _git_dir, worktree = layout
    fake = _FakeGit()
    fake.fail = failing
    _degraded, _ = _classify(monkeypatch, worktree, fake)
    fake.fail = None
    info, calls = _classify(monkeypatch, worktree, fake)
    fake.fail = failing
    _failed, failed_calls = _classify(monkeypatch, worktree, fake)

    assert "rev-list" in calls
    assert info.title == "Add feature"
    # A failed dirty check bypasses the memo; a hit never reaches ``log``.
    assert ("rev-list" in failed_calls) is (failing == "status")


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize("cherry,upstream_blob,memoized", [
    (f"- {_TIP}\n", _MOVED, False),
    (f"+ {_TIP}\n", _BLOB, True),
])
def test_only_tree_comparison_completion_is_memoized(
    monkeypatch: pytest.MonkeyPatch, layout: tuple[Path, Path, Path],
    cherry: str, upstream_blob: str, memoized: bool,
) -> None:
    _common, _git_dir, worktree = layout
    fake = _FakeGit()
    fake.cherry, fake.upstream_blob = cherry, upstream_blob
    first, _ = _classify(monkeypatch, worktree, fake)
    _second, calls = _classify(monkeypatch, worktree, fake)

    assert first.state == WorktreeState.COMPLETED
    assert (calls == ["status"]) is memoized


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize("head", [f"{_TIP}\n", "ref: refs/heads/other\n"])
def test_head_off_the_keyed_branch_is_not_memoized(
    monkeypatch: pytest.MonkeyPatch, layout: tuple[Path, Path, Path], head: str,
) -> None:
    _common, git_dir, worktree = layout
    (git_dir / "HEAD").write_text(head, encoding="utf-8")
    fake = _FakeGit()
    _classify(monkeypatch, worktree, fake)
    _info, calls = _classify(monkeypatch, worktree, fake)

    assert "rev-list" in calls


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_inherited_storage_selector_disables_the_memo(
    monkeypatch: pytest.MonkeyPatch, layout: tuple[Path, Path, Path],
) -> None:
    _common, _git_dir, worktree = layout
    monkeypatch.setenv("GIT_REPLACE_REF_BASE", "refs/alternate-replace/")
    fake = _FakeGit()
    _classify(monkeypatch, worktree, fake)
    _info, calls = _classify(monkeypatch, worktree, fake)

    assert "rev-list" in calls


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize("change", ["config_injection", "attributes_file"])
def test_changed_settings_invalidate_the_memo(
    monkeypatch: pytest.MonkeyPatch, layout: tuple[Path, Path, Path], change: str,
) -> None:
    common, _git_dir, worktree = layout
    fake = _FakeGit()
    _classify(monkeypatch, worktree, fake)
    if change == "config_injection":
        monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.abbrev'='12'")
    else:
        (common / "info").mkdir()
        (common / "info" / "attributes").write_text("*.txt binary\n", encoding="utf-8")
    _changed, changed_calls = _classify(monkeypatch, worktree, fake)
    _warm, warm_calls = _classify(monkeypatch, worktree, fake)

    assert "cherry" in changed_calls
    assert warm_calls == ["status"]


@pytest.mark.portfolio_tier("T1")
@pytest.mark.effect("filesystem")
def test_entries_expire_after_the_maximum_age(
    monkeypatch: pytest.MonkeyPatch, layout: tuple[Path, Path, Path],
) -> None:
    _common, _git_dir, worktree = layout
    fake = _FakeGit()
    _classify(monkeypatch, worktree, fake)
    monkeypatch.setattr(git_classification_memo, "MAX_AGE_SECONDS", 0.0)
    _info, calls = _classify(monkeypatch, worktree, fake)

    assert "rev-list" in calls


def _git(cwd: Path, *args: str) -> None:
    result = _REAL_GIT(*args, cwd=str(cwd), check=False)
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"


def _commit(cwd: Path, name: str) -> None:
    (cwd / name).write_text(f"{name}\n", encoding="utf-8")
    _git(cwd, "add", name)
    _git(cwd, "commit", "-q", "-m", f"Add {name}")


@pytest.mark.portfolio_tier("T3")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
def test_native_key_tracks_real_repository_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    environment = go.repository_identity_env()
    for name in set(os.environ) - set(environment):
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo, worktree = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "checkout", "-q", "-b", "main")
    _commit(repo, "base.txt")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "worktree", "add", "-q", "-b", "worktree/x", str(worktree), "origin/main")
    _commit(worktree, "feature.txt")
    calls: list[str] = []

    def counting_git(*args: str, **options: typing.Any) -> typing.Any:
        calls.append(args[1] if args[0] == "--no-pager" else args[0])
        return _REAL_GIT(*args, **options)

    def classify() -> tuple[WorktreeState, list[str]]:
        calls.clear()
        monkeypatch.setattr(go, "git", counting_git)
        info = go.classify_worktree(str(worktree), "worktree/x", default_branch="main")
        monkeypatch.setattr(go, "git", _REAL_GIT)
        return info.state, list(calls)

    cold, warm = classify(), classify()
    _commit(worktree, "more.txt")
    committed = classify()
    _git(repo, "pack-refs", "--all")
    _git(repo, "update-ref", "refs/remotes/origin/main", "refs/heads/worktree/x")
    landed = classify()
    _git(worktree, "checkout", "-q", "--detach")
    classify()
    detached = classify()

    assert cold[0] == warm[0] == committed[0] == WorktreeState.WIP
    assert "rev-list" in cold[1]
    assert warm[1] == ["rev-parse", "status"]
    assert "rev-list" in committed[1]
    assert landed[0] == WorktreeState.COMPLETED and "rev-list" in landed[1]
    assert "rev-list" in detached[1]
