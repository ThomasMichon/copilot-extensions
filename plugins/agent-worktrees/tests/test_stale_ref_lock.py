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
    scratch.mkdir(parents=True, exist_ok=True)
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
    scratch.mkdir(parents=True, exist_ok=True)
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

    def test_inspect_ref_lock_ignores_stderr_lock_path_outside_common_dir(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git("init", "-q", "-b", "dev", cwd=repo)
        outside = tmp_path / "unrelated.lock"
        outside.write_text("", encoding="utf-8")

        # Without any in-repo lock, an external stderr lock path must never be reported.
        exc = git_ops.GitError(
            ["git", "fetch", "origin"], 1,
            f"error: cannot lock ref 'refs/remotes/origin/dev': Unable to create '{outside}': File exists.",
        )
        info_absent = git_fetch.inspect_ref_lock(exc, cwd=repo, remote="origin", branch="dev")
        assert info_absent.exists is False
        assert str(outside) not in info_absent.path

        # When the real in-repo lock also exists, return it instead of the unrelated external file.
        real_lock = _create_stale_ref_lock(repo, "origin", "dev", age_seconds=120)
        info_present = git_fetch.inspect_ref_lock(exc, cwd=repo, remote="origin", branch="dev")
        assert info_present.exists is True
        assert Path(info_present.path).resolve() == real_lock.resolve()

    def test_fetch_branch_head_sha_isolates_interleaved_fetch_from_other_remote(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        origin = tmp_path / "origin.git"
        other = tmp_path / "other.git"
        _git("init", "-q", "--bare", "-b", "dev", str(origin), cwd=tmp_path)
        _git("init", "-q", "--bare", "-b", "dev", str(other), cwd=tmp_path)

        anchor = tmp_path / "anchor"
        _git("clone", "-q", str(origin), str(anchor), cwd=tmp_path)
        _git("config", "user.name", "Test", cwd=anchor)
        _git("config", "user.email", "test@example.com", cwd=anchor)
        (anchor / "a.txt").write_text("v1\n", encoding="utf-8")
        _git("add", "a.txt", cwd=anchor)
        _git("commit", "-q", "-m", "init", cwd=anchor)
        _git("push", "-q", "origin", "dev", cwd=anchor)
        _git("remote", "add", "other", str(other), cwd=anchor)
        _git("push", "-q", "other", "dev", cwd=anchor)

        origin_tip = _push_upstream_commits(
            origin, tmp_path / "push-origin", "dev",
            [("origin.txt", "from origin\n", "origin update")],
        )
        other_tip = _push_upstream_commits(
            other, tmp_path / "push-other", "dev",
            [("other.txt", "from other\n", "other update")],
        )
        assert origin_tip != other_tip
        _create_stale_ref_lock(anchor, "origin", "dev", age_seconds=600)

        real_fetch_refspecs = git_fetch._fetch_refspecs

        def interleaved_fetch(remote: str, *, cwd: str | Path, refspec: tuple[str, ...], **kwargs: object) -> None:
            real_fetch_refspecs(remote, cwd=cwd, refspec=refspec, **kwargs)  # type: ignore[arg-type]
            # Simulate a concurrent fetch from a DIFFERENT remote with the same branch name
            # overwriting FETCH_HEAD immediately before our caller reads its fetched commit.
            _git("fetch", "-q", "--no-tags", "--refmap=", "other", "refs/heads/dev", cwd=Path(cwd))
            assert _git("rev-parse", "FETCH_HEAD", cwd=Path(cwd)) == other_tip

        monkeypatch.setattr(git_fetch, "_fetch_refspecs", interleaved_fetch)

        resolved = git_fetch.fetch_branch_head_sha("origin", "dev", cwd=anchor)
        assert resolved == origin_tip
        assert resolved != other_tip
        # Temporary invocation ref must be cleaned up.
        leftover = _git("for-each-ref", "refs/agent-worktrees/fetch-head/", cwd=anchor)
        assert leftover == ""

    def test_fetch_branch_head_sha_fails_closed_when_temp_ref_unresolvable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _git("init", "-q", "-b", "dev", cwd=repo)
        monkeypatch.setattr(git_fetch, "_fetch_refspecs", lambda *a, **k: None)

        with pytest.raises(git_ops.GitError, match="could not be verified locally"):
            git_fetch.fetch_branch_head_sha("origin", "dev", cwd=repo)

    def test_inspect_ref_lock_handles_git_probe_timeout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import subprocess

        def _timeout(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(["git", "rev-parse", "--git-common-dir"], 5)

        monkeypatch.setattr(git_ops, "git", _timeout)
        exc = git_ops.GitError(
            ["git", "fetch", "origin"], 1,
            "error: cannot lock ref 'refs/remotes/origin/dev': Unable to create '/repo/.git/refs/remotes/origin/dev.lock': File exists.",
        )

        info = git_fetch.inspect_ref_lock(exc, cwd=tmp_path, remote="origin", branch="dev")
        assert info.ref == "refs/remotes/origin/dev"
        assert info.exists is False
        assert info.path == ""

        monkeypatch.setattr(
            git_ops, "fetch",
            lambda *_a, **_k: (_ for _ in ()).throw(exc),
        )
        monkeypatch.setattr(
            git_fetch, "fetch_branch_head_sha",
            lambda *_a, **_k: "a" * 40,
        )
        resolved = git_fetch.fetch_upstream_or_fetch_head(
            "origin", "dev", fetch_cwd=tmp_path, upstream="origin/dev", operation="create-pr",
        )
        assert resolved.used_fetch_head is True
        assert resolved.upstream_ref == "a" * 40
        assert resolved.error == ""
        assert "refs/remotes/origin/dev" in resolved.warning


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

    def test_finalize_succeeds_on_default_branch_when_deleted_non_default_pr_base_fails_fetch(
        self, published_pr_repo: _PRRepoFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config, wid, _wt_path, remote_dir = published_pr_repo
        anchor = Path(config.default_repo.anchor)
        feature = "feature/add-feature-aaaa"
        # PR's work is on origin/master, while the provider still reports a now-deleted non-default base.
        _squash_merge_remote_only(remote_dir, tmp_path, feature, "master")

        rec = tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml")
        assert rec.pr is not None
        rec.pr.state = "merged"
        tracking.save_record(rec)

        _create_stale_ref_lock(anchor, "origin", "master", age_seconds=300)
        monkeypatch.setattr(
            finalize_landing, "pr_base",
            lambda _r, repo: finalize_landing.remote_ref(repo, "deleted-base"),
        )
        monkeypatch.setattr(finalize, "_has_live_session", lambda _rec: True)

        assert finalize.validate_and_finalize(wid, config) is True
        assert tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml").status == "finalized"

    def test_finalize_does_not_trust_stale_non_default_pr_base_when_fetch_fails(
        self, published_pr_repo: _PRRepoFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config, wid, wt_path, remote_dir = published_pr_repo
        anchor = Path(config.default_repo.anchor)
        feature = "feature/add-feature-aaaa"
        # Create a stale local tracking ref for a deleted non-default base that contains the feature,
        # while origin/master does NOT contain it and the remote base branch is gone.
        feature_sha = _git("rev-parse", feature, cwd=wt_path)
        _git("update-ref", "refs/remotes/origin/deleted-base", feature_sha, cwd=anchor)
        _push_upstream_commits(
            remote_dir, tmp_path / "advance-master", "master",
            [("unrelated.txt", "unrelated\n", "unrelated master commit")],
        )

        rec = tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml")
        assert rec.pr is not None
        rec.pr.state = "merged"
        # Add an extra commit on the worktree beyond merged head that only matches stale deleted-base.
        (wt_path / "only-stale.txt").write_text("unmerged\n", encoding="utf-8")
        _git("add", "only-stale.txt", cwd=wt_path)
        _git("commit", "-q", "-m", "only on stale ref", cwd=wt_path)
        stale_extra_sha = _git("rev-parse", "HEAD", cwd=wt_path)
        _git("update-ref", "refs/remotes/origin/deleted-base", stale_extra_sha, cwd=anchor)
        tracking.save_record(rec)

        _create_stale_ref_lock(anchor, "origin", "master", age_seconds=300)
        monkeypatch.setattr(
            finalize_landing, "pr_base",
            lambda _r, repo: finalize_landing.remote_ref(repo, "deleted-base"),
        )
        monkeypatch.setattr(finalize, "_has_live_session", lambda _rec: True)

        assert finalize.validate_and_finalize(wid, config) is False
        assert tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml").status != "finalized"

    def test_finalize_excludes_unmapped_base_when_provider_lookup_recovers_after_fetch(
        self, published_pr_repo: _PRRepoFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config, wid, wt_path, remote_dir = published_pr_repo
        anchor = Path(config.default_repo.anchor)
        _push_upstream_commits(
            remote_dir, tmp_path / "advance-master", "master",
            [("unrelated.txt", "unrelated\n", "unrelated master commit")],
        )
        rec = tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml")
        assert rec.pr is not None
        rec.pr.state = "merged"
        # Add an extra commit that exists ONLY on a stale local tracking ref for a non-default base.
        (wt_path / "recovered-stale.txt").write_text("unmerged\n", encoding="utf-8")
        _git("add", "recovered-stale.txt", cwd=wt_path)
        _git("commit", "-q", "-m", "only on stale recovered base", cwd=wt_path)
        stale_sha = _git("rev-parse", "HEAD", cwd=wt_path)
        _git("update-ref", "refs/remotes/origin/late-base", stale_sha, cwd=anchor)
        tracking.save_record(rec)

        _create_stale_ref_lock(anchor, "origin", "master", age_seconds=300)

        # Simulate pr_base failing during resolve_finalize_fetch (returns "") and later
        # succeeding during _pr_content_landed (returns refs/remotes/origin/late-base).
        calls = {"n": 0}

        def flaky_pr_base(_r: object, repo: cfg.RepoConfig) -> str:
            calls["n"] += 1
            return "" if calls["n"] == 1 else finalize_landing.remote_ref(repo, "late-base")

        monkeypatch.setattr(finalize_landing, "pr_base", flaky_pr_base)
        monkeypatch.setattr(finalize, "_has_live_session", lambda _rec: True)

        assert finalize.validate_and_finalize(wid, config) is False
        assert calls["n"] >= 2
        assert tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml").status != "finalized"

    def test_finalize_preserves_cross_base_reset_evidence_during_lock_fallback(
        self, published_pr_repo: _PRRepoFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from agent_worktrees import finalize_ref

        config, wid, wt_path, remote_dir = published_pr_repo
        anchor = Path(config.default_repo.anchor)
        feature = "feature/add-feature-aaaa"
        # Set up a second branch 'dev' on origin, record old_master_tip in origin/master's
        # reflog, then advance + rewrite origin/master so old_master_tip is NOT a current
        # tip of any remote tracking ref and is only proven via refs/remotes/origin/master's reflog.
        _git("push", "-q", "origin", "master:refs/heads/dev", cwd=anchor)
        _git("fetch", "-q", "origin", cwd=anchor)
        old_master_tip = _push_upstream_commits(
            remote_dir, tmp_path / "master-v1", "master",
            [("old_master.txt", "published then rewritten\n", "old published master tip")],
        )
        _git("fetch", "-q", "origin", cwd=anchor)
        assert _git("rev-parse", "refs/remotes/origin/master", cwd=anchor) == old_master_tip

        # Rewrite origin/master once and fetch so old_master_tip exists ONLY in origin/master's reflog.
        rewriter = tmp_path / "rewriter"
        _git("clone", "-q", str(remote_dir), str(rewriter), cwd=tmp_path)
        _git("config", "user.name", "Rewriter", cwd=rewriter)
        _git("config", "user.email", "rewriter@example.com", cwd=rewriter)
        _git("checkout", "-q", "master", cwd=rewriter)
        _git("reset", "--hard", "HEAD~1", cwd=rewriter)
        (rewriter / "rewritten1.txt").write_text("rewritten master 1\n", encoding="utf-8")
        _git("add", "rewritten1.txt", cwd=rewriter)
        _git("commit", "-q", "-m", "rewritten master history 1", cwd=rewriter)
        _git("push", "-q", "--force", "origin", "master", cwd=rewriter)
        _git("fetch", "-q", "origin", cwd=anchor)
        assert _git("rev-parse", "refs/remotes/origin/master", cwd=anchor) != old_master_tip

        # Advance origin/master once more after the stale lock will be placed.
        _squash_merge_remote_only(remote_dir, tmp_path / "merge-dev", feature, "dev")
        (rewriter / "rewritten2.txt").write_text("rewritten master 2\n", encoding="utf-8")
        _git("add", "rewritten2.txt", cwd=rewriter)
        _git("commit", "-q", "-m", "rewritten master history 2", cwd=rewriter)
        _git("push", "-q", "origin", "master", cwd=rewriter)
        latest_master_tip = _git("rev-parse", "HEAD", cwd=rewriter)

        # Recreate the worktree branch from origin/dev, then reset it to the previously published origin/master tip.
        wt_branch = f"worktree/{wid}"
        _git("checkout", "-q", "--detach", cwd=wt_path)
        _git("branch", "-D", wt_branch, cwd=wt_path)
        _git("checkout", "-q", "-b", wt_branch, "origin/dev", cwd=wt_path)
        _git("reset", "--hard", old_master_tip, cwd=wt_path)

        # Confirm the bare SHA alone loses cross-base reset evidence while symbolic_base_aliases restores it.
        assert finalize_ref.creation_point(
            wt_branch, str(wt_path), published_bases=(latest_master_tip,),
        ) != old_master_tip
        with finalize_ref.symbolic_base_aliases({"refs/remotes/origin/master": latest_master_tip}):
            assert finalize_ref.creation_point(
                wt_branch, str(wt_path), published_bases=(latest_master_tip,),
            ) == old_master_tip

        rec = tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml")
        assert rec.pr is not None
        rec.pr.state = "merged"
        tracking.save_record(rec)

        _create_stale_ref_lock(anchor, "origin", "master", age_seconds=300)
        monkeypatch.setattr(
            finalize_landing, "pr_base",
            lambda _r, repo: finalize_landing.remote_ref(repo, "dev"),
        )
        monkeypatch.setattr(finalize, "_has_live_session", lambda _rec: True)

        assert finalize.validate_and_finalize(wid, config) is True
        assert tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml").status == "finalized"

    def test_finalize_detach_mode_blocks_when_locked_feature_tracking_ref_is_stale(
        self, published_pr_repo: _PRRepoFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from dataclasses import replace

        config, wid, wt_path, remote_dir = published_pr_repo
        anchor = Path(config.default_repo.anchor)
        feature = "feature/add-feature-aaaa"
        # Configure detach strategy (PR still open; finalize allows early ok only if feature is pushed).
        repo = config.default_repo
        detach_repo = replace(repo, pr=replace(repo.pr, strategy="detach"))
        detach_config = replace(config, repos={config.repo_name: detach_repo})

        # Ensure anchor has local origin/<feature> matching the pushed feature commit.
        _git("fetch", "-q", "origin", cwd=anchor)
        local_feature_sha = _git("rev-parse", feature, cwd=wt_path)
        assert _git("rev-parse", f"origin/{feature}", cwd=anchor) == local_feature_sha

        # Force-rewrite the remote feature branch to an earlier commit (dropping local_feature_sha),
        # while locking refs/remotes/origin/<feature>.lock so local origin/<feature> remains stale.
        rewriter = tmp_path / "feature-rewriter"
        _git("clone", "-q", str(remote_dir), str(rewriter), cwd=tmp_path)
        _git("config", "user.name", "Rewriter", cwd=rewriter)
        _git("config", "user.email", "rewriter@example.com", cwd=rewriter)
        _git("checkout", "-q", "-B", feature, "origin/master", cwd=rewriter)
        _git("push", "-q", "--force", "origin", feature, cwd=rewriter)

        _create_stale_ref_lock(anchor, "origin", feature, age_seconds=300)
        monkeypatch.setattr(finalize, "_has_live_session", lambda _rec: True)

        # Must refuse finalize because the verified remote feature head no longer contains local commits.
        assert finalize.validate_and_finalize(wid, detach_config, force_open_pr=True) is False
        assert tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml").status != "finalized"

        # Once the remote feature branch actually holds the commit again, detach finalize succeeds
        # even while the stale lock still blocks refs/remotes/origin/<feature>.
        _git("push", "-q", "--force", "origin", f"{local_feature_sha}:refs/heads/{feature}", cwd=wt_path)
        assert finalize.validate_and_finalize(wid, detach_config, force_open_pr=True) is True
        assert tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml").status == "finalized"

    def test_finalize_detach_mode_blocks_post_publication_commit_on_live_worktree_branch(
        self, published_pr_repo: _PRRepoFixture, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from dataclasses import replace

        config, wid, wt_path, _remote_dir = published_pr_repo
        anchor = Path(config.default_repo.anchor)
        repo = config.default_repo
        detach_repo = replace(repo, pr=replace(repo.pr, strategy="detach"))
        detach_config = replace(config, repos={config.repo_name: detach_repo})

        # Under snapshot head_scheme, feature/<slug> stays at the last published snapshot while
        # live worktree/<id> receives a new unpushed commit.
        _git("fetch", "-q", "origin", cwd=anchor)
        (wt_path / "post_pub.txt").write_text("unpushed live commit\n", encoding="utf-8")
        _git("add", "post_pub.txt", cwd=wt_path)
        _git("commit", "-q", "-m", "post-publication commit on live worktree", cwd=wt_path)

        # Lock origin/master and force a lock error so ref-lock fallback runs in detach mode.
        _create_stale_ref_lock(anchor, "origin", "master", age_seconds=300)
        monkeypatch.setattr(
            git_ops, "fetch",
            lambda *_a, **_k: (_ for _ in ()).throw(
                git_ops.GitError(
                    ["git", "fetch", "origin"], 1,
                    f"error: cannot lock ref 'refs/remotes/origin/master': Unable to create "
                    f"'{_anchor_git_common_dir(anchor) / 'refs' / 'remotes' / 'origin' / 'master.lock'}': File exists.",
                )
            ),
        )
        monkeypatch.setattr(finalize, "_has_live_session", lambda _rec: True)

        assert finalize.validate_and_finalize(wid, detach_config, force_open_pr=True) is False
        assert tracking.load_record(cfg.tracking_dir() / f"{wid}.yaml").status != "finalized"
        assert (wt_path / "post_pub.txt").exists()
