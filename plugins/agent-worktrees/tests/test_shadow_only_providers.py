"""Provider-general opt-in shadow_only tests across agent-worktrees write surfaces."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    config as cfg,
)
from agent_worktrees import (
    pr_author_close,
    pr_author_feedback,
    pr_merge,
    pr_ops,
    pr_reviewer_ops,
    tracking,
)
from agent_worktrees import (
    providers as providers_pkg,
)
from agent_worktrees.providers import pr_close_exec
from agent_worktrees.providers.gitea import GiteaProvider
from agent_worktrees.providers.github import GitHubProvider
from agent_worktrees.providers.shadow_only import (
    SHADOW_ONLY_ENV,
    SHADOW_ONLY_ERROR_CODE,
    ShadowOnlyMutationBlockedError,
    is_shadow_only_enabled,
)


def _make_config(provider: str, repo: str, *, shadow_only: bool = False) -> cfg.Config:
    api_base = "https://dev.azure.com/example" if provider == "azure-devops" else (
        "https://gitea.example" if provider == "gitea" else ""
    )
    return cfg.Config(
        srcroot="/tmp",
        machine="host",
        platform="linux",
        repo_name="target",
        repos={
            "target": cfg.RepoConfig(
                anchor="/tmp/target",
                worktree_root="/tmp/target-wt",
                default_branch="main",
                pr=cfg.PRConfig(
                    enabled=True,
                    provider=provider,
                    repository=repo,
                    api_base=api_base,
                    shadow_only=shadow_only,
                ),
            ),
        },
    )


def test_pr_config_shadow_only_defaults_false_and_validates_boolean() -> None:
    assert cfg.PRConfig().shadow_only is False
    assert cfg._parse_pr({"provider": "github"}).shadow_only is False
    assert cfg._parse_pr({"provider": "github", "shadow_only": True}).shadow_only is True
    assert cfg._parse_pr({"provider": "github", "shadow_only": False}).shadow_only is False
    assert cfg._parse_pr({"provider": "github", "shadow_only": None}).shadow_only is False
    with pytest.raises(ValueError, match="pr.shadow_only must be a boolean"):
        cfg._parse_pr({"provider": "github", "shadow_only": "true"})
    with pytest.raises(ValueError, match="pr.shadow_only must be a boolean"):
        cfg.PRConfig(shadow_only=1)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("provider_name", "repo"),
    [
        ("github", "octo/demo"),
        ("gitea", "org/app"),
        ("azure-devops", "Proj/App"),
    ],
)
@pytest.mark.parametrize("mode", ["env", "config"])
def test_pr_author_close_and_close_exec_block_all_providers_in_shadow_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
    repo: str,
    mode: str,
) -> None:
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    config = _make_config(provider_name, repo, shadow_only=(mode == "config"))
    head_sha = "a" * 40
    op_id = f"op-shadow-{provider_name}-{mode}"

    def forbidden(*_a: Any, **_k: Any) -> Any:
        pytest.fail("shadow_only must block pr_author_close before auth or network IO")

    monkeypatch.setattr(providers_pkg, "account_token_for_slug", forbidden)
    res = pr_author_close.close_pull_request(
        config,
        repo,
        12,
        expected_head=head_sha,
        operation_id=op_id,
        confirm=True,
        comment="Closing",
        state_dir=tmp_path,
    )
    assert res["ok"] is False
    assert res["provider"] == provider_name
    assert res["reason"] == "preflight-refused"
    assert SHADOW_ONLY_ERROR_CODE in res["error"]
    assert list(tmp_path.iterdir()) == []

    if provider_name == "github":
        direct = pr_close_exec.close_github(
            GitHubProvider(), repo, 12,
            expected_head=head_sha, operation_id=op_id,
            state_dir=tmp_path, shadow_only=(mode == "config"),
        )
    elif provider_name == "gitea":
        direct = pr_close_exec.close_gitea(
            GiteaProvider(), repo, 12,
            expected_head=head_sha, operation_id=op_id,
            api_base="https://gitea.example",
            state_dir=tmp_path, shadow_only=(mode == "config"),
        )
    else:
        from agent_worktrees.providers.azure_devops import AzureDevOpsProvider
        direct = pr_close_exec.close_azure_devops(
            AzureDevOpsProvider(), repo, 12,
            expected_head=head_sha, operation_id=op_id,
            api_base="https://dev.azure.com/example",
            state_dir=tmp_path, shadow_only=(mode == "config"),
        )
    assert direct["ok"] is False
    assert direct["reason"] == "preflight-refused"
    assert SHADOW_ONLY_ERROR_CODE in direct["error"]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(("provider_name", "repo"), [("github", "octo/demo"), ("gitea", "org/app")])
@pytest.mark.parametrize("mode", ["env", "config"])
def test_pr_author_feedback_blocks_github_and_gitea_in_shadow_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
    repo: str,
    mode: str,
) -> None:
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    config = _make_config(provider_name, repo, shadow_only=(mode == "config"))
    head_sha = "b" * 40

    def forbidden(*_a: Any, **_k: Any) -> Any:
        pytest.fail("shadow_only must block pr_author_feedback before auth or network IO")

    monkeypatch.setattr(providers_pkg, "account_token_for_slug", forbidden)
    c_res = pr_author_feedback.post_comment(
        config, repo, 9, expected_head=head_sha, operation_id="op-c1",
        body="hello", state_dir=tmp_path,
    )
    assert c_res["ok"] is False
    assert c_res["reason"] == "preflight-refused"
    assert SHADOW_ONLY_ERROR_CODE in c_res["error"]

    r_res = pr_author_feedback.submit_review(
        config, repo, 9, expected_head=head_sha, operation_id="op-r1",
        event="APPROVED", body="lgtm", state_dir=tmp_path,
    )
    assert r_res["ok"] is False
    assert r_res["reason"] == "preflight-refused"
    assert SHADOW_ONLY_ERROR_CODE in r_res["error"]


def test_pr_reviewer_ops_per_repo_shadow_only_and_expected_head_preserved(
    pr_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    assert is_shadow_only_enabled() is False

    config, wid, _wt, _ = pr_repo
    repo_key = next(iter(config.repos))

    # 1. Per-repo pr.shadow_only=True blocks GitHub comment & review before auth/reconcile.
    gh_shadow_pr = replace(config.default_repo.pr, provider="github", api_base="", shadow_only=True)
    gh_shadow_cfg = replace(config, repos={**config.repos, repo_key: replace(config.default_repo, pr=gh_shadow_pr)})
    pr_ops.set_pr(wid, number=55, state="open", provider="github")
    rec = pr_ops._load_record_or_none(wid)
    assert rec is not None
    active = rec.active_pr()
    assert active is not None
    active.repo = "octo/demo"
    tracking.save_record(rec, cfg.tracking_dir() / f"{wid}.yaml")

    def forbidden(*_a: Any, **_k: Any) -> Any:
        pytest.fail("per-repo pr.shadow_only=True must block before auth or provider calls")

    monkeypatch.setattr(providers_pkg, "get_provider", forbidden)
    monkeypatch.setattr(providers_pkg, "account_token_for_slug", forbidden)

    c_res = pr_reviewer_ops.pr_comment(wid, "shadow note", config=gh_shadow_cfg)
    assert SHADOW_ONLY_ERROR_CODE in c_res.get("error", "")
    assert "github" in c_res.get("error", "")

    r_res = pr_reviewer_ops.pr_review(wid, event="APPROVED", body="lgtm", config=gh_shadow_cfg)
    assert SHADOW_ONLY_ERROR_CODE in r_res.get("error", "")
    assert "github" in r_res.get("error", "")

    # 2. With shadow_only=False (default), #17227's --expected-head guard remains enforced!
    ado_live_pr = replace(
        config.default_repo.pr,
        provider="azure-devops",
        api_base="https://dev.azure.com/example",
        shadow_only=False,
    )
    ado_live_cfg = replace(config, repos={**config.repos, repo_key: replace(config.default_repo, pr=ado_live_pr)})
    monkeypatch.setattr(
        pr_reviewer_ops,
        "_resolve_active_pr",
        lambda _wid, _cfg: (
            {"worktree_id": wid},
            tracking.PRRecord(number=55, repo="Proj/App", state="open", provider="azure-devops"),
            "azure-devops",
            "Proj/App",
            "https://dev.azure.com/example",
            ado_live_cfg,
            None,
        ),
    )
    no_head = pr_reviewer_ops.pr_review(wid, event="APPROVED", body="lgtm", config=ado_live_cfg)
    assert "expected_head" in no_head.get("error", "")
    assert SHADOW_ONLY_ERROR_CODE not in no_head.get("error", "")


def test_pr_ops_create_pr_and_pr_merge_block_when_shadow_only_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    gh_shadow_cfg = _make_config("github", "octo/demo", shadow_only=True)

    create_res = pr_ops.create_pr("wt-1", gh_shadow_cfg, dry_run=False)
    assert create_res["success"] is False
    assert SHADOW_ONLY_ERROR_CODE in create_res["error"]
    assert "github" in create_res["error"]

    with pytest.raises(ShadowOnlyMutationBlockedError) as merge_exc:
        pr_merge.merge_one(gh_shadow_cfg.default_repo.pr, "octo/demo", 7, apply=True)
    assert merge_exc.value.code == SHADOW_ONLY_ERROR_CODE
    assert merge_exc.value.provider == "github"
