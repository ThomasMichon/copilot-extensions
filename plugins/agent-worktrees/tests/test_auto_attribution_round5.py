"""Regression coverage for source-config isolation, reused-branch PRs, and Windows APPDATA."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_auto_attribution import _setup_agent_and_source_worktrees

from agent_worktrees import auto_attribution, gh_pr_fill, tracking
from agent_worktrees import config as cfg


def test_source_config_isolation_reused_closed_branch_and_windows_appdata_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)

    # 1. Named source project whose config fails to load must NOT borrow controlling project's
    #    codename opt-in to publish a custom source codename!
    for y in tmp_path.rglob("bright-sprocket-3c4d.yaml"):
        rec = tracking.load_record(y)
        rec.codename = "private-custom-alias"
        rec.codename_source = "custom"
        tracking.save_record(rec, y)
    monkeypatch.setattr(
        cfg,
        "load_project_config",
        lambda name: (_ for _ in ()).throw(RuntimeError(f"broken config for {name}")),
    )
    controlling_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="agent-repo",
        repos={
            "agent-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "agent-anchor"),
                worktree_root=str(agent_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    repository="example/agent-repo",
                    source_attribution="codename",
                    source_attribution_configured=True,
                ),
            )
        },
    )
    stamped_cross = auto_attribution.stamp_body(
        "Cross-project note",
        "public-org/unconfigured-target",
        cwd=source_dir,
        config=controlling_cfg,
    )
    assert "private-custom-alias" not in stamped_cross

    # 2. Creating a new PR from a reused branch whose only prior PR is `closed` must NOT
    #    inherit the closed PR's frozen attribution policy over `source_attribution: false`!
    for y in tmp_path.rglob("bright-sprocket-3c4d.yaml"):
        rec = tracking.load_record(y)
        rec.codename = "bright-sprocket-3c4d"
        rec.codename_source = "built-in"
        rec.prs = [
            tracking.PRRecord(
                number=12,
                repo="example/target-repo",
                branch="pr/closed-reused",
                state="closed",
                closed_at="2026-12-12T00:00:00Z",
                provider="github",
                attribution_mode="codename",
                attribution_explicit=True,
            )
        ]
        tracking.save_record(rec, y)
    opted_out_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="target-repo",
        repos={
            "target-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "target-anchor"),
                worktree_root=str(source_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    repository="example/target-repo",
                    source_attribution=False,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    monkeypatch.setattr(cfg, "load_project_config", lambda _name: opted_out_cfg)
    new_pr_stamped = auto_attribution.stamp_body(
        "New PR on reused branch",
        "example/target-repo",
        head_branch="pr/closed-reused",
        cwd=source_dir,
        config=opted_out_cfg,
    )
    assert new_pr_stamped == "New PR on reused branch"
    assert "agent-worktrees:source" not in new_pr_stamped

    # 3. Uppercase `APPDATA` in `dict(os.environ)` resolves `%APPDATA%/GitHub CLI/hosts.yml`!
    win_appdata = tmp_path / "win-appdata"
    win_gh = win_appdata / "GitHub CLI"
    win_gh.mkdir(parents=True)
    (win_gh / "hosts.yml").write_text(
        "ghe.win.example.com:\n    oauth_token: gho_fake\n    user: dev-user\n",
        encoding="utf-8",
    )
    assert (
        gh_pr_fill.resolve_gh_default_host(
            {"APPDATA": str(win_appdata), "HOME": str(tmp_path / "empty-home")}
        )
        == "ghe.win.example.com"
    )
