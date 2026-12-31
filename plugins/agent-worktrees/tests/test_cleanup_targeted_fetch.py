"""Regression tests for targeted default-branch cleanup fetches (#17975)."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    __main__ as cli,
    cleanup_gc_cli,
    cleanup_reap,
    config as cfg,
    git_ops,
    output,
    resolve_system_cli,
    sessions,
    tracking,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_extra_remote_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, cfg.Config, Path]:
    """Create a bare origin with main + unrelated branches, a clone anchor,
    and an unused clean worktree whose tracking record lives under tmp_path."""
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))

    anchor = tmp_path / "anchor"
    _git(tmp_path, "clone", str(bare), str(anchor))
    _git(anchor, "config", "user.email", "test@example.com")
    _git(anchor, "config", "user.name", "Test")
    (anchor / "README.md").write_text("base\n", encoding="utf-8")
    _git(anchor, "add", "README.md")
    _git(anchor, "commit", "-m", "initial")
    _git(anchor, "push", "-u", "origin", "main")

    # Push two unrelated branches to origin from a separate pusher clone so
    # the anchor has NO local remote-tracking refs for them yet.
    pusher = tmp_path / "pusher"
    _git(tmp_path, "clone", str(bare), str(pusher))
    _git(pusher, "config", "user.email", "test@example.com")
    _git(pusher, "config", "user.name", "Test")
    for extra in ("other-feature-1", "other-feature-2"):
        _git(pusher, "checkout", "-b", extra, "main")
        (pusher / f"{extra}.txt").write_text(extra, encoding="utf-8")
        _git(pusher, "add", f"{extra}.txt")
        _git(pusher, "commit", "-m", extra)
        _git(pusher, "push", "origin", extra)

    # Advance origin/main from pusher so cleanup must actually fetch main.
    _git(pusher, "checkout", "main")
    (pusher / "landed.txt").write_text("landed\n", encoding="utf-8")
    _git(pusher, "add", "landed.txt")
    _git(pusher, "commit", "-m", "landed on main")
    _git(pusher, "push", "origin", "main")

    wt_root = tmp_path / "worktrees"
    wt_root.mkdir()
    wt_id = "clean-wt-1780"
    wt_path = wt_root / wt_id
    _git(anchor, "worktree", "add", "-b", f"worktree/{wt_id}", str(wt_path), "HEAD")

    project_root = tmp_path / "projects" / "demo"
    tracking_dir = project_root / "worktrees"
    tracking_dir.mkdir(parents=True)
    repo = cfg.RepoConfig(
        anchor=str(anchor),
        worktree_root=str(wt_root),
        default_branch="main",
        remote="origin",
    )
    machine = cfg.detect_machine()
    platform = cfg.detect_platform()
    config = cfg.Config(
        srcroot=str(tmp_path),
        machine=machine,
        platform=platform,
        repo_name="demo",
        repos={"demo": repo},
    )
    monkeypatch.setattr(cfg, "project_dir", lambda _p=None: project_root)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: tracking_dir)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: config)
    monkeypatch.setattr(cfg, "active_project", lambda: "demo")
    rec = tracking.create_new_record(
        wt_id,
        f"worktree/{wt_id}",
        str(wt_path),
        "demo",
        machine,
        platform,
        tracking_dir,
    )
    tracking.save_record(rec, tracking_dir / f"{wt_id}.yaml")
    return anchor, wt_path, config, tracking_dir


def test_reap_one_fetches_only_default_branch_not_unrelated_remote_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cleanup --worktree-id refreshes origin/main without fetching unrelated
    remote branches on large repositories."""
    anchor, wt_path, _config, _tracking_dir = _init_repo_with_extra_remote_branches(tmp_path, monkeypatch)
    bare = tmp_path / "origin.git"
    before_main = _git(anchor, "rev-parse", "refs/remotes/origin/main")
    remote_main = _git(bare, "--git-dir", str(bare), "rev-parse", "refs/heads/main")
    assert before_main != remote_main
    confirmed: list[str] = []

    monkeypatch.setattr(tracking, "record_repo_fetch_confirmed", confirmed.append)
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: {})
    monkeypatch.setattr(
        sessions,
        "scan_sessions_fast",
        lambda _recs: sessions.SessionContext(active_sessions={}, turn_count={}),
    )

    result = cli.reap_one("clean-wt-1780", include_unused=True)
    assert result["ok"] is True, result
    assert result["removed"] is True, result
    assert not wt_path.exists()
    assert confirmed == ["demo"]

    # origin/main actually advanced to the bare remote's new main tip, while
    # unrelated branches were NOT fetched into refs/remotes/origin/*.
    assert _git(anchor, "rev-parse", "refs/remotes/origin/main") == remote_main
    remote_refs = _git(anchor, "for-each-ref", "--format=%(refname)", "refs/remotes/origin").splitlines()
    assert "refs/remotes/origin/main" in remote_refs
    assert "refs/remotes/origin/other-feature-1" not in remote_refs
    assert "refs/remotes/origin/other-feature-2" not in remote_refs


