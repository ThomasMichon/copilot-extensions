"""Strict shadow_only validation, not-attempted status, and branch-only create tests."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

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
