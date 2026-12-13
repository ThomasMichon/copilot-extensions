"""Regression coverage for source-attribution Round 9 edge cases."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from test_auto_attribution import _setup_agent_and_source_worktrees

from agent_worktrees import auto_attribution, pr_metadata, providers, repos, tracking
from agent_worktrees import config as cfg
from agent_worktrees.providers.attribution_body import published_marker


def test_round9_raw_parent_optout_unterminated_comment_typed_null_upstream_and_gitea(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir, source_dir = _setup_agent_and_source_worktrees(tmp_path, monkeypatch)
    untracked_dir = tmp_path / "untracked-r9"
    untracked_dir.mkdir()

    # 1. Raw-mode destination honors controlling parent's `pr.source_attribution: false`!
    orig_load_proj = cfg.load_project_config

    def load_proj_parent_optout(name: str) -> cfg.Config:
        loaded = orig_load_proj(name)
        if name == "control-repo":
            return cfg.Config(
                srcroot=loaded.srcroot,
                machine=loaded.machine,
                platform=loaded.platform,
                repo_name="control-repo",
                repos={
                    "control-repo": cfg.RepoConfig(
                        anchor=loaded.default_repo.anchor,
                        worktree_root=loaded.default_repo.worktree_root,
                        pr=cfg.PRConfig(
                            enabled=True,
                            provider="gitea",
                            api_base="https://git.internal.invalid",
                            repository="internal/control-repo",
                            source_attribution=False,
                            source_attribution_configured=True,
                        ),
                    )
                },
            )
        return loaded

    monkeypatch.setattr(cfg, "load_project_config", load_proj_parent_optout)
    raw_child_cfg = cfg.Config(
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
                    api_base="https://git.internal.invalid",
                    repository="example/target-repo",
                    source_attribution=True,
                    source_attribution_configured=True,
                ),
            )
        },
    )
    raw_m = auto_attribution.resolve_publication_marker(
        "example/target-repo",
        target_host="git.internal.invalid",
        cwd=source_dir,
        config=raw_child_cfg,
        visibility="internal",
    )
    assert "worktree=bright-sprocket-3c4d" in raw_m
    assert "agent_worktree=" not in raw_m
    monkeypatch.setattr(cfg, "load_project_config", orig_load_proj)

    # 2. Unterminated `<!-- agent-worktrees:source ...` raises during sanitization while
    #    preserving inline-code examples!
    for unterm in (
        "Body\n\n<!-- agent-worktrees:source worktree=priv-wt machine=priv-host",
        "Inline <!-- agent-worktrees:source worktree=priv-wt machine=priv-host",
    ):
        with pytest.raises(ValueError, match="unterminated"):
            auto_attribution.sanitize_unattributed_body(
                unterm, "other/public-repo", cwd=untracked_dir
            )
        with pytest.raises(ValueError, match="unterminated"):
            auto_attribution.stamp_body(unterm, "other/public-repo", cwd=untracked_dir)

    code_example = "Docs: `<!-- agent-worktrees:source worktree=example` is literal."
    assert (
        auto_attribution.sanitize_unattributed_body(
            code_example, "other/public-repo", cwd=untracked_dir
        )
        == code_example
    )

    # 3. Historical PR with frozen `--no-attribution` (`attribution_mode='false'`) does NOT
    #    suppress attribution on new issues or other PRs!
    src_yaml = tmp_path / "tracking" / "target-repo" / "bright-sprocket-3c4d.yaml"
    rec = tracking.load_record(src_yaml)
    rec.prs.append(
        tracking.PRRecord(
            number=999,
            state="closed",
            branch="pr/old-opted-out",
            url="https://github.com/example/target-repo/pull/999",
            provider="github",
            repo="example/target-repo",
            attribution_mode="false",
            attribution_explicit=True,
        )
    )
    tracking.save_record(rec, src_yaml)
    assert (
        auto_attribution.resolve_publication_marker(
            "example/target-repo", pr_number=999, cwd=source_dir
        )
        == ""
    )
    fresh_m = auto_attribution.resolve_publication_marker("example/target-repo", cwd=source_dir)
    assert "codename=bright-sprocket-3c4d" in fresh_m

    # 4. `gh api --field body=null` treats typed null as empty description, unlike `--raw-field`!
    orig_marker = "<!-- agent-worktrees:source codename=steady-relay-1a2b -->"

    def issue_get_runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"body": f"Old text\n\n{orig_marker}\n"}), ""
        )

    typed_null, c_tn = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["api", "-X", "PATCH", "repos/example/target-repo/issues/42", "--field", "body=null"],
        env={},
        cwd=agent_dir,
        runner=issue_get_runner,
    )
    try:
        tn_body = Path(
            typed_null[typed_null.index("-F") + 1].removeprefix("body=@")
        ).read_text("utf-8")
        assert tn_body == f"{orig_marker}\n"
    finally:
        for p in c_tn:
            p.unlink(missing_ok=True)

    raw_null, c_rn = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        ["api", "-X", "PATCH", "repos/example/target-repo/issues/42", "--raw-field", "body=null"],
        env={},
        cwd=agent_dir,
        runner=issue_get_runner,
    )
    try:
        rn_body = Path(
            raw_null[raw_null.index("-F") + 1].removeprefix("body=@")
        ).read_text("utf-8")
        assert rn_body.startswith("null\n\n") and published_marker(rn_body) == orig_marker
    finally:
        for p in c_rn:
            p.unlink(missing_ok=True)

    # 5. `--repo example/target-repo --fill` resolves base from `upstream`, not stale `origin`!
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
            "https://github.com/forker/target-repo.git",
        ],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(source_dir),
            "remote",
            "add",
            "upstream",
            "https://github.com/example/target-repo.git",
        ],
        check=True,
    )
    (source_dir / "f.txt").write_text("stale\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source_dir), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(source_dir), "commit", "-m", "Initial"], check=True)
    subprocess.run(
        ["git", "-C", str(source_dir), "update-ref", "refs/remotes/origin/main", "HEAD"],
        check=True,
    )
    (source_dir / "f.txt").write_text("upstream-tip\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(source_dir), "commit", "-am", "Already upstream commit"], check=True
    )
    subprocess.run(
        ["git", "-C", str(source_dir), "update-ref", "refs/remotes/upstream/main", "HEAD"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(source_dir), "checkout", "-b", "feat-fork"],
        check=True,
        capture_output=True,
    )
    (source_dir / "f.txt").write_text("new-fork-work\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(source_dir), "commit", "-am", "Fork contribution"], check=True
    )
    (source_dir / "f.txt").write_text("new-fork-work-2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source_dir), "commit", "-am", "Fork polish"], check=True)

    up_args, c_up = auto_attribution.prepare_gh_invocation(
        "gh",
        "example/target-repo",
        [
            "pr",
            "create",
            "--repo",
            "example/target-repo",
            "--base",
            "main",
            "--fill",
            "--title",
            "Fork PR",
        ],
        env={},
        cwd=source_dir,
    )
    try:
        up_body = Path(up_args[up_args.index("--body-file") + 1]).read_text("utf-8")
        assert "Already upstream commit" not in up_body
        assert "- Fork contribution\n- Fork polish" in up_body
    finally:
        for p in c_up:
            p.unlink(missing_ok=True)

    # 6. Gitea `update_metadata` normalizes `authority_endpoint()` URL to bare hostname and
    #    recovers the tracked Gitea PR's frozen policy!
    monkeypatch.setattr(
        repos,
        "read_registry",
        lambda *a, **k: repos.ReposRegistry(
            repos={
                "target-repo": repos.RepoEntry(
                    name="target-repo",
                    remote="https://git.internal.invalid/example/target-repo.git",
                    visibility="private",
                )
            }
        ),
    )
    rec = tracking.load_record(src_yaml)
    rec.prs.append(
        tracking.PRRecord(
            number=77,
            state="open",
            branch="pr/gitea-77",
            url="https://git.internal.invalid/example/target-repo/pulls/77",
            provider="gitea",
            repo="example/target-repo",
            attribution_mode="true",
            attribution_explicit=True,
        )
    )
    tracking.save_record(rec, src_yaml)
    gitea_state: dict[str, object] = {
        "number": 77,
        "base": {"repo": {"full_name": "example/target-repo"}},
        "state": "open",
        "merged": False,
        "draft": False,
        "title": "Gitea PR",
        "body": "",
    }
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *a, **k: "gtok")
    gitea_prov = providers.get_provider("gitea")

    def fake_curl(
        method: str,
        url: str,
        token: str | None,
        *,
        payload: dict[str, str] | None = None,
        **kw: object,
    ) -> tuple[int, str]:
        if method == "PATCH" and payload is not None:
            gitea_state.update(payload)
        return 200, json.dumps(gitea_state)

    monkeypatch.setattr(gitea_prov, "_curl", fake_curl)
    monkeypatch.setattr(providers, "get_provider", lambda _name: gitea_prov)
    gitea_res = pr_metadata.update_metadata(
        raw_child_cfg, "example/target-repo", 77, body="Markerless Gitea update"
    )
    assert gitea_res["ok"] is True
    assert "worktree=bright-sprocket-3c4d" in str(gitea_state["body"])