def test_cleanup_worktree_id_json_fails_closed_cleanly_on_fetch_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A GitError (e.g. rc=124 timeout) during cleanup --worktree-id --json
    fails closed with structured JSON without deleting the worktree."""
    _anchor, wt_path, _config, _tracking_dir = _init_repo_with_extra_remote_branches(tmp_path, monkeypatch)
    confirmed: list[str] = []
    seen_branches: list[str | None] = []

    def timeout_fetch(remote: str, *, cwd: str | Path, branch: str | None = None, **_k: Any) -> None:
        seen_branches.append(branch)
        raise git_ops.GitError(
            ["git", "fetch", remote],
            124,
            f"fetch from '{remote}' timed out after 300s",
        )

    monkeypatch.setattr(git_ops, "fetch", timeout_fetch)
    monkeypatch.setattr(tracking, "record_repo_fetch_confirmed", confirmed.append)

    args = argparse.Namespace(
        worktree_id=["clean-wt-1780"],
        paired=False,
        automatic=False,
        force=False,
        include_unused=True,
        include_conversations=False,
        reconcile_prs=False,
        json=True,
    )
    with output.capture_json_output() as buf:
        rc = cleanup_gc_cli.cmd_cleanup(args)
    assert rc == 1
    payload = json.loads(buf.getvalue())
    assert payload["ok"] is False
    assert payload["removed"] is False
    assert payload["skipped"] is False
    assert "fetch from 'origin' failed:" in payload["reason"]
    assert "timed out" in payload["reason"]
    assert seen_branches == ["main"]
    assert confirmed == []
    assert wt_path.exists()


def test_batch_cleanup_and_system_menu_scope_fetch_and_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batch cmd_cleanup and resolve_system_cli both pass branch=default_branch
    and abort cleanly on GitError without removing any worktrees."""
    _anchor, wt_path, config, _tracking_dir = _init_repo_with_extra_remote_branches(tmp_path, monkeypatch)
    seen: list[tuple[str, str | None]] = []

    def failing_fetch(remote: str, *, cwd: str | Path, branch: str | None = None, **_k: Any) -> None:
        seen.append((remote, branch))
        raise git_ops.GitError(["git", "fetch", remote], 124, "fetch timed out")

    monkeypatch.setattr(git_ops, "fetch", failing_fetch)
    monkeypatch.setattr(resolve_system_cli, "_system_pause", lambda _msg: None)

    rc = cleanup_gc_cli.cmd_cleanup(argparse.Namespace(clean=True, include_unused=True))
    assert rc == 1
    assert seen == [("origin", "main")]
    assert wt_path.exists()

    assert resolve_system_cli._system_cleanup(config) is None
    assert seen == [("origin", "main"), ("origin", "main")]
    assert wt_path.exists()


