"""Strict shadow_only validation, not-attempted status, and branch-only create tests."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import config as cfg, pr_config, pr_foreign_create, pr_merge_cli, pr_ops, providers
from agent_worktrees.providers.shadow_only import (
    SHADOW_ONLY_ENV,
    SHADOW_ONLY_ERROR_CODE,
    parse_shadow_only_flag,
)


def test_parse_shadow_only_flag_and_config_reject_explicit_null() -> None:
    assert parse_shadow_only_flag(False) is False
    assert parse_shadow_only_flag(True) is True
    with pytest.raises(ValueError, match="shadow_only must be a boolean"):
        parse_shadow_only_flag(None)
    # Missing key defaults to False, explicit null raises ValueError.
    assert cfg._parse_pr({}).shadow_only is False
    with pytest.raises(ValueError, match="shadow_only must be a boolean"):
        cfg._parse_pr({"shadow_only": None})


def test_foreign_create_and_merge_cli_return_not_attempted_status_in_shadow_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    pr_policy = cfg.PRConfig(enabled=True, provider="github", repository="octo/target", shadow_only=True)
    repo_cfg = cfg.RepoConfig(
        anchor=str(tmp_path),
        worktree_root=str(tmp_path / "wt"),
        default_branch="main",
        pr=pr_policy,
    )
    app_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="host",
        platform="linux",
        repo_name="target",
        repos={"target": repo_cfg},
    )

    monkeypatch.setattr(
        pr_config,
        "resolve_repo_config_for_slug",
        lambda _cfg, _slug: pr_config.ForeignRepoResolution(repo_cfg, "target"),
    )
    monkeypatch.setattr(
        providers,
        "account_token_for_slug",
        lambda *_a, **_k: pytest.fail("shadow_only must refuse before token lookup"),
    )

    fc = pr_foreign_create.create_foreign_pr_from_branch(
        "wt-1",
        target_repo="octo/target",
        from_branch="feat/test",
        title="Test",
        config=app_cfg,
    )
    assert SHADOW_ONLY_ERROR_CODE in fc["error"]
    assert fc["status"] == "not-attempted"

    monkeypatch.setattr(pr_merge_cli, "require_claimant_worktree", lambda _cmd: ("wt-1", None))
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: app_cfg)
    monkeypatch.setattr(
        pr_config,
        "resolve_actor_pr_flow",
        lambda *_a, **_k: pytest.fail("shadow_only must refuse before resolve_actor_pr_flow"),
    )
    rc = pr_merge_cli.cmd_pr_merge_dispatch(["octo/target", "42", "--now", "--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert SHADOW_ONLY_ERROR_CODE in out["error"]
    assert out["status"] == "not-attempted"


def test_create_pr_allows_branch_only_no_open_and_auto_open_false_past_early_fence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Branch-only create-pr (--no-open or pr.auto_open: false) must not fail at early shadow fence."""
    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path / "tracking")
    wt_root = tmp_path / "wts"
    wt_root.mkdir()
    base_pr = cfg.PRConfig(enabled=True, provider="github", auto_open=True, shadow_only=True)
    repo_cfg = cfg.RepoConfig(
        anchor=str(tmp_path),
        worktree_root=str(wt_root),
        default_branch="main",
        pr=base_pr,
    )
    app_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="host",
        platform="linux",
        repo_name="app",
        repos={"app": repo_cfg},
    )

    # With open_pr=False, create_pr passes the shadow-only gate and reaches worktree path check.
    res_no_open = pr_ops.create_pr("missing-wt", app_cfg, title="Title", open_pr=False)
    assert SHADOW_ONLY_ERROR_CODE not in res_no_open.get("error", "")
    assert "Worktree path not found" in res_no_open["error"]

    # With pr.auto_open=False and open_pr=None, create_pr also passes the early shadow gate.
    auto_off_repo = replace(repo_cfg, pr=replace(base_pr, auto_open=False))
    auto_off_cfg = replace(app_cfg, repos={"app": auto_off_repo})
    res_auto_off = pr_ops.create_pr("missing-wt", auto_off_cfg, title="Title", open_pr=None)
    assert SHADOW_ONLY_ERROR_CODE not in res_auto_off.get("error", "")
    assert "Worktree path not found" in res_auto_off["error"]

    # With open_pr=True (or default auto_open=True), early shadow gate still refuses before path/push!
    res_open = pr_ops.create_pr("missing-wt", app_cfg, title="Title", open_pr=True)
    assert SHADOW_ONLY_ERROR_CODE in res_open["error"]


