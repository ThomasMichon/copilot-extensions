"""Targeted default-branch fetch scoping and fail-closed cleanup tests (#17975)."""

from __future__ import annotations

import argparse
import json
import subprocess
import types
from pathlib import Path
from typing import Any, Literal

import pytest

from agent_worktrees import __main__ as cli
from agent_worktrees import (
    activity,
    cleanup_gc_cli,
    cleanup_reap,
    finalize as fin,
    finalize_local,
    git_ops,
    output,
    reclaim,
    resolve_system_cli,
    sessions,
    tracking,
    worktree_identity,
)
from agent_worktrees import config as cfg

S = git_ops.WorktreeState
WorktreeStatus = Literal[
    "active", "complete", "completed", "pushed", "finalizing", "finalized", "orphaned", "archived"
]


def _info(state: git_ops.WorktreeState, *, behind: int = 0) -> git_ops.WorktreeStateInfo:
    return git_ops.WorktreeStateInfo(state=state, ahead=0, behind=behind, dirty=0)


def _record_freshness_spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    recorded: list[str] = []
    monkeypatch.setattr(tracking, "record_repo_fetch_confirmed", lambda repo: recorded.append(repo))
    return recorded


class _ScopedCleanupEnv:
    """Self-contained cross-platform cleanup test fixture."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, default_branch: str = "dev") -> None:
        self.monkeypatch = monkeypatch
        self.root = tmp_path
        self.project_root = tmp_path / "project"
        self.tracking_dir = self.project_root / "worktrees"
        self.tracking_dir.mkdir(parents=True)
        self.anchor = tmp_path / "anchor"
        self.anchor.mkdir()
        self.worktree_root = tmp_path / "worktrees"
        self.worktree_root.mkdir()
        self.platform = cfg.detect_platform()
        self.machine = cfg.detect_machine()
        self.repo = cfg.RepoConfig(
            anchor=str(self.anchor),
            worktree_root=str(self.worktree_root),
            remote="origin",
            default_branch=default_branch,
        )
        self.config = cfg.Config(
            srcroot=str(tmp_path),
            machine=self.machine,
            platform=self.platform,
            repo_name="copilot-extensions",
            repos={"copilot-extensions": self.repo},
        )
        self.reaped: list[tuple[str, str]] = []

        class _Lock:
            def __init__(self, *_a: Any, **_k: Any) -> None:
                pass

            def acquire(self) -> None:
                pass

            def release(self) -> None:
                pass

        def _reap(
            rec: tracking.WorktreeRecord,
            wt_info: git_ops.WorktreeStateInfo,
            _repo: cfg.RepoConfig,
            _td: Path,
        ) -> tuple[int, list[str]]:
            self.reaped.append((rec.worktree_id, wt_info.state.value))
            return 0, []

        monkeypatch.setattr(cfg, "project_dir", lambda *_a, **_k: self.project_root)
        monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: self.config)
        monkeypatch.setattr(cfg, "tracking_dir", lambda *_a, **_k: self.tracking_dir)
        monkeypatch.setattr(cli, "_resolve_active_project", lambda *_a, **_k: ("copilot-extensions", self.anchor))
        monkeypatch.setattr(cli, "_cwd_is_inside_project", lambda *_a, **_k: True)
        monkeypatch.setattr(fin, "FinalizeLock", _Lock)
        monkeypatch.setattr(git_ops, "has_remote", lambda *_a, **_k: True)
        monkeypatch.setattr(git_ops, "fetch", lambda *_a, **_k: None)
        monkeypatch.setattr(git_ops, "prune_worktrees", lambda *_a, **_k: None)
        monkeypatch.setattr(
            git_ops,
            "classify_worktree",
            lambda *_a, **_k: _info(S.COMPLETED),
        )
        monkeypatch.setattr(
            finalize_local,
            "resolve_upstream",
            lambda *_a, **_k: (f"{self.repo.remote}/{self.repo.default_branch}", False),
        )
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda value: value)
        monkeypatch.setattr(cli, "_hosted_session_blocks_cleanup", lambda _rec: False)
        monkeypatch.setattr(
            sessions,
            "scan_sessions_fast",
            lambda _recs: sessions.SessionContext(active_sessions={}, turn_count={}),
        )
        monkeypatch.setattr(cli, "_build_active_paths", lambda *_a, **_k: set())
        monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: {})
        monkeypatch.setattr(sessions, "_mux_session_activity", lambda: {})
        monkeypatch.setattr(reclaim, "live_bridge_worktrees", lambda: set())
        monkeypatch.setattr(activity, "log_event", lambda *_a, **_k: None)
        monkeypatch.setattr(cli, "_reap_worktree", _reap)

    def seed(
        self,
        wt_id: str = "wt1",
        *,
        status: WorktreeStatus = "finalized",
        repo: str = "copilot-extensions",
    ) -> Path:
        wt_path = self.worktree_root / wt_id
        wt_path.mkdir(parents=True, exist_ok=True)
        rec = tracking.WorktreeRecord(
            worktree_id=wt_id,
            branch=f"worktree/{wt_id}",
            worktree_path=str(wt_path),
            repo=repo,
            machine=self.machine,
            platform=self.platform,
            started_at="2026-06-01T10:00:00",
            last_resumed_at="2026-06-01T10:00:00",
            resume_count=0,
            title=None,
            status=status,
            completed_at=None,
            sessions=[],
            prs=[],
            kind="session",
        )
        path = self.tracking_dir / f"{wt_id}.yaml"
        tracking.save_record(rec, path)
        return path


def test_reap_one_fetches_default_branch_and_records_freshness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    env = _ScopedCleanupEnv(monkeypatch, tmp_path, default_branch="dev")
    env.seed("wt1")

    fetch_calls: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        git_ops,
        "fetch",
        lambda remote, *, cwd, branch=None, **_k: fetch_calls.append((remote, str(cwd), branch)),
    )
    recorded = _record_freshness_spy(monkeypatch)

    result = cli.reap_one("wt1")

    assert result["ok"] is True
    assert result["removed"] is True
    assert fetch_calls == [("origin", str(env.anchor), "dev")]
    assert recorded == ["copilot-extensions"]


def test_reap_one_untargeted_fetch_skips_freshness_stamp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    env = _ScopedCleanupEnv(monkeypatch, tmp_path, default_branch="")
    env.seed("wt1")

    fetch_calls: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        git_ops,
        "fetch",
        lambda remote, *, cwd, branch=None, **_k: fetch_calls.append((remote, branch)),
    )
    recorded = _record_freshness_spy(monkeypatch)

    result = cli.reap_one("wt1")

    assert result["ok"] is True
    assert fetch_calls == [("origin", None)]
    assert recorded == []


@pytest.mark.parametrize("force", [False, True])
def test_reap_one_fetch_error_fails_closed_via_cli_json(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, force: bool,
) -> None:
    env = _ScopedCleanupEnv(monkeypatch, tmp_path, default_branch="dev")
    yaml_path = env.seed("wt1")

    def _boom(remote: str, *, cwd: str | Path, branch: str | None = None, **_k: Any) -> None:
        assert branch == "dev"
        raise git_ops.GitError(["git", "fetch", remote], 124, "fetch timed out")

    monkeypatch.setattr(git_ops, "fetch", _boom)
    recorded = _record_freshness_spy(monkeypatch)

    argv = ["cleanup", "--worktree-id", "wt1", "--json"]
    if force:
        argv.append("--force")

    with output.capture_json_output() as json_buf:
        rc = cli.main(argv)
    captured = capsys.readouterr()

    assert rc == 1
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err
    payload = json.loads(json_buf.getvalue())
    assert payload["ok"] is False
    assert payload["removed"] is False
    assert payload["skipped"] is False
    assert payload["worktree_id"] == "wt1"
    assert "git fetch failed" in payload["reason"]
    assert "fetch timed out" in payload["reason"]
    assert env.reaped == []
    assert yaml_path.is_file() and (env.worktree_root / "wt1").is_dir()
    assert recorded == []


def test_freshness_stamps_only_fetched_repo_and_supports_sole_entry_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    primary_repo = cfg.RepoConfig(
        anchor=str(tmp_path / "primary"),
        worktree_root=str(tmp_path / "wt-primary"),
        remote="origin",
        default_branch="dev",
    )
    other_repo = cfg.RepoConfig(
        anchor=str(tmp_path / "other"),
        worktree_root=str(tmp_path / "wt-other"),
        remote="origin",
        default_branch="main",
    )
    monkeypatch.setattr(git_ops, "has_remote", lambda *_a, **_k: True)
    monkeypatch.setattr(git_ops, "fetch", lambda *_a, **_k: None)

    recorded = _record_freshness_spy(monkeypatch)
    multi_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="m",
        platform=cfg.detect_platform(),
        repo_name="primary",
        repos={"primary": primary_repo, "other": other_repo},
    )
    assert cleanup_reap.fetch_cleanup_target(multi_cfg, primary_repo) is None
    assert recorded == ["primary"]

    recorded.clear()
    sole_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="m",
        platform=cfg.detect_platform(),
        repo_name="",
        repos={"sole-repo": primary_repo},
    )
    assert cleanup_reap.fetch_cleanup_target(sole_cfg, sole_cfg.default_repo) is None
    assert recorded == ["sole-repo"]


def test_cmd_cleanup_fetches_default_branch_and_fails_closed_on_error(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    env = _ScopedCleanupEnv(monkeypatch, tmp_path, default_branch="dev")
    env.seed("wt1")

    fetch_calls: list[str | None] = []
    monkeypatch.setattr(
        git_ops,
        "fetch",
        lambda remote, *, cwd, branch=None, **_k: fetch_calls.append(branch),
    )
    recorded = _record_freshness_spy(monkeypatch)

    batch_args = argparse.Namespace(
        worktree_id=None,
        clean=True,
        include_unused=False,
        include_conversations=False,
        reconcile_prs=False,
    )
    assert cleanup_gc_cli.cmd_cleanup(batch_args) == 0
    assert fetch_calls == ["dev"]
    assert recorded == ["copilot-extensions"]
    assert env.reaped == [("wt1", S.COMPLETED.value)]

    env.reaped.clear()
    recorded.clear()
    env.seed("wt2")
    monkeypatch.setattr(
        git_ops,
        "fetch",
        lambda *_a, **_k: (_ for _ in ()).throw(git_ops.GitError(["git", "fetch"], 1, "ref lock")),
    )

    rc = cleanup_gc_cli.cmd_cleanup(batch_args)
    captured = capsys.readouterr()

    assert rc == 1
    assert "git fetch failed" in (captured.out + captured.err)
    assert env.reaped == []
    assert recorded == []


def test_cmd_gc_propagates_cleanup_fetch_failure_without_running_sweeps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    env = _ScopedCleanupEnv(monkeypatch, tmp_path, default_branch="dev")
    env.seed("wt1")

    monkeypatch.setattr(
        git_ops,
        "fetch",
        lambda *_a, **_k: (_ for _ in ()).throw(git_ops.GitError(["git", "fetch"], 1, "network down")),
    )
    monkeypatch.setattr(
        cleanup_gc_cli,
        "sweep_managed_worktrees",
        lambda **_k: pytest.fail("managed sweep must not run after cleanup fetch failure"),
    )
    monkeypatch.setattr(
        cleanup_gc_cli,
        "reap_orphan_launcher_shells",
        lambda **_k: pytest.fail("shell reap must not run after cleanup fetch failure"),
    )
    monkeypatch.setattr(
        git_ops,
        "prune_worktrees",
        lambda **_k: pytest.fail("prune_worktrees must not run after cleanup fetch failure"),
    )
    from agent_worktrees import gc as gc_mod

    monkeypatch.setattr(
        gc_mod,
        "sweep_orphans",
        lambda *_a, **_k: pytest.fail("orphan sweep must not run after cleanup fetch failure"),
    )

    args = argparse.Namespace(
        dry_run=False,
        json=False,
        orphans_only=False,
        no_managed=False,
        no_reap_shells=False,
        reap_shells_grace_hours=None,
        managed_grace_hours=None,
        include_unused=False,
        include_conversations=False,
        reconcile_prs=False,
        max_age_days=7,
        lease_gc=False,
        mirror_claim_history=False,
    )
    assert cleanup_gc_cli.cmd_gc(args) == 1
    assert env.reaped == []


def test_system_cleanup_scopes_fetch_and_handles_fetch_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    env = _ScopedCleanupEnv(monkeypatch, tmp_path, default_branch="dev")
    env.seed("wt1")

    pauses: list[str] = []
    monkeypatch.setattr(resolve_system_cli, "_system_pause", lambda msg: pauses.append(msg))
    monkeypatch.setattr(resolve_system_cli, "_build_active_paths", lambda *_a, **_k: set())
    recorded = _record_freshness_spy(monkeypatch)

    monkeypatch.setattr(
        git_ops,
        "fetch",
        lambda *_a, **_k: (_ for _ in ()).throw(git_ops.GitError(["git", "fetch"], 1, "first boom")),
    )
    monkeypatch.setattr(
        resolve_system_cli,
        "pick",
        lambda *_a, **_k: pytest.fail("picker must not open when first fetch fails"),
    )
    resolve_system_cli._system_cleanup(env.config)
    assert len(pauses) == 1
    assert "git fetch failed" in pauses[0] and "first boom" in pauses[0]
    assert recorded == []

    pauses.clear()
    fetch_calls: list[str | None] = []

    def _fail_second(remote: str, *, cwd: str | Path, branch: str | None = None, **_k: Any) -> None:
        fetch_calls.append(branch)
        if len(fetch_calls) == 2:
            raise git_ops.GitError(["git", "fetch"], 1, "second boom")

    monkeypatch.setattr(git_ops, "fetch", _fail_second)
    monkeypatch.setattr(
        resolve_system_cli,
        "pick",
        lambda *_a, **_k: types.SimpleNamespace(selected=0),
    )

    resolve_system_cli._system_cleanup(env.config)
    assert fetch_calls == ["dev", "dev"]
    assert recorded == ["copilot-extensions"]
    assert pauses == ["Cleanup failed."]
    assert env.reaped == []


def test_system_update_scopes_fetch_and_records_freshness_only_on_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    env = _ScopedCleanupEnv(monkeypatch, tmp_path, default_branch="dev")
    env.seed("wt1", status="active")

    pauses: list[str] = []
    fetch_calls: list[str | None] = []
    monkeypatch.setattr(resolve_system_cli, "_system_pause", lambda msg: pauses.append(msg))
    monkeypatch.setattr(resolve_system_cli, "_build_active_paths", lambda *_a, **_k: set())
    monkeypatch.setattr(
        git_ops,
        "fetch",
        lambda remote, *, cwd, branch=None, **_k: fetch_calls.append(branch),
    )
    recorded = _record_freshness_spy(monkeypatch)

    resolve_system_cli._system_update(env.config)
    assert fetch_calls == ["dev"]
    assert recorded == ["copilot-extensions"]
    assert pauses == ["All worktrees are up to date."]

    recorded.clear()
    pauses.clear()
    monkeypatch.setattr(
        git_ops,
        "fetch",
        lambda *_a, **_k: (_ for _ in ()).throw(git_ops.GitError(["git", "fetch"], 1, "offline")),
    )
    resolve_system_cli._system_update(env.config)
    assert recorded == []
    assert pauses == ["All worktrees are up to date."]


def test_real_git_fetch_cleanup_target_fetches_only_default_branch_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """End-to-end local Git proof: only default_branch is fetched, and broken remote fails closed."""
    def _git(cwd: Path, *args: str) -> str:
        r = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
        )
        return r.stdout.strip()

    bare = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    anchor = tmp_path / "anchor"
    bare.mkdir()
    seed.mkdir()
    _git(bare, "init", "--bare", "-b", "dev")
    _git(seed, "init", "-b", "dev")
    _git(seed, "config", "user.email", "test@example.com")
    _git(seed, "config", "user.name", "Test")
    (seed / "f.txt").write_text("v1\n", encoding="utf-8")
    _git(seed, "add", "f.txt")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "remote", "add", "origin", str(bare))
    _git(seed, "push", "-u", "origin", "dev")

    _git(tmp_path, "clone", "--branch", "dev", str(bare), str(anchor))

    # Push a new commit on dev AND a brand-new unrelated remote branch.
    _git(seed, "checkout", "-b", "unrelated-branch")
    (seed / "other.txt").write_text("other\n", encoding="utf-8")
    _git(seed, "add", "other.txt")
    _git(seed, "commit", "-m", "other")
    _git(seed, "push", "origin", "unrelated-branch")
    _git(seed, "checkout", "dev")
    (seed / "f.txt").write_text("v2\n", encoding="utf-8")
    _git(seed, "add", "f.txt")
    _git(seed, "commit", "-m", "advance dev")
    _git(seed, "push", "origin", "dev")
    expected_dev_sha = _git(seed, "rev-parse", "HEAD")

    repo = cfg.RepoConfig(
        anchor=str(anchor),
        worktree_root=str(tmp_path / "wts"),
        remote="origin",
        default_branch="dev",
    )
    config = cfg.Config(
        srcroot=str(tmp_path),
        machine="m",
        platform=cfg.detect_platform(),
        repo_name="demo",
        repos={"demo": repo},
    )
    recorded = _record_freshness_spy(monkeypatch)

    assert cleanup_reap.fetch_cleanup_target(config, repo) is None
    assert _git(anchor, "rev-parse", "refs/remotes/origin/dev") == expected_dev_sha
    remote_refs = _git(anchor, "for-each-ref", "--format=%(refname)", "refs/remotes/origin").splitlines()
    assert "refs/remotes/origin/unrelated-branch" not in remote_refs
    assert recorded == ["demo"]

    # Point origin at a nonexistent path and prove real GitError fails closed without freshness.
    recorded.clear()
    _git(anchor, "remote", "set-url", "origin", str(tmp_path / "missing-remote.git"))
    err = cleanup_reap.fetch_cleanup_target(config, repo)
    assert err is not None and "git fetch failed" in err
    assert recorded == []