def test_fetch_cleanup_upstream_supports_legacy_two_arg_stub_and_local_only_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy 2-arg git_ops.fetch stubs work without TypeError, and local-only
    repos without a remote skip fetching cleanly."""
    repo = cfg.RepoConfig(
        anchor=str(tmp_path),
        worktree_root=str(tmp_path),
        default_branch="main",
        remote="origin",
    )
    called: list[tuple[str, str | Path]] = []

    def legacy_stub(remote: str, *, cwd: str | Path) -> None:
        called.append((remote, cwd))

    monkeypatch.setattr(git_ops, "has_remote", lambda _r, cwd: True)
    monkeypatch.setattr(git_ops, "fetch", legacy_stub)
    assert cleanup_reap.fetch_cleanup_upstream(repo) is None
    assert called == [("origin", str(tmp_path))]

    called.clear()
    monkeypatch.setattr(git_ops, "has_remote", lambda _r, cwd: False)
    assert cleanup_reap.fetch_cleanup_upstream(repo) is None
    assert called == []


def test_cleanup_fetch_confirms_only_repositories_backed_by_fetched_anchor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When config defines multiple anchors, fetching the default anchor marks
    only repositories backed by that anchor fresh, leaving unfetched anchors stale."""
    anchor_a = tmp_path / "anchor-a"
    anchor_b = tmp_path / "anchor-b"
    anchor_a.mkdir()
    anchor_b.mkdir()
    repo_a = cfg.RepoConfig(
        anchor=str(anchor_a),
        worktree_root=str(tmp_path / "wt-a"),
        default_branch="main",
        remote="origin",
    )
    repo_b = cfg.RepoConfig(
        anchor=str(anchor_b),
        worktree_root=str(tmp_path / "wt-b"),
        default_branch="main",
        remote="origin",
    )
    config = cfg.Config(
        srcroot=str(tmp_path),
        machine=cfg.detect_machine(),
        platform=cfg.detect_platform(),
        repo_name="repo-a",
        repos={"repo-a": repo_a, "repo-a-alias": repo_a, "repo-b": repo_b},
    )
    confirmed: list[str] = []
    monkeypatch.setattr(git_ops, "has_remote", lambda _r, cwd: True)
    monkeypatch.setattr(git_ops, "fetch", lambda _r, **_k: None)
    monkeypatch.setattr(tracking, "record_repo_fetch_confirmed", confirmed.append)

    err = cleanup_reap.fetch_cleanup_upstream(
        repo_a,
        config=config,
        repo_names=["repo-a", "repo-a-alias", "repo-b"],
    )
    assert err is None
    assert confirmed == ["repo-a", "repo-a-alias"]
    assert "repo-b" not in confirmed

    # Single-record reap_one on a record belonging to unfetched repo-b must NOT
    # mark repo-b fresh when only repo-a's anchor was fetched.
    confirmed.clear()
    project_root = tmp_path / "projects" / "repo-a"
    tracking_dir = project_root / "worktrees"
    tracking_dir.mkdir(parents=True)
    monkeypatch.setattr(cfg, "project_dir", lambda _p=None: project_root)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: tracking_dir)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: config)
    monkeypatch.setattr(cfg, "active_project", lambda: "repo-a")
    rec_b = tracking.create_new_record(
        "wt-other-repo",
        "worktree/wt-other-repo",
        str(tmp_path / "wt-b" / "wt-other-repo"),
        "repo-b",
        config.machine,
        config.platform,
        tracking_dir,
    )
    tracking.save_record(rec_b, tracking_dir / "wt-other-repo.yaml")
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: {})
    monkeypatch.setattr(
        sessions,
        "scan_sessions_fast",
        lambda _recs: sessions.SessionContext(active_sessions={}, turn_count={}),
    )
    monkeypatch.setattr(git_ops, "is_branch_merged", lambda *_a, **_k: False)
    result = cli.reap_one("wt-other-repo")
    assert result["removed"] is False
    assert confirmed == []