def test_github_ensure_fork_and_fork_preflight_block_in_shadow_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.providers.github import GitHubProvider
    from agent_worktrees.providers.shadow_only import (
        ShadowOnlyMutationBlockedError,
        pr_fork_shadow_preflight,
    )

    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    gh = GitHubProvider()
    monkeypatch.setattr(
        gh,
        "resolve_fork_owner",
        lambda *_a, **_k: pytest.fail("ensure_fork must refuse before resolve_fork_owner"),
    )
    with pytest.raises(ShadowOnlyMutationBlockedError):
        gh.ensure_fork("octo/target")

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    shadow_pr = cfg.PRConfig(enabled=True, provider="github", repository="octo/target", shadow_only=True)
    repo_cfg = cfg.RepoConfig(
        anchor=str(tmp_path), worktree_root=str(tmp_path / "wt"), default_branch="main", pr=shadow_pr,
    )
    app_cfg = cfg.Config(
        srcroot=str(tmp_path), machine="host", platform="linux", repo_name="target", repos={"target": repo_cfg},
    )
    monkeypatch.setattr(
        pr_config,
        "resolve_repo_config_for_slug",
        lambda _cfg, _slug: pr_config.ForeignRepoResolution(repo_cfg, "target"),
    )
    blocked = pr_fork_shadow_preflight(app_cfg, "octo/target", base={"success": False})
    assert blocked is not None and SHADOW_ONLY_ERROR_CODE in blocked["error"]


