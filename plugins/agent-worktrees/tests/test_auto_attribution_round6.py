"""Regression tests for legacy project-name PR bindings and stale origin/HEAD autofill."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest
from test_auto_attribution import _setup_agent_and_source_worktrees
import yaml

from agent_worktrees import auto_attribution, tracking
from agent_worktrees import config as cfg


def test_legacy_project_name_pr_binding_and_stale_origin_head_default_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    src_track_dir = cfg.tracking_dir("target-repo")
    yaml_path = src_track_dir / "bright-sprocket-3c4d.yaml"

    # 1. Write a legacy YAML record omitting per-PR `repo` so `tracking.load_record`
    #    populates `pr.repo == "target-repo"` (local project name, not `owner/name`),
    #    with a frozen opt-out (`attribution_mode: "false"`, `attribution_explicit: true`),
    #    including a subpath Gitea URL (`https://forge.example.com/sub/example/target-repo/...`).
    raw_yaml = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    raw_yaml["prs"] = [
        {
            "number": 15,
            "branch": "feat/legacy-opted-out",
            "state": "open",
            "provider": "github",
            "attribution_mode": "false",
            "attribution_explicit": True,
        },
        {
            "number": 16,
            "branch": "feat/legacy-gitea-sub",
            "url": "https://forge.example.com/sub/example/target-repo/pulls/16",
            "state": "open",
            "provider": "gitea",
            "attribution_mode": "false",
            "attribution_explicit": True,
        },
    ]
    yaml_path.write_text(yaml.safe_dump(raw_yaml, sort_keys=False), encoding="utf-8")
    loaded = tracking.load_record(yaml_path)
    assert [p.repo for p in loaded.prs] == ["target-repo", "target-repo"]

    # Sync fake_project_dir copy if present:
    for copy_y in tmp_path.rglob("bright-sprocket-3c4d.yaml"):
        if copy_y != yaml_path:
            copy_y.write_text(yaml_path.read_text(encoding="utf-8"), encoding="utf-8")

    # Even though live `target_cfg` enables `source_attribution="codename"`, both
    # `pr_number=15` and `head_branch="feat/legacy-opted-out"` honor the frozen opt-out!
    assert (
        auto_attribution.stamp_body(
            "Comment on legacy opted-out PR",
            "example/target-repo",
            pr_number=15,
            target_host="github.com",
            cwd=source_dir,
        )
        == "Comment on legacy opted-out PR"
    )
    assert (
        auto_attribution.stamp_body(
            "Branch lookup on legacy opted-out PR",
            "example/target-repo",
            head_branch="feat/legacy-opted-out",
            target_host="github.com",
            cwd=source_dir,
        )
        == "Branch lookup on legacy opted-out PR"
    )

    subpath_cfg = cfg.Config(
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
                    api_base="https://forge.example.com/sub",
                    repository="example/target-repo",
                    source_attribution="codename",
                    source_attribution_configured=True,
                ),
            )
        },
    )
    monkeypatch.setattr(cfg, "load_project_config", lambda _n=None: subpath_cfg)
    assert (
        auto_attribution.stamp_body(
            "Subpath Gitea comment",
            "example/target-repo",
            pr_number=16,
            target_host="https://forge.example.com/sub",
            cwd=source_dir,
            config=subpath_cfg,
        )
        == "Subpath Gitea comment"
    )

    # 2. Stale `origin/HEAD -> origin/main` while both `origin/main` and `origin/dev` remain
    #    valid locally: server `default_branch = "dev"` wins for both `--base` and autofill!
    target_gh_cfg = cfg.Config(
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
    monkeypatch.setattr(cfg, "load_project_config", lambda _n=None: target_gh_cfg)
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: target_gh_cfg)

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
    (source_dir / "f.txt").write_text("main-v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source_dir), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(source_dir), "commit", "-m", "Main base"], check=True)
    subprocess.run(
        ["git", "-C", str(source_dir), "update-ref", "refs/remotes/origin/main", "HEAD"],
        check=True,
    )
    # Point stale `origin/HEAD` at `origin/main`!
    subprocess.run(
        [
            "git",
            "-C",
            str(source_dir),
            "symbolic-ref",
            "refs/remotes/origin/HEAD",
            "refs/remotes/origin/main",
        ],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(source_dir), "checkout", "-b", "dev"], check=True, capture_output=True
    )
    (source_dir / "f.txt").write_text("dev-v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source_dir), "commit", "-am", "Already on dev"], check=True)
    subprocess.run(
        ["git", "-C", str(source_dir), "update-ref", "refs/remotes/origin/dev", "HEAD"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(source_dir), "checkout", "-b", "feat/stale-head-test"],
        check=True,
        capture_output=True,
    )
    (source_dir / "f.txt").write_text("feat-v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source_dir), "commit", "-am", "Feature one"], check=True)
    (source_dir / "f.txt").write_text("feat-v2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source_dir), "commit", "-am", "Feature two"], check=True)

    def _runner(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "api" and cmd[-1] == "repos/example/target-repo":
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"default_branch": "dev"}), ""
            )
        return subprocess.CompletedProcess(cmd, 1, "", "unexpected")

    rewritten, cleanups = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["pr", "create", "--fill", "--title", "Stale HEAD PR"],
        env={"GH_TOKEN": "gho_test"},
        cwd=source_dir,
        runner=_runner,
    )
    try:
        assert rewritten[rewritten.index("--base") + 1] == "dev"
        body_txt = Path(rewritten[rewritten.index("--body-file") + 1]).read_text("utf-8")
        assert "Already on dev" not in body_txt
        assert "Feature one" in body_txt and "Feature two" in body_txt
    finally:
        for p in cleanups:
            p.unlink(missing_ok=True)
