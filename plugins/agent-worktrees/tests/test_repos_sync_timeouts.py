"""Timeout and fetch-isolation contracts of ``repos sync``.

Network fetches inherit the shared fetch transport's hard budget; local
working-tree writes (``checkout``, ``merge --ff-only``) run unbounded so they
are never killed mid-way; read-only probes keep their short bound. The bare
anchor fetch ignores configured refspecs (``--refmap=``) and never follows tags,
without editing the repository's config. Real git throughout.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import bare_anchor_sync, git_ops, repos


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, message: str, content: str) -> str:
    (repo / "README.md").write_text(content, encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _clone(upstream: Path, dest: Path) -> Path:
    subprocess.run(["git", "clone", str(upstream), str(dest)], check=True, capture_output=True)
    _git(dest, "config", "user.email", "t@example.com")
    _git(dest, "config", "user.name", "Test")
    return dest


def _make_anchor(upstream: Path, dest: Path) -> Path:
    anchor = _clone(upstream, dest)
    _git(anchor, "config", "core.bare", "true")
    return anchor


def _fetch_refspecs_config(anchor: Path) -> str:
    return _git(anchor, "config", "--get-all", "remote.origin.fetch")


@pytest.fixture
def upstream(tmp_path: Path) -> Path:
    repo = tmp_path / "upstream"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Test")
    _commit(repo, "init", "v1\n")
    return repo


def _time_out_fetches(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[tuple[str, ...], dict[str, Any]]]:
    """Make only the network fetch time out after it wrote its destination
    ref (a partial fetch); local plumbing stays real."""
    real_git = git_ops.git
    fetches: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    def fake_git(*args: str, **kwargs: Any) -> Any:
        if "fetch" in args:
            fetches.append((args, kwargs))
            destination = args[-1].split(":", 1)[1]
            real_git("update-ref", destination, "HEAD", cwd=kwargs["cwd"])
            raise subprocess.TimeoutExpired(["git", *args], kwargs["timeout"])
        return real_git(*args, **kwargs)

    monkeypatch.setattr(git_ops, "git", fake_git)
    return fetches


def test_bare_anchor_fetch_timeout_is_reported_and_leaves_no_residue(
    upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    anchor = _make_anchor(upstream, tmp_path / "anchor")
    config_before = _fetch_refspecs_config(anchor)
    fetches = _time_out_fetches(monkeypatch)

    state, detail = bare_anchor_sync.sync_bare_anchor(str(anchor), "main")

    assert state == "error" and "timed out" in detail
    assert len(fetches) == 1
    args, kwargs = fetches[0]
    assert "--no-tags" in args and "--refmap=" in args
    assert args[-1].split(":", 1)[1].startswith("refs/agent-worktrees/")
    assert (kwargs["timeout"], kwargs["soft_timeout"]) == (300.0, 30.0)
    # The scratch ref the partial fetch wrote is cleaned up.
    assert _git(anchor, "for-each-ref", "refs/agent-worktrees/") == ""
    assert _fetch_refspecs_config(anchor) == config_before

    with pytest.raises(git_ops.GitError) as raised:
        git_ops._fetch_refspecs(
            "origin", cwd=anchor, refspec=("+refs/heads/main:refs/scratch/main",), no_tags=True,
        )
    assert raised.value.returncode == 124 and "--no-tags" in raised.value.cmd


@pytest.mark.parametrize("configured", ["+refs/heads/*:refs/remotes/origin/*", "+refs/*:refs/*"])
def test_bare_anchor_diverged_sync_follows_no_tags_and_ignores_configured_refspec(
    upstream: Path, tmp_path: Path, configured: str,
) -> None:
    anchor = _make_anchor(upstream, tmp_path / "anchor")
    _git(anchor, "config", "--replace-all", "remote.origin.fetch", configured)
    tree = _git(anchor, "rev-parse", "refs/heads/main^{tree}")
    local = _git(anchor, "commit-tree", tree, "-p", "refs/heads/main", "-m", "local")
    _git(anchor, "update-ref", "refs/heads/main", local)
    _commit(upstream, "second", "v2\n")
    _git(upstream, "tag", "-a", "v2", "-m", "release")

    state, detail = bare_anchor_sync.sync_bare_anchor(str(anchor), "main")

    assert (state, detail) == ("skipped", "not fast-forwardable (diverged)")
    assert _git(anchor, "rev-parse", "refs/heads/main") == local
    assert _git(anchor, "tag", "-l") == ""
    assert _git(anchor, "for-each-ref", "refs/agent-worktrees/") == ""
    assert _fetch_refspecs_config(anchor) == configured


def test_sync_repo_bounds_only_probes_and_inherits_fetch_budget(
    upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clone = _clone(upstream, tmp_path / "clone")
    _git(clone, "checkout", "-b", "feature")
    new = _commit(upstream, "second", "v2\n")

    real_git = repos._git
    real_fetch = git_ops.fetch
    git_calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    fetch_kwargs: list[dict[str, Any]] = []

    def spy_git(path: str, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        git_calls.append((args, kwargs))
        return real_git(path, *args, **kwargs)

    def spy_fetch(remote: str, **kwargs: Any) -> None:
        fetch_kwargs.append(kwargs)
        real_fetch(remote, **kwargs)

    monkeypatch.setattr(repos, "_git", spy_git)
    monkeypatch.setattr(git_ops, "fetch", spy_fetch)
    entry = repos.RepoEntry(name="clone", default_branch="main", paths={"linux": str(clone)})

    assert repos.sync_repo(entry, "linux") == ("synced", "main")

    assert _git(clone, "rev-parse", "HEAD") == new
    assert len(fetch_kwargs) == 1 and "timeout" not in fetch_kwargs[0]
    writes = {args[0]: kwargs for args, kwargs in git_calls if args[0] in {"checkout", "merge"}}
    assert writes == {"checkout": {"timeout": None}, "merge": {"timeout": None}}
    probes = [args[0] for args, kwargs in git_calls if "timeout" not in kwargs]
    assert {"rev-parse", "status", "branch", "remote"} <= set(probes)