def test_create_pr_uses_actual_destination_repo_shadow_only_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tmp_path / "tracking")
    wt_root = tmp_path / "wts"
    wt_root.mkdir()
    live_repo = cfg.RepoConfig(
        anchor=str(tmp_path / "live"), worktree_root=str(wt_root), default_branch="main",
        pr=cfg.PRConfig(enabled=True, provider="github", auto_open=True, shadow_only=False),
    )
    shadow_repo = cfg.RepoConfig(
        anchor=str(tmp_path / "shadow"), worktree_root=str(wt_root), default_branch="main",
        pr=cfg.PRConfig(enabled=True, provider="github", auto_open=True, shadow_only=True),
    )
    live_caller_cfg = cfg.Config(
        srcroot=str(tmp_path), machine="host", platform="linux", repo_name="live",
        repos={"live": live_repo, "shadow": shadow_repo},
    )
    shadow_caller_cfg = cfg.Config(
        srcroot=str(tmp_path), machine="host", platform="linux", repo_name="shadow",
        repos={"live": live_repo, "shadow": shadow_repo},
    )

    def _resolve(_c: Any, slug: str) -> pr_config.ForeignRepoResolution:
        if slug == "octo/shadow-dest":
            return pr_config.ForeignRepoResolution(shadow_repo, "shadow")
        if slug == "octo/live-dest":
            return pr_config.ForeignRepoResolution(live_repo, "live")
        return pr_config.ForeignRepoResolution(None)

    monkeypatch.setattr(pr_config, "resolve_repo_config_for_slug", _resolve)

    # 1) Live caller targeting a shadow-only destination -> REFUSED!
    res1 = pr_ops.create_pr("missing-wt", live_caller_cfg, title="T", target_repo="octo/shadow-dest", open_pr=True)
    assert SHADOW_ONLY_ERROR_CODE in res1["error"]

    # 2) Shadow-only caller targeting a live destination -> NOT blocked by shadow-only gate!
    res2 = pr_ops.create_pr("missing-wt", shadow_caller_cfg, title="T", target_repo="octo/live-dest", open_pr=True)
    assert SHADOW_ONLY_ERROR_CODE not in res2.get("error", "")
    assert "Worktree path not found" in res2["error"]

    # 3) Caller auto_open=True + shadow-only destination with auto_open=False -> REFUSED!
    shadow_auto_off = cfg.RepoConfig(
        anchor=str(tmp_path / "shadow2"), worktree_root=str(wt_root), default_branch="main",
        pr=cfg.PRConfig(enabled=True, provider="github", auto_open=False, shadow_only=True),
    )
    monkeypatch.setattr(
        pr_config,
        "resolve_repo_config_for_slug",
        lambda _c, slug: (
            pr_config.ForeignRepoResolution(shadow_auto_off, "shadow2")
            if slug == "octo/shadow-auto-off"
            else pr_config.ForeignRepoResolution(None)
        ),
    )
    res3 = pr_ops.create_pr("missing-wt", live_caller_cfg, title="T", target_repo="octo/shadow-auto-off", open_pr=None)
    assert SHADOW_ONLY_ERROR_CODE in res3["error"]

    # 4) Terminal shadow-only tracked PR or new=True does not block a fresh live destination.
    from agent_worktrees import tracking

    merged_pr = tracking.PRRecord(number=1, repo="octo/shadow-auto-off", state="merged", provider="github")

    class _FakeRec:
        def active_pr(self) -> tracking.PRRecord:
            return merged_pr

    monkeypatch.setattr(pr_ops, "_load_record_or_none", lambda _wid: _FakeRec())
    res4 = pr_ops.create_pr("wt-hist", live_caller_cfg, title="Fresh", open_pr=True)
    assert SHADOW_ONLY_ERROR_CODE not in res4.get("error", "")
    assert "Worktree path not found" in res4["error"]

    # 5) Explicit fresh --branch different from open active PR's branch does not inherit active PR's shadow repo.
    open_shadow_pr = tracking.PRRecord(
        number=2, repo="octo/shadow-auto-off", state="open", provider="github", branch="feat/old-branch",
    )

    class _FakeOpenRec:
        def active_pr(self) -> tracking.PRRecord:
            return open_shadow_pr

    monkeypatch.setattr(pr_ops, "_load_record_or_none", lambda _wid: _FakeOpenRec())
    res5 = pr_ops.create_pr("wt-hist", live_caller_cfg, title="FreshBranch", branch="feat/brand-new", open_pr=True)
    assert SHADOW_ONLY_ERROR_CODE not in res5.get("error", "")
    assert "Worktree path not found" in res5["error"]

    # 6) Two live PRs (older shadow-only on feat/older-shadow, newer live active on feat/newer-live):
    #    explicit --branch feat/older-shadow must resolve and refuse the branch-matched shadow destination.
    older_shadow_pr = tracking.PRRecord(
        number=3, repo="octo/shadow-auto-off", state="open", provider="github", branch="feat/older-shadow",
    )
    newer_live_pr = tracking.PRRecord(
        number=4, repo="octo/live-dest", state="open", provider="github", branch="feat/newer-live",
    )

    class _FakeTwoPrRec:
        prs = [older_shadow_pr, newer_live_pr]

        def active_pr(self) -> tracking.PRRecord:
            return newer_live_pr

    monkeypatch.setattr(pr_ops, "_load_record_or_none", lambda _wid: _FakeTwoPrRec())
    res6 = pr_ops.create_pr("wt-hist", live_caller_cfg, title="ReuseOlder", branch="feat/older-shadow", open_pr=True)
    assert SHADOW_ONLY_ERROR_CODE in res6["error"]

    # 7) Direct create_pr with open_pr=False or auto_open=False and a role-enabled fork
    #    refuses before resolve_actor_pr_flow / credential lookup.
    monkeypatch.setattr(
        pr_config,
        "resolve_actor_pr_flow",
        lambda *_a, **_k: pytest.fail("shadow_only role-enabled fork must refuse before resolve_actor_pr_flow"),
    )
    role_fork_repo = cfg.RepoConfig(
        anchor=str(tmp_path / "role-fork"),
        worktree_root=str(wt_root),
        default_branch="main",
        pr=cfg.PRConfig(
            enabled=True,
            provider="github",
            auto_open=False,
            shadow_only=True,
            fork=cfg.ForkConfig(enabled=False),
            roles={"write": cfg.PRRoleOverride(fork=cfg.ForkConfig(enabled=True))},
        ),
    )
    role_fork_cfg = cfg.Config(
        srcroot=str(tmp_path), machine="host", platform="linux",
        repo_name="role-fork", repos={"role-fork": role_fork_repo},
    )
    res7a = pr_ops.create_pr("missing-wt", role_fork_cfg, title="NoOpenRoleFork", open_pr=False)
    assert SHADOW_ONLY_ERROR_CODE in res7a["error"]
    res7b = pr_ops.create_pr("missing-wt", role_fork_cfg, title="AutoOpenOffRoleFork", open_pr=None)
    assert SHADOW_ONLY_ERROR_CODE in res7b["error"]


