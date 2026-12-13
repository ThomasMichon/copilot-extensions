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


def test_selectorless_pr_commands_and_unset_remote_head_default_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import subprocess

    _agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    # Restore codename config for `target-repo`:
    target_cfg = cfg.Config(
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
                    source_attribution="codename",
                    source_attribution_configured=True,
                ),
            )
        },
    )
    monkeypatch.setattr(cfg, "load_project_config", lambda _name: target_cfg)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: target_cfg)

    # Set up a git repo in `source_dir` with BOTH `origin/main` and `origin/dev` fetched,
    # NO `origin/HEAD`, and remote default branch `dev`!
    subprocess.run(["git", "init", "-b", "main", str(source_dir)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(source_dir), "config", "user.email", "d@e.com"], check=True)
    subprocess.run(["git", "-C", str(source_dir), "config", "user.name", "D"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(source_dir),
            "remote",
            "add",
            "origin",
            "https://github.com/example/target-repo.git",
        ],
        check=True,
    )
    (source_dir / "f.txt").write_text("main-base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source_dir), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(source_dir), "commit", "-m", "Main base"], check=True)
    subprocess.run(
        ["git", "-C", str(source_dir), "update-ref", "refs/remotes/origin/main", "HEAD"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(source_dir), "checkout", "-b", "dev"], check=True, capture_output=True
    )
    (source_dir / "f.txt").write_text("dev-only\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(source_dir), "commit", "-am", "Already on dev"], check=True
    )
    subprocess.run(
        ["git", "-C", str(source_dir), "update-ref", "refs/remotes/origin/dev", "HEAD"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(source_dir), "checkout", "-b", "feat/current-branch"],
        check=True,
        capture_output=True,
    )
    (source_dir / "f.txt").write_text("feature-work\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(source_dir), "commit", "-am", "Actual feature commit"], check=True
    )
    (source_dir / "f.txt").write_text("feature-work-2\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(source_dir), "commit", "-am", "Second feature commit"], check=True
    )

    seen_gh_cmds: list[list[str]] = []

    def _mock_gh_runner(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        seen_gh_cmds.append(list(cmd))
        # Reject any `gh pr view` that passes `--repo` without a positional selector!
        if cmd[1:3] == ["pr", "view"]:
            has_repo = "--repo" in cmd or "-R" in cmd
            # Positional selector is at cmd[3] when not starting with '-'
            has_sel = len(cmd) > 3 and not cmd[3].startswith("-")
            if has_repo and not has_sel:
                return subprocess.CompletedProcess(
                    cmd, 1, "", "argument required when using the --repo flag"
                )
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps(
                    {
                        "number": 88,
                        "body": (
                            "Existing body\n\n"
                            "<!-- agent-worktrees:source codename=bright-sprocket-3c4d -->"
                        ),
                        "url": "https://github.com/example/target-repo/pull/88",
                    }
                ),
                "",
            )
        if cmd[1] == "api" and cmd[-1] == "repos/example/target-repo":
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"default_branch": "dev"}), ""
            )
        return subprocess.CompletedProcess(cmd, 1, "", "unexpected")

    # 1. Selector-less `pr comment`, `pr review`, and `pr edit` resolve PR #88 via current
    #    branch and inject `"88"` whenever `--repo` is pinned!
    for sub in (
        ["pr", "comment", "--body", "Selector-less comment"],
        ["pr", "review", "--approve", "--body", "Selector-less review"],
        ["pr", "edit", "--body", "Rewritten description"],
    ):
        rewritten, cleanup = auto_attribution.prepare_gh_invocation(
            "gh",
            "example/target-repo",
            sub,
            env={},
            cwd=source_dir,
            runner=_mock_gh_runner,
        )
        try:
            assert "--repo" in rewritten
            # Positional PR number `"88"` is present before flags so `gh` accepts `--repo`!
            assert rewritten[2] == "88"
            body_out = Path(rewritten[rewritten.index("--body-file") + 1]).read_text("utf-8")
            assert "codename=bright-sprocket-3c4d" in body_out
        finally:
            for p in cleanup:
                p.unlink(missing_ok=True)

    # 2. Unset `origin/HEAD` with both `origin/main` and `origin/dev` fetched resolves `dev`
    #    via `gh api` and forwards `--base dev` alongside the `origin/dev..HEAD` body!
    fill_rewritten, fill_cleanup = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "create", "--fill", "--title", "Dev PR"],
        env={"GH_TOKEN": "gho_test"},
        cwd=source_dir,
        runner=_mock_gh_runner,
    )
    try:
        assert "--base" in fill_rewritten
        assert fill_rewritten[fill_rewritten.index("--base") + 1] == "dev"
        fill_body = Path(fill_rewritten[fill_rewritten.index("--body-file") + 1]).read_text(
            "utf-8"
        )
        assert "Already on dev" not in fill_body
        assert "Actual feature commit" in fill_body
        assert "codename=bright-sprocket-3c4d" in fill_body
    finally:
        for p in fill_cleanup:
            p.unlink(missing_ok=True)

