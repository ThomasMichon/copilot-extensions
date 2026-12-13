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

    # Raw-destination newly generated attribution must also fail closed when cross-project
    # source config fails to load, unless an applicable frozen PR decision authorizes raw!
    raw_dest_cfg = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="control-repo",
        repos={
            "control-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "control-anchor"),
                worktree_root=str(agent_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    repository="internal/control-repo",
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            ),
            "ext-target": cfg.RepoConfig(
                anchor=str(tmp_path / "target-anchor"),
                worktree_root=str(source_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="github",
                    repository="example/target-repo",
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            ),
        },
    )
    for y in tmp_path.rglob("bright-sprocket-3c4d.yaml"):
        rec = tracking.load_record(y)
        rec.prs = []
        tracking.save_record(rec, y)
    assert (
        auto_attribution.resolve_publication_marker(
            "example/target-repo",
            visibility="internal",
            cwd=source_dir,
            config=raw_dest_cfg,
        )
        == ""
    )
    for y in tmp_path.rglob("bright-sprocket-3c4d.yaml"):
        rec = tracking.load_record(y)
        rec.prs = [
            tracking.PRRecord(
                number=77,
                repo="example/target-repo",
                branch="pr/frozen-raw",
                state="open",
                provider="github",
                attribution_mode="true",
                attribution_explicit=True,
            )
        ]
        tracking.save_record(rec, y)
    frozen_raw = auto_attribution.resolve_publication_marker(
        "example/target-repo",
        pr_number=77,
        visibility="internal",
        cwd=source_dir,
        config=raw_dest_cfg,
    )
    assert "worktree=bright-sprocket-3c4d" in frozen_raw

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
    (win_gh / "hosts.yml").write_text(
        "ghe1.win.example.com:\n    user: u1\nghe2.win.example.com:\n    user: u2\n",
        encoding="utf-8",
    )
    assert (
        gh_pr_fill.resolve_gh_default_host(
            {"APPDATA": str(win_appdata), "HOME": str(tmp_path / "empty-home")}
        )
        == "github.com"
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

    # 3. Stale `open` local PR (#10, opted-in) on reused branch `feat/current-branch` must NOT
    #    redirect selector-less `pr comment`/`pr review` away from live PR #88 or override
    #    current `source_attribution: false` on a new `gh pr create` / `POST /pulls`!
    for y in tmp_path.rglob("bright-sprocket-3c4d.yaml"):
        rec = tracking.load_record(y)
        rec.prs = [
            tracking.PRRecord(
                number=10,
                repo="example/target-repo",
                branch="feat/current-branch",
                state="open",
                provider="github",
                attribution_mode="codename",
                attribution_explicit=True,
            )
        ]
        tracking.save_record(rec, y)

    anon_cfg = cfg.Config(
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
    monkeypatch.setattr(cfg, "load_project_config", lambda _name: anon_cfg)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: anon_cfg)

    stale_comment_args, stale_comment_clean = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "comment", "--body", "Comment on #88, not stale #10"],
        env={},
        cwd=source_dir,
        runner=_mock_gh_runner,
    )
    try:
        # Must target live #88 (never stale #10!) and honor current `source_attribution: false`!
        assert stale_comment_args[2] == "88"
        stale_c_body = Path(
            stale_comment_args[stale_comment_args.index("--body-file") + 1]
        ).read_text("utf-8")
        assert "agent-worktrees:source" not in stale_c_body
    finally:
        for p in stale_comment_clean:
            p.unlink(missing_ok=True)

    # New PR creation (`gh pr create` and `gh api POST repos/.../pulls`) on a branch that
    # already has an open PR (#10, `attribution_mode='codename'`) must NOT inherit #10's frozen
    # policy over current `source_attribution: false`!
    create_second_args, create_second_clean = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "pr",
            "create",
            "--head",
            "feat/current-branch",
            "--base",
            "release",
            "--title",
            "Second PR",
            "--body",
            "Clean body",
        ],
        env={},
        cwd=source_dir,
        runner=_mock_gh_runner,
    )
    try:
        c2_body = Path(
            create_second_args[create_second_args.index("--body-file") + 1]
        ).read_text("utf-8")
        assert c2_body == "Clean body"
        assert "agent-worktrees:source" not in c2_body
    finally:
        for p in create_second_clean:
            p.unlink(missing_ok=True)

    api_create_args, api_create_clean = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "api",
            "-X",
            "POST",
            "repos/example/target-repo/pulls",
            "-f",
            "head=feat/current-branch",
            "-f",
            "base=release",
            "-f",
            "title=API Second PR",
            "-f",
            "body=API Clean body",
        ],
        env={},
        cwd=source_dir,
        runner=_mock_gh_runner,
    )
    try:
        api_f_idx = api_create_args.index("-F")
        api_body_file = Path(api_create_args[api_f_idx + 1].removeprefix("body=@"))
        assert api_body_file.read_text("utf-8") == "API Clean body"
    finally:
        for p in api_create_clean:
            p.unlink(missing_ok=True)

    # 4. Gitea subpath instances (`https://forge.example.com/old-app` vs `/new-app`) preserve
    #    full authority in PR matching and operation-attribution cache scoping!
    from agent_worktrees import operation_attribution

    for y in tmp_path.rglob("bright-sprocket-3c4d.yaml"):
        rec = tracking.load_record(y)
        rec.prs = [
            tracking.PRRecord(
                number=7,
                repo="example/target-repo",
                branch="feat/gitea-sub",
                url="https://forge.example.com/old-app/example/target-repo/pulls/7",
                state="open",
                provider="gitea",
                attribution_mode="codename",
                attribution_explicit=True,
            )
        ]
        tracking.save_record(rec, y)

    new_app_cfg = cfg.Config(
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
                    provider="gitea",
                    api_base="https://forge.example.com/new-app",
                    repository="example/target-repo",
                    source_attribution=False,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    old_app_cfg = cfg.Config(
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
                    provider="gitea",
                    api_base="https://forge.example.com/old-app",
                    repository="example/target-repo",
                    source_attribution=False,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    monkeypatch.setattr(cfg, "load_project_config", lambda _name: new_app_cfg)
    _, _, _, _, mis_pr = auto_attribution.resolve_source_and_agent_records(
        "example/target-repo",
        pr_number=7,
        target_host="https://forge.example.com/new-app",
        config=new_app_cfg,
    )
    assert mis_pr is None
    scope_old = operation_attribution.resolve_operation_endpoint_scope(
        "example/target-repo", old_app_cfg
    )
    scope_new = operation_attribution.resolve_operation_endpoint_scope(
        "example/target-repo", new_app_cfg
    )
    assert scope_old == ("gitea", "https://forge.example.com/old-app")
    assert scope_new == ("gitea", "https://forge.example.com/new-app")

    # 5. Branch selector containing `/issues/<n>` (`fix/issues/42`) resolves via `gh pr view`
    #    rather than reading PR #42; `--no-attribution` on a reused attributed PR strips prior
    #    attribution; and `gh-merge-base = dev` at `HEAD == origin/dev` keeps `--base dev`!
    monkeypatch.setattr(cfg, "load_project_config", lambda _name: target_cfg)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: target_cfg)
    seen_gh_cmds.clear()
    _br_edit_args, br_edit_clean = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "edit", "fix/issues/42", "--body", "Branch edit body"],
        env={},
        cwd=source_dir,
        runner=_mock_gh_runner,
    )
    try:
        assert any(c[1:4] == ["pr", "view", "fix/issues/42"] for c in seen_gh_cmds)
        assert not any("pulls/42" in " ".join(c) for c in seen_gh_cmds)
    finally:
        for p in br_edit_clean:
            p.unlink(missing_ok=True)

    cur_attributed = (
        "Old body\n\n<!-- agent-worktrees:source codename=bright-sprocket-3c4d -->"
    )
    san_cur, eff_fb = auto_attribution.prepare_native_metadata_current_and_fallback(
        cur_attributed,
        "Opted-out rewrite",
        "example/target-repo",
        88,
        provider_name="github",
        raw_host="github.com",
        attribution_override=False,
        config=target_cfg,
    )
    assert "agent-worktrees:source" not in san_cur and eff_fb is None

    subprocess.run(
        ["git", "-C", str(source_dir), "checkout", "-b", "feat/at-dev-tip", "origin/dev"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(source_dir), "config", "branch.feat/at-dev-tip.gh-merge-base", "dev"],
        check=True,
    )
    tip_args, tip_clean = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "create", "--fill", "--title", "At dev tip"],
        env={},
        cwd=source_dir,
        runner=_mock_gh_runner,
    )
    try:
        assert tip_args[tip_args.index("--base") + 1] == "dev"
    finally:
        for p in tip_clean:
            p.unlink(missing_ok=True)

    # 6. URL-less custom-host PR records compare `head_observed_api_base` (and do not match
    #    arbitrary hosts without endpoint evidence); `branch_only_match` wins over an older
    #    worktree's closed PR on a reused branch; and `pr_metadata.update_metadata` preserves
    #    Gitea subpath authority (`/new-app`) when recovering frozen policy!
    import dataclasses

    from agent_worktrees import pr_metadata, providers

    src_track_dir = cfg.tracking_dir("target-repo")
    active_y = src_track_dir / "bright-sprocket-3c4d.yaml"
    older_yaml = src_track_dir / "retired-hinge-9f9f.yaml"
    older_rec = dataclasses.replace(
        tracking.load_record(active_y),
        worktree_id="retired-hinge-9f9f",
        branch="worktree/retired-hinge-9f9f",
        worktree_path=str(tmp_path / "retired-wt"),
        status="finalized",
        codename="retired-hinge-9f9f",
        codename_source="built-in",
        prs=[
            tracking.PRRecord(
                number=3,
                repo="example/target-repo",
                branch="feat/reused-across-wts",
                state="closed",
                closed_at="2026-12-10T00:00:00Z",
                provider="github",
            ),
            tracking.PRRecord(
                number=4,
                repo="example/target-repo",
                branch="feat/reused-across-wts",
                state="open",
                provider="github",
            ),
        ],
    )
    tracking.save_record(older_rec, older_yaml)

    active_r = tracking.load_record(active_y)
    active_r.branch = "feat/reused-across-wts"
    active_r.prs = [
        tracking.PRRecord(
            number=50,
            repo="example/target-repo",
            branch="feat/urlless-gitea",
            url="",
            head_observed_api_base="https://old-forge.example.com",
            state="open",
            provider="gitea",
            attribution_mode="codename",
            attribution_explicit=True,
        ),
        tracking.PRRecord(
            number=51,
            repo="example/target-repo",
            branch="feat/urlless-no-ep",
            url="",
            state="open",
            provider="gitea",
            attribution_mode="codename",
            attribution_explicit=True,
        ),
        tracking.PRRecord(
            number=77,
            repo="example/target-repo",
            branch="feat/new-app-frozen",
            url="https://forge.example.com/new-app/example/target-repo/pulls/77",
            state="open",
            provider="gitea",
            attribution_mode="codename",
            attribution_explicit=True,
        ),
    ]
    tracking.save_record(active_r, active_y)

    # Active worktree on `feat/reused-across-wts` wins over `older_rec`'s stale open PR #4
    # for new creation (`include_branch_pr=False` / `gh pr create`), while explicit PR #4
    # lookup still resolves `retired-hinge-9f9f`:
    monkeypatch.setattr(cfg, "load_project_config", lambda _name: target_cfg)
    explicit_ret, _, _, _, explicit_pr4 = auto_attribution.resolve_source_and_agent_records(
        "example/target-repo",
        pr_number=4,
        target_host="github.com",
        cwd=tmp_path,
        config=target_cfg,
    )
    assert explicit_ret is not None and explicit_ret.worktree_id == "retired-hinge-9f9f"
    assert explicit_pr4 is not None and explicit_pr4.number == 4
    resolved_src, _, _, _, _ = auto_attribution.resolve_source_and_agent_records(
        "example/target-repo",
        head_branch="feat/reused-across-wts",
        target_host="github.com",
        cwd=tmp_path,
        config=target_cfg,
        include_branch_pr=False,
    )
    assert resolved_src is not None and resolved_src.worktree_id == "bright-sprocket-3c4d"
    reused_create_args, reused_create_clean = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "pr",
            "create",
            "--head",
            "feat/reused-across-wts",
            "--title",
            "Active owner PR",
            "--body",
            "Active owner body",
        ],
        env={},
        cwd=source_dir,
        runner=_mock_gh_runner,
    )
    try:
        rc_body = Path(
            reused_create_args[reused_create_args.index("--body-file") + 1]
        ).read_text("utf-8")
        assert "codename=bright-sprocket-3c4d" in rc_body
        assert "retired-hinge-9f9f" not in rc_body
    finally:
        for p in reused_create_clean:
            p.unlink(missing_ok=True)

    # 7. `gh api -F head=@head.txt` / `-F head=@-` resolves the child branch hint for PR
    #    creation from a controlling worktree (preserving stdin replay for `head=@-`), and
    #    `-F 'body=From {owner}/{repo}'` expands from `GH_REPO` context rather than endpoint!
    import io

    monkeypatch.setattr(
        cfg,
        "load_project_config",
        lambda name=None: target_cfg if name == "target-repo" else cfg.load_config(),
    )
    control_for_api = cfg.Config(
        srcroot=str(tmp_path),
        machine="test-host",
        platform="linux",
        repo_name="control-repo",
        repos={
            "control-repo": cfg.RepoConfig(
                anchor=str(tmp_path / "control-anchor"),
                worktree_root=str(_agent_dir.parent),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    repository="internal/control-repo",
                    source_attribution="codename",
                    source_attribution_configured=True,
                ),
            )
        },
    )
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: control_for_api)
    monkeypatch.setattr(
        cfg,
        "load_project_config",
        lambda name=None: target_cfg if name == "target-repo" else control_for_api,
    )
    head_file = tmp_path / "head.txt"
    head_file.write_text("feat/reused-across-wts\n", encoding="utf-8")
    fh_args, fh_clean = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "api",
            "repos/example/target-repo/pulls",
            "-F",
            f"head=@{head_file}",
            "-f",
            "base=dev",
            "-f",
            "title=File head PR",
            "-f",
            "body=File head body",
        ],
        env={},
        cwd=_agent_dir,
        runner=_mock_gh_runner,
    )
    try:
        fh_body_arg = next(t for t in fh_args if t.startswith("body=@"))
        fh_body = Path(fh_body_arg.removeprefix("body=@")).read_text("utf-8")
        assert "codename=bright-sprocket-3c4d" in fh_body
        assert "root=steady-relay-1a2b" in fh_body
    finally:
        for p in fh_clean:
            p.unlink(missing_ok=True)

    raw_stdin_bytes = b"feat/reused-across-wts\n"
    fake_stdin = io.TextIOWrapper(io.BytesIO(raw_stdin_bytes), encoding="utf-8")
    monkeypatch.setattr("sys.stdin", fake_stdin)
    stdin_h_args, stdin_h_clean = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "api",
            "repos/example/target-repo/pulls",
            "-F",
            "head=@-",
            "-f",
            "base=dev",
            "-f",
            "title=Stdin head PR",
        ],
        env={},
        cwd=_agent_dir,
        runner=_mock_gh_runner,
    )
    try:
        head_replay_arg = next(t for t in stdin_h_args if t.startswith("head=@"))
        assert head_replay_arg != "head=@-"
        assert Path(head_replay_arg.removeprefix("head=@")).read_bytes() == raw_stdin_bytes
        sh_body_arg = next(t for t in stdin_h_args if t.startswith("body=@"))
        sh_body = Path(sh_body_arg.removeprefix("body=@")).read_text("utf-8")
        assert "codename=bright-sprocket-3c4d" in sh_body
        assert "root=steady-relay-1a2b" in sh_body
    finally:
        for p in stdin_h_clean:
            p.unlink(missing_ok=True)

    cross_ph_args, cross_ph_clean = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "api",
            "repos/example/target-repo/issues",
            "-f",
            "title=Cross-repo placeholder",
            "-F",
            "body=From {owner}/{repo}",
        ],
        env={"GH_REPO": "control/source"},
        cwd=_agent_dir,
        runner=_mock_gh_runner,
    )
    try:
        cph_body_arg = next(t for t in cross_ph_args if t.startswith("body=@"))
        cph_body = Path(cph_body_arg.removeprefix("body=@")).read_text("utf-8")
        assert cph_body.startswith("From control/source\n")
        assert "From example/target-repo" not in cph_body
    finally:
        for p in cross_ph_clean:
            p.unlink(missing_ok=True)

    # URL-less Gitea PR #50 (`old-forge`) and #51 (no endpoint) do NOT match `new-app`:
    monkeypatch.setattr(cfg, "load_project_config", lambda _name: new_app_cfg)
    for num_unmatched in (50, 51):
        _, _, _, _, m_none = auto_attribution.resolve_source_and_agent_records(
            "example/target-repo",
            pr_number=num_unmatched,
            target_host="https://forge.example.com/new-app",
            config=new_app_cfg,
        )
        assert m_none is None

    # `pr_metadata.update_metadata` on `/new-app` matches PR #77's frozen `codename` policy
    # even though `new_app_cfg` now sets `source_attribution=False`:
    gitea_77_state: dict[str, object] = {
        "number": 77,
        "base": {"repo": {"full_name": "example/target-repo"}},
        "state": "open",
        "merged": False,
        "draft": False,
        "title": "Subpath PR",
        "body": "Markerless body",
    }
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_a, **_k: "gtok")
    gitea_prov = providers.get_provider("gitea")

    def _fake_gitea_curl(
        method: str,
        _url: str,
        _token: str | None,
        *,
        payload: dict[str, str] | None = None,
        **_kw: object,
    ) -> tuple[int, str]:
        if method == "PATCH" and payload is not None:
            gitea_77_state.update(payload)
        return 200, json.dumps(gitea_77_state)

    monkeypatch.setattr(gitea_prov, "_curl", _fake_gitea_curl)
    monkeypatch.setattr(providers, "get_provider", lambda _name: gitea_prov)
    meta_77 = pr_metadata.update_metadata(
        new_app_cfg, "example/target-repo", 77, body="Rewritten under new-app"
    )
    assert meta_77["ok"] is True
    assert "codename=bright-sprocket-3c4d" in str(gitea_77_state["body"])




