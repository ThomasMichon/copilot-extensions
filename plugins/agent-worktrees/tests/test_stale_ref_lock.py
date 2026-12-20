"""Stale Git ref-lock handling in ``create-pr`` and ``finalize`` (#16932).

Real temporary Git repositories verify both PR lifecycle operations when
``refs/remotes/origin/<default-branch>.lock`` sits in the shared anchor's
``.git/`` directory:

- ``create-pr`` resolves against verified ``FETCH_HEAD`` (``--no-tags
  --refmap=``) instead of silently rebasing/squashing onto stale
  ``origin/<default-branch>``, and fails closed with a structured lock
  diagnostic if ``FETCH_HEAD`` cannot be verified or fetch fails for any
  other reason.
- ``finalize`` verifies merged state against verified ``FETCH_HEAD`` instead
  of crashing with an unhandled ``GitError`` traceback, and fails cleanly
  with a structured diagnostic naming the stale lock path and age when
  fallback cannot resolve.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from pr_test_helpers import _git
from pr_workflow_setup import PRWorkflowSetup

from agent_worktrees import __main__ as cli
from agent_worktrees import config as cfg
from agent_worktrees import (
    execution_spaces,
    finalize,
    finalize_landing,
    git_fetch,
    git_ops,
    pr_ops,
    tracking,
    tracking_session_registry,
    worktree_identity,
)

pytestmark = pytest.mark.usefixtures("git_only_mux")
_PRRepoFixture = tuple[cfg.Config, str, Path, Path]


def _anchor_git_common_dir(anchor: Path) -> Path:
    raw = _git("rev-parse", "--git-common-dir", cwd=anchor)
    path = Path(raw)
    return path if path.is_absolute() else (anchor / path).resolve()


def _create_stale_ref_lock(anchor: Path, remote: str, branch: str, *, age_seconds: float = 900.0) -> Path:
    common_dir = _anchor_git_common_dir(anchor)
    lock_path = common_dir / "refs" / "remotes" / remote / f"{branch}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text("", encoding="utf-8")
    stale_time = time.time() - age_seconds
    os.utime(lock_path, (stale_time, stale_time))
    return lock_path


def _push_upstream_commits(remote_dir: Path, scratch: Path, branch: str, commits: list[tuple[str, str, str]]) -> str:
    """Advance *branch* on *remote_dir* via a separate clone so anchor stays stale."""
    clone = scratch / "upstream-pusher"
    if not clone.exists():
        _git("clone", "-q", str(remote_dir), str(clone), cwd=scratch)
        _git("config", "user.name", "Upstream", cwd=clone)
        _git("config", "user.email", "upstream@example.com", cwd=clone)
    _git("checkout", "-q", branch, cwd=clone)
    for filename, content, message in commits:
        (clone / filename).write_text(content, encoding="utf-8")
        _git("add", filename, cwd=clone)
        _git("commit", "-q", "-m", message, cwd=clone)
    _git("push", "-q", "origin", branch, cwd=clone)
    return _git("rev-parse", "HEAD", cwd=clone)


def _squash_merge_remote_only(remote_dir: Path, scratch: Path, feature: str, target_branch: str) -> str:
    """Squash-merge *feature* into *target_branch* via a separate clone so anchor stays stale."""
    clone = scratch / "remote-merger"
    _git("clone", "-q", str(remote_dir), str(clone), cwd=scratch)
    _git("config", "user.name", "Merger", cwd=clone)
    _git("config", "user.email", "merger@example.com", cwd=clone)
    _git("checkout", "-q", target_branch, cwd=clone)
    _git("fetch", "-q", "origin", feature, cwd=clone)
    _git("merge", "--squash", "FETCH_HEAD", cwd=clone)
    _git("commit", "-q", "-m", f"Squash merge {feature}", cwd=clone)
    _git("push", "-q", "origin", target_branch, cwd=clone)
    return _git("rev-parse", "HEAD", cwd=clone)


class TestGitFetchRefLockHelpers:
    def test_is_ref_lock_error_classification(self) -> None:
        assert git_fetch.is_ref_lock_error(
            git_ops.GitError(
                ["git", "fetch", "origin"], 1,
                "error: cannot lock ref 'refs/remotes/origin/dev': Unable to create '/repo/.git/refs/remotes/origin/dev.lock': File exists.",
            )
        )
        assert git_fetch.is_ref_lock_error(
            git_ops.GitError(
                ["git", "fetch", "origin"], 128,
                "fatal: Unable to create '/repo/.git/packed-refs.lock': File exists.",
            )
        )
        assert not git_fetch.is_ref_lock_error(
            git_ops.GitError(
                ["git", "fetch", "origin"], 128,
                "fatal: could not read from remote repository",
            )
        )

    def test_format_lock_age_ranges(self) -> None:
        assert git_fetch.format_lock_age(-5) == "0s"
        assert git_fetch.format_lock_age(42) == "42s"
        assert git_fetch.format_lock_age(125) == "2m 5s"
        assert git_fetch.format_lock_age(7320) == "2h 2m"
        assert git_fetch.format_lock_age(90000) == "1d 1h"

    def test_inspect_ref_lock_reports_exact_path_and_age(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git("init", "-q", "-b", "dev", cwd=repo)
        lock_path = _create_stale_ref_lock(repo, "origin", "dev", age_seconds=7200)
        exc = git_ops.GitError(
            ["git", "fetch", "origin"], 1,
            f"error: cannot lock ref 'refs/remotes/origin/dev': Unable to create '{lock_path}': File exists.",
        )

        info = git_fetch.inspect_ref_lock(exc, cwd=repo, remote="origin", branch="dev")
        assert info.ref == "refs/remotes/origin/dev"
        assert info.exists is True
        assert Path(info.path).resolve() == lock_path.resolve()
        assert info.age_seconds is not None and info.age_seconds >= 7190

        diag = git_fetch.format_ref_lock_diagnostic(
            info, remote="origin", branch="dev", operation="finalize",
        )
        assert str(lock_path) in diag or lock_path.name in diag
        assert "2h" in diag
        assert "refs/remotes/origin/dev" in diag
        assert "stale .lock" in diag

    def test_inspect_ref_lock_falls_back_to_common_dir_and_rejects_traversal(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git("init", "-q", "-b", "dev", cwd=repo)
        outside = tmp_path / "outside.lock"
        outside.write_text("", encoding="utf-8")
        real_lock = _create_stale_ref_lock(repo, "origin", "dev", age_seconds=120)

        exc = git_ops.GitError(
            ["git", "fetch", "origin"], 1,
            "error: cannot lock ref '../../outside': is at 0000000",
        )
        info = git_fetch.inspect_ref_lock(exc, cwd=repo, remote="origin", branch="dev")
        assert info.exists is True
        assert Path(info.path).resolve() == real_lock.resolve()

    def test_fetch_branch_head_sha_rejects_unmatched_fetch_head(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git("init", "-q", "-b", "dev", cwd=repo)
        (repo / ".git" / "FETCH_HEAD").write_text(
            f"{'a' * 40}\t\tbranch 'other' of https://example.com/repo\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(git_fetch, "_fetch_refspecs", lambda *a, **k: None)

        with pytest.raises(git_ops.GitError, match="did not contain a unique entry"):
            git_fetch.fetch_branch_head_sha("origin", "dev", cwd=repo)


class TestCreatePRStaleRefLock:
    def test_create_pr_resolves_verified_fetch_head_when_default_branch_ref_locked(
        self, pr_repo: _PRRepoFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config, wid, wt_path, remote_dir = pr_repo
        anchor = Path(config.default_repo.anchor)
        stale_origin_sha = _git("rev-parse", "origin/master", cwd=wt_path)

        # Advance origin/master with multiple upstream commits without fetching in anchor.
        upstream_tip = _push_upstream_commits(
            remote_dir, tmp_path, "master",
            [
                ("up1.txt", "upstream 1\n", "upstream commit 1"),
                ("up2.txt", "upstream 2\n", "upstream commit 2"),
            ],
        )
        assert upstream_tip != stale_origin_sha

        lock_path = _create_stale_ref_lock(anchor, "origin", "master", age_seconds=1800)
        recorded_fresh: list[str] = []
        monkeypatch.setattr(
            tracking, "record_repo_fetch_confirmed", lambda repo: recorded_fresh.append(repo),
        )

        result = pr_ops.create_pr(wid, config, title="Add feature")

        assert result["success"] is True, result
        assert result["base_sha"] == upstream_tip
        assert result["base_sha"] != stale_origin_sha
        # Exactly one squashed commit above the real upstream tip, touching only worktree files.
        assert _git("rev-list", "--count", f"{upstream_tip}..HEAD", cwd=wt_path) == "1"
        changed = set(_git("diff", "--name-only", f"{upstream_tip}..HEAD", cwd=wt_path).splitlines())
        assert "up1.txt" not in changed
        assert "up2.txt" not in changed
        assert changed == {"a.txt", "b.txt"}
        # Shared tracking ref is still stale, so freshness ledger must NOT be marked fresh.
        assert recorded_fresh == []
        warnings = result.get("warnings") or []
        assert any(str(lock_path.name) in w and "30m" in w and "FETCH_HEAD" in w for w in warnings), warnings

    def test_create_pr_fails_closed_when_ref_locked_and_fetch_head_fallback_fails(
        self, pr_repo: _PRRepoFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config, wid, wt_path, remote_dir = pr_repo
        anchor = Path(config.default_repo.anchor)
        orig_head = _git("rev-parse", "HEAD", cwd=wt_path)
        _push_upstream_commits(
            remote_dir, tmp_path, "master",
            [("up1.txt", "upstream 1\n", "upstream commit 1")],
        )
        lock_path = _create_stale_ref_lock(anchor, "origin", "master", age_seconds=900)

        def _broken_fallback(*_a: object, **_k: object) -> str:
            raise git_ops.GitError(["git", "fetch"], 128, "fatal: FETCH_HEAD also locked")

        monkeypatch.setattr(git_fetch, "fetch_branch_head_sha", _broken_fallback)

        result = pr_ops.create_pr(wid, config, title="Add feature")

        assert result["success"] is False
        assert lock_path.name in result["error"]
        assert "15m" in result["error"]
        assert "FETCH_HEAD fallback also failed" in result["error"]
        assert result["ref_lock"]["exists"] is True
        assert result["ref_lock"]["age_seconds"] is not None
        # Local worktree branch must remain untouched (no rebase/squash onto stale ref).
        assert _git("rev-parse", "HEAD", cwd=wt_path) == orig_head

    def test_create_pr_fails_closed_on_non_lock_fetch_error(
        self, pr_repo: _PRRepoFixture, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config, wid, wt_path, _ = pr_repo
        orig_head = _git("rev-parse", "HEAD", cwd=wt_path)

        def _network_down(*_a: object, **_k: object) -> None:
            raise git_ops.GitError(["git", "fetch", "origin"], 128, "fatal: unable to access remote")

        monkeypatch.setattr(git_ops, "fetch", _network_down)

        result = pr_ops.create_pr(wid, config, title="Add feature")

        assert result["success"] is False
        assert "failed to fetch" in result["error"]
        assert "stale" in result["error"]
        assert "ref_lock" not in result
        assert _git("rev-parse", "HEAD", cwd=wt_path) == orig_head


class TestFinalizeStaleRefLock(PRWorkflowSetup):
    @pytest.fixture(autouse=True)
    def _isolate_resource_warnings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(finalize, "_warn_of_codespace_claims_for_worktree", lambda *a: None)
        monkeypatch.setattr(finalize, "_warn_of_dev_slot_claims_for_worktree", lambda *a: None)
        monkeypatch.setattr(execution_spaces, "require_record_mutation", lambda *_a, **_k: None)

    def test_finalize_verifies_merged_pr_against_fetch_head_when_default_branch_ref_locked(
        self, published_pr_repo: _PRRepoFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        config, wid, wt_path, remote_dir = published_pr_repo
        anchor = Path(config.default_repo.anchor)
        feature = "feature/add-feature-aaaa"
        _squash_merge_remote_only(remote_dir, tmp_path, feature, "master")

        rec = tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml")
        assert rec.pr is not None
        rec.pr.state = "merged"
        tracking.save_record(rec)

        lock_path = _create_stale_ref_lock(anchor, "origin", "master", age_seconds=1200)
        recorded_fresh: list[str] = []
        monkeypatch.setattr(
            tracking_session_registry, "record_repo_fetch_confirmed",
            lambda repo: recorded_fresh.append(repo),
        )
        monkeypatch.setattr(finalize, "_has_live_session", lambda _rec: True)

        ok = finalize.validate_and_finalize(wid, config)
        captured = capsys.readouterr()
        combined = captured.out + captured.err

        assert ok is True, combined
        assert tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml").status == "finalized"
        assert lock_path.name in combined
        assert "20m" in combined
        assert "FETCH_HEAD" in combined
        assert recorded_fresh == []

    def test_finalize_still_blocks_unmerged_commits_with_fetch_head_fallback(
        self, published_pr_repo: _PRRepoFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config, wid, wt_path, remote_dir = published_pr_repo
        anchor = Path(config.default_repo.anchor)
        feature = "feature/add-feature-aaaa"
        _squash_merge_remote_only(remote_dir, tmp_path, feature, "master")

        rec = tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml")
        assert rec.pr is not None
        rec.pr.state = "merged"
        tracking.save_record(rec)

        # Add a post-merge commit not on upstream.
        (wt_path / "extra.txt").write_text("unmerged follow-up\n", encoding="utf-8")
        _git("add", "extra.txt", cwd=wt_path)
        _git("commit", "-q", "-m", "unmerged follow-up", cwd=wt_path)

        _create_stale_ref_lock(anchor, "origin", "master", age_seconds=600)
        monkeypatch.setattr(finalize, "_has_live_session", lambda _rec: True)

        assert finalize.validate_and_finalize(wid, config) is False
        assert tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml").status != "finalized"
        assert (wt_path / "extra.txt").exists()

    @pytest.mark.parametrize("use_json", [False, True])
    def test_finalize_returns_structured_lock_diagnostic_without_traceback_when_fallback_fails(
        self, published_pr_repo: _PRRepoFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str], use_json: bool,
    ) -> None:
        config, wid, _wt_path, remote_dir = published_pr_repo
        anchor = Path(config.default_repo.anchor)
        _squash_merge_remote_only(remote_dir, tmp_path, "feature/add-feature-aaaa", "master")

        rec = tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml")
        assert rec.pr is not None
        rec.pr.state = "merged"
        tracking.save_record(rec)

        lock_path = _create_stale_ref_lock(anchor, "origin", "master", age_seconds=900)
        monkeypatch.setattr(
            git_fetch, "fetch_branch_head_sha",
            lambda *_a, **_k: (_ for _ in ()).throw(
                git_ops.GitError(["git", "fetch"], 128, "fatal: FETCH_HEAD unavailable")
            ),
        )
        monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: config)
        monkeypatch.setattr(worktree_identity, "_infer_worktree_id", lambda c, _cfg: c)
        monkeypatch.setattr(worktree_identity, "_resolve_worktree_id", lambda c: c)

        argv = ["finalize", wid, "--json"] if use_json else ["finalize", wid]
        rc = cli.cmd_finalize(cli.build_parser().parse_args(argv))
        captured = capfd.readouterr()
        combined = captured.out + captured.err

        assert rc == 1
        assert "Traceback" not in combined
        assert lock_path.name in combined
        assert "15m" in combined
        assert "stale .lock" in combined
        if use_json:
            payload = json.loads(captured.out)
            assert payload["success"] is False
            assert payload["worktree_id"] == wid

    def test_finalize_pr_targeting_non_default_base_resolves_locked_base_via_fetch_head(
        self, published_pr_repo: _PRRepoFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config, wid, wt_path, remote_dir = published_pr_repo
        anchor = Path(config.default_repo.anchor)
        feature = "feature/add-feature-aaaa"
        # Create a 'dev' branch on origin while configured default_branch stays 'master'.
        _git("push", "-q", "origin", "master:refs/heads/dev", cwd=anchor)
        _git("fetch", "-q", "origin", cwd=anchor)
        _squash_merge_remote_only(remote_dir, tmp_path, feature, "dev")

        rec = tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml")
        assert rec.pr is not None
        rec.pr.state = "merged"
        tracking.save_record(rec)

        _create_stale_ref_lock(anchor, "origin", "dev", age_seconds=300)
        monkeypatch.setattr(finalize_landing, "pr_base", lambda _r, repo: finalize_landing.remote_ref(repo, "dev"))
        monkeypatch.setattr(finalize, "_has_live_session", lambda _rec: True)

        assert finalize.validate_and_finalize(wid, config) is True
        assert tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml").status == "finalized"

    def test_finalize_non_lock_fetch_error_returns_false_without_traceback(
        self, published_pr_repo: _PRRepoFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        config, wid, _wt_path, _ = published_pr_repo
        rec = tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml")
        assert rec.pr is not None
        rec.pr.state = "merged"
        tracking.save_record(rec)

        monkeypatch.setattr(
            git_ops, "fetch",
            lambda *_a, **_k: (_ for _ in ()).throw(
                git_ops.GitError(["git", "fetch", "origin"], 128, "fatal: could not read from remote")
            ),
        )

        ok = finalize.validate_and_finalize(wid, config)
        captured = capsys.readouterr()
        assert ok is False
        assert "failed to fetch" in (captured.out + captured.err)
