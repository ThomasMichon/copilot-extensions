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
    with pytest.raises(ValueError, match="pr.shadow_only must be a boolean"):
        cfg._parse_pr({"provider": "github", "shadow_only": None})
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

    create_res = pr_ops.create_pr("wt-1", gh_shadow_cfg, open_pr=True, dry_run=False)
    assert create_res["success"] is False
    assert SHADOW_ONLY_ERROR_CODE in create_res["error"]
    assert "github" in create_res["error"]

    with pytest.raises(ShadowOnlyMutationBlockedError) as merge_exc:
        pr_merge.merge_one(gh_shadow_cfg.default_repo.pr, "octo/demo", 7, apply=True)
    assert merge_exc.value.code == SHADOW_ONLY_ERROR_CODE
    assert merge_exc.value.provider == "github"


def test_pr_author_cli_capabilities_reports_shadow_only() -> None:
    from agent_worktrees import pr_author_cli

    live_cfg = _make_config("github", "octo/demo", shadow_only=False)
    shadow_cfg = _make_config("github", "octo/demo", shadow_only=True)
    assert pr_author_cli.capabilities(live_cfg, "octo/demo")["shadow_only"] is False
    assert pr_author_cli.capabilities(shadow_cfg, "octo/demo")["shadow_only"] is True


@pytest.mark.parametrize("mode", ["env", "config"])
def test_author_entrypoints_metadata_readiness_nudge_thread_block_in_shadow_only(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    from agent_worktrees import (
        pr_metadata,
        pr_readiness,
        pr_reviewer_request,
        pr_thread_resolution,
    )

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    shadow = mode == "config"

    def forbidden(*_a: Any, **_k: Any) -> Any:
        pytest.fail("shadow_only must block before provider lookup or credential acquisition")

    monkeypatch.setattr(providers_pkg, "get_provider", forbidden)
    monkeypatch.setattr(providers_pkg, "account_token_for_slug", forbidden)

    # 1. pr_metadata.update across GitHub, Gitea, and Azure DevOps
    for provider_name, repo in (("github", "octo/demo"), ("gitea", "org/app"), ("azure-devops", "Proj/App")):
        meta_cfg = _make_config(provider_name, repo, shadow_only=shadow)
        meta_res = pr_metadata.update(meta_cfg, repo, 11, title="New title")
        assert meta_res["ok"] is False
        assert meta_res["provider"] == provider_name
        assert meta_res["reason"] == "preflight-refused"
        assert SHADOW_ONLY_ERROR_CODE in meta_res["error"]

    # 2. pr_readiness.ready across GitHub and Azure DevOps
    for provider_name, repo in (("github", "octo/demo"), ("azure-devops", "Proj/App")):
        ready_cfg = _make_config(provider_name, repo, shadow_only=shadow)
        ready_res = pr_readiness.ready(ready_cfg, repo, 11)
        assert ready_res["ok"] is False
        assert ready_res["provider"] == provider_name
        assert SHADOW_ONLY_ERROR_CODE in ready_res["error"]

    # 3. pr_reviewer_request.nudge on GitHub (with reviewer configured)
    nudge_cfg = _make_config("github", "octo/demo", shadow_only=shadow)
    nudge_pr = replace(nudge_cfg.default_repo.pr, reviewer="copilot")
    nudge_cfg = replace(nudge_cfg, repos={"target": replace(nudge_cfg.default_repo, pr=nudge_pr)})
    nudge_res = pr_reviewer_request.nudge(nudge_cfg, "octo/demo", 11)
    assert nudge_res["ok"] is False
    assert nudge_res["provider"] == "github"
    assert SHADOW_ONLY_ERROR_CODE in nudge_res["error"]

    # 4. pr_thread_resolution.resolve (both resolve and reopen) on GitHub and Azure DevOps
    fp = "sha256:" + ("a" * 64)
    for provider_name, repo, thread_id in (
        ("github", "octo/demo", "PRRT_kwDOThread1"),
        ("azure-devops", "Proj/App", 42),
    ):
        thread_cfg = _make_config(provider_name, repo, shadow_only=shadow)
        for reopening in (False, True):
            tr_res = pr_thread_resolution.resolve(
                thread_cfg,
                repo,
                11,
                thread_id,
                operation_id="op-tr-1",
                expected_candidate=fp,
                expected_thread=fp,
                reopening=reopening,
            )
            assert tr_res["ok"] is False
            assert tr_res["provider"] == provider_name
            assert tr_res["reason"] == "preflight-refused"
            assert SHADOW_ONLY_ERROR_CODE in tr_res["error"]


@pytest.mark.parametrize("mode", ["env", "config"])
def test_selected_publication_blocks_submit_in_shadow_only_while_preview_and_recover_work(
    pr_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    from agent_worktrees.pr_selected_publication import PROTOCOL

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")

    config, wid, _wt, _ = pr_repo
    repo_key = next(iter(config.repos))
    ado_pr = replace(
        config.default_repo.pr,
        provider="azure-devops",
        api_base="https://dev.azure.com/example",
        shadow_only=(mode == "config"),
    )
    ado_cfg = replace(config, repos={**config.repos, repo_key: replace(config.default_repo, pr=ado_pr)})
    pr_ops.set_pr(wid, number=77, state="open", provider="azure-devops")
    rec = pr_ops._load_record_or_none(wid)
    assert rec is not None
    active = rec.active_pr()
    assert active is not None
    active.repo = "Proj/App"
    tracking.save_record(rec, cfg.tracking_dir() / f"{wid}.yaml")

    class _StubPublication:
        protocol = PROTOCOL

        def __init__(self, phase: str) -> None:
            self.phase = phase
            self.calls: list[dict[str, Any]] = []

        def execute(
            self,
            *,
            worktree_id: str,
            target: dict[str, Any] | None,
            command: str,
            body: str,
            event: str,
            expected_head: str = "",
        ) -> dict[str, Any]:
            if self.phase == "submit":
                pytest.fail("shadow_only must refuse selected publication submit before execute()")
            self.calls.append({"worktree_id": worktree_id, "command": command, "event": event})
            return {"publication": {"phase": self.phase, "effect_completion": "read_only"}}

    submit_pub = _StubPublication("submit")
    c_res = pr_reviewer_ops.pr_comment(wid, "hello", config=ado_cfg, publication=submit_pub)
    assert SHADOW_ONLY_ERROR_CODE in c_res.get("error", "")
    assert submit_pub.calls == []

    r_res = pr_reviewer_ops.pr_review(
        wid, event="APPROVED", body="lgtm", config=ado_cfg,
        publication=submit_pub, expected_head="a" * 40,
    )
    assert SHADOW_ONLY_ERROR_CODE in r_res.get("error", "")
    assert "vote=10" in r_res.get("error", "")
    assert submit_pub.calls == []

    # Preview and recover remain unblocked.
    preview_pub = _StubPublication("preview")
    p_res = pr_reviewer_ops.pr_comment(wid, "hello", config=ado_cfg, publication=preview_pub)
    assert "error" not in p_res and len(preview_pub.calls) == 1

    recover_pub = _StubPublication("recover")
    rec_res = pr_reviewer_ops.pr_review(
        wid, event="APPROVED", body="lgtm", config=ado_cfg,
        publication=recover_pub, expected_head="a" * 40,
    )
    assert "error" not in rec_res and len(recover_pub.calls) == 1


@pytest.mark.parametrize("mode", ["env", "config"])
def test_sweep_once_and_run_sweep_block_before_auth_and_listing_when_apply_true(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    prcfg = _make_config("github", "octo/demo", shadow_only=(mode == "config")).default_repo.pr

    class _ListingProvider:
        def __init__(self) -> None:
            self.listed = 0

        def list_open_pulls(self, *_a: Any, **_k: Any) -> tuple[int, ...]:
            self.listed += 1
            return ()

    monkeypatch.setattr(
        pr_merge,
        "account_token_for_slug",
        lambda *_a, **_k: pytest.fail("sweep_once(apply=True) must refuse before auth"),
    )
    prov = _ListingProvider()
    with pytest.raises(ShadowOnlyMutationBlockedError) as exc1:
        pr_merge.sweep_once(prcfg, "octo/demo", apply=True, provider=prov)
    assert exc1.value.code == SHADOW_ONLY_ERROR_CODE
    assert prov.listed == 0

    with pytest.raises(ShadowOnlyMutationBlockedError) as exc2:
        pr_merge.run_sweep(prcfg, "octo/demo", apply=True, provider=prov)
    assert exc2.value.code == SHADOW_ONLY_ERROR_CODE
    assert prov.listed == 0

    # Read-only classification (apply=False) remains available.
    monkeypatch.setattr(pr_merge, "account_token_for_slug", lambda *_a, **_k: "tok")
    summary = pr_merge.sweep_once(prcfg, "octo/demo", apply=False, provider=prov)
    assert summary["open"] == 0 and prov.listed == 1


@pytest.mark.parametrize("mode", ["env", "config"])
def test_pr_merge_cli_now_blocks_before_resolve_actor_pr_flow_while_dry_run_allowed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    import json

    from agent_worktrees import pr_config, pr_contract as pc, pr_merge_cli

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    config = _make_config("github", "octo/demo", shadow_only=(mode == "config"))

    monkeypatch.setattr(pr_merge_cli, "require_claimant_worktree", lambda _cmd: ("wt-1", None))
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: config)
    monkeypatch.setattr(
        pr_config,
        "resolve_actor_pr_flow",
        lambda *_a, **_k: pytest.fail("shadow_only pr-merge --now must refuse before resolve_actor_pr_flow"),
    )

    rc = pr_merge_cli.cmd_pr_merge_dispatch(["octo/demo", "7", "--now", "--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["applied"] is False
    assert out["repo"] == "octo/demo"
    assert out["pr"] == 7
    assert SHADOW_ONLY_ERROR_CODE in out["error"]

    # Dry-run classification still reaches resolve_actor_pr_flow and succeeds.
    flow = pc.classify_pr_flow(
        enabled=True,
        merge_actor="submitter-direct",
        review_blocking=False,
    )
    called_flow: list[str] = []

    def _fake_actor_flow(repo_cfg: Any, slug: str, **_kw: Any) -> Any:
        called_flow.append(slug)
        return pr_config.ActorPRFlow(
            pr_config=repo_cfg.pr,
            configured_flow=flow,
            flow=flow,
            viewer_permission="ADMIN",
        )

    monkeypatch.setattr(pr_config, "resolve_actor_pr_flow", _fake_actor_flow)
    rc_dry = pr_merge_cli.cmd_pr_merge_dispatch(["octo/demo", "7", "--now", "--dry-run", "--json"])
    assert rc_dry == 0
    assert called_flow == ["octo/demo"]
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["action"] == "dry-run"


@pytest.mark.parametrize("mode", ["env", "config"])
def test_pr_ops_pr_ready_blocks_before_reconcile_and_auth_in_shadow_only(
    pr_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")

    config, wid, _wt, _ = pr_repo
    repo_key = next(iter(config.repos))
    gh_pr = replace(
        config.default_repo.pr,
        provider="github",
        api_base="",
        shadow_only=(mode == "config"),
    )
    gh_cfg = replace(config, repos={**config.repos, repo_key: replace(config.default_repo, pr=gh_pr)})
    pr_ops.set_pr(wid, number=88, state="open", provider="github")
    rec = pr_ops._load_record_or_none(wid)
    assert rec is not None
    active = rec.active_pr()
    assert active is not None
    active.repo = "octo/demo"
    tracking.save_record(rec, cfg.tracking_dir() / f"{wid}.yaml")

    monkeypatch.setattr(
        pr_ops,
        "_reconcile_active_pr",
        lambda *_a, **_k: pytest.fail("shadow_only pr_ready must refuse before _reconcile_active_pr"),
    )
    monkeypatch.setattr(
        providers_pkg,
        "get_provider",
        lambda *_a, **_k: pytest.fail("shadow_only pr_ready must refuse before get_provider"),
    )
    monkeypatch.setattr(
        providers_pkg,
        "account_token_for_slug",
        lambda *_a, **_k: pytest.fail("shadow_only pr_ready must refuse before account_token_for_slug"),
    )

    res = pr_ops.pr_ready(wid, gh_cfg)
    assert res["success"] is False
    assert res["provider"] == "github"
    assert SHADOW_ONLY_ERROR_CODE in res["error"]


@pytest.mark.parametrize(("provider_name", "repo"), [("github", "octo/foreign"), ("gitea", "org/foreign")])
@pytest.mark.parametrize("mode", ["env", "config"])
def test_pr_foreign_create_blocks_in_shadow_only_before_credentials_or_publication(
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
    repo: str,
    mode: str,
) -> None:
    from agent_worktrees import pr_config, pr_foreign_create

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    caller_cfg = _make_config("github", "octo/caller", shadow_only=False)
    target_cfg = _make_config(provider_name, repo, shadow_only=(mode == "config")).default_repo

    monkeypatch.setattr(
        pr_config,
        "resolve_repo_config_for_slug",
        lambda _cfg, _slug: pr_config.ForeignRepoResolution(target_cfg, "foreign", same_as_active=False),
    )
    monkeypatch.setattr(
        providers_pkg,
        "get_provider",
        lambda *_a, **_k: pytest.fail("shadow_only foreign create must refuse before get_provider"),
    )
    monkeypatch.setattr(
        providers_pkg,
        "account_token_for_slug",
        lambda *_a, **_k: pytest.fail("shadow_only foreign create must refuse before account_token_for_slug"),
    )

    res = pr_foreign_create.create_foreign_pr_from_branch(
        "wt-foreign",
        caller_cfg,
        target_repo=repo,
        from_branch="feat/foreign",
        title="Foreign PR",
        body="Body",
    )
    assert SHADOW_ONLY_ERROR_CODE in res.get("error", "")
    assert provider_name in res.get("error", "")
    assert res.get("repo") == repo


def test_live_caller_targeting_shadow_only_registered_repo_is_blocked(
    pr_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import pr_config, pr_nudge_ops

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    config, wid, _wt, _ = pr_repo
    repo_key = next(iter(config.repos))

    # LIVE caller (shadow_only=False) targeting SHADOW-ONLY registered repo (shadow_only=True).
    live_caller_pr = replace(
        config.default_repo.pr, provider="github", repository="octo/live-caller", api_base="", shadow_only=False,
    )
    live_caller_cfg = replace(
        config, repos={**config.repos, repo_key: replace(config.default_repo, pr=live_caller_pr)},
    )
    shadow_target_repo_cfg = _make_config("github", "octo/shadow-target", shadow_only=True).default_repo

    pr_ops.set_pr(wid, number=91, state="open", provider="github")
    rec = pr_ops._load_record_or_none(wid)
    assert rec is not None
    active = rec.active_pr()
    assert active is not None
    active.repo = "octo/shadow-target"
    tracking.save_record(rec, cfg.tracking_dir() / f"{wid}.yaml")

    monkeypatch.setattr(
        pr_config,
        "resolve_repo_config_for_slug",
        lambda _cfg, slug: (
            pr_config.ForeignRepoResolution(shadow_target_repo_cfg, "shadow-target", same_as_active=False)
            if slug == "octo/shadow-target"
            else pr_config.ForeignRepoResolution(None)
        ),
    )
    monkeypatch.setattr(
        pr_ops,
        "_reconcile_active_pr",
        lambda *_a, **_k: pytest.fail("target shadow_only=True must refuse before _reconcile_active_pr"),
    )
    monkeypatch.setattr(
        providers_pkg,
        "get_provider",
        lambda *_a, **_k: pytest.fail("target shadow_only=True must refuse before get_provider"),
    )
    monkeypatch.setattr(
        providers_pkg,
        "account_token_for_slug",
        lambda *_a, **_k: pytest.fail("target shadow_only=True must refuse before account_token_for_slug"),
    )

    c_blocked = pr_reviewer_ops.pr_comment(wid, "note", config=live_caller_cfg)
    assert SHADOW_ONLY_ERROR_CODE in c_blocked.get("error", "")
    r_blocked = pr_reviewer_ops.pr_review(wid, event="APPROVED", body="lgtm", config=live_caller_cfg)
    assert SHADOW_ONLY_ERROR_CODE in r_blocked.get("error", "")
    ready_blocked = pr_ops.pr_ready(wid, live_caller_cfg)
    assert ready_blocked["success"] is False and SHADOW_ONLY_ERROR_CODE in ready_blocked.get("error", "")
    nudge_blocked = pr_nudge_ops.pr_nudge(wid, config=live_caller_cfg)
    assert nudge_blocked["requested"] is False and SHADOW_ONLY_ERROR_CODE in nudge_blocked.get("error", "")
    threads_blocked = pr_ops.pr_threads(wid, resolve=True, config=live_caller_cfg)
    assert threads_blocked["resolved"] is False and SHADOW_ONLY_ERROR_CODE in threads_blocked.get("error", "")


def test_shadow_only_caller_targeting_live_registered_repo_is_not_blocked(
    pr_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import pr_config
    from agent_worktrees.pr_selected_publication import PROTOCOL
    from agent_worktrees.providers.shadow_only import pr_ready_shadow_preflight

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    config, wid, _wt, _ = pr_repo
    repo_key = next(iter(config.repos))

    # SHADOW-ONLY caller (shadow_only=True) targeting LIVE registered repo (shadow_only=False).
    shadow_caller_pr = replace(
        config.default_repo.pr, provider="github", repository="octo/shadow-caller", api_base="", shadow_only=True,
    )
    shadow_caller_cfg = replace(
        config, repos={**config.repos, repo_key: replace(config.default_repo, pr=shadow_caller_pr)},
    )
    live_target_repo_cfg = _make_config("github", "octo/live-target", shadow_only=False).default_repo

    pr_ops.set_pr(wid, number=91, state="open", provider="github")
    rec = pr_ops._load_record_or_none(wid)
    assert rec is not None
    active = rec.active_pr()
    assert active is not None
    active.repo = "octo/live-target"
    tracking.save_record(rec, cfg.tracking_dir() / f"{wid}.yaml")

    monkeypatch.setattr(
        pr_config,
        "resolve_repo_config_for_slug",
        lambda _cfg, slug: (
            pr_config.ForeignRepoResolution(live_target_repo_cfg, "live-target", same_as_active=False)
            if slug == "octo/live-target"
            else pr_config.ForeignRepoResolution(None)
        ),
    )

    # Selected publication submit must NOT be blocked by the caller's shadow_only=True!
    class _LiveSubmitPub:
        protocol = PROTOCOL
        phase = "submit"

        def __init__(self) -> None:
            self.executed = 0

        def execute(self, **_kw: Any) -> dict[str, Any]:
            self.executed += 1
            return {"publication": {"phase": "submit", "effect_completion": "confirmed"}}

    pub = _LiveSubmitPub()
    pub_res = pr_reviewer_ops.pr_comment(wid, "live note", config=shadow_caller_cfg, publication=pub)
    assert "error" not in pub_res and pub.executed == 1

    # pr_ready preflight must NOT block a live target repo when caller is shadow_only=True!
    assert pr_ready_shadow_preflight(
        rec, shadow_caller_cfg, base={"success": False, "worktree_id": wid}, pr_to_dict=pr_ops._pr_to_dict,
    ) is None

    # pr_comment / pr_review against live target must reach the provider and succeed!
    posted: list[str] = []

    class _FakeLiveProvider:
        def post_comment(self, repo: str, number: int, body: str, **_kw: Any) -> str:
            posted.append(f"comment:{repo}#{number}:{body}")
            return ""

        def submit_review(self, repo: str, number: int, *, event: str, body: str = "", **_kw: Any) -> str:
            posted.append(f"review:{repo}#{number}:{event}")
            return ""

    monkeypatch.setattr(pr_ops, "_reconcile_active_pr", lambda *_a, **_k: None)
    monkeypatch.setattr(providers_pkg, "get_provider", lambda _name: _FakeLiveProvider())
    monkeypatch.setattr(providers_pkg, "account_token_for_slug", lambda *_a, **_k: "tok")

    live_c = pr_reviewer_ops.pr_comment(wid, "live comment", config=shadow_caller_cfg)
    assert "error" not in live_c
    live_r = pr_reviewer_ops.pr_review(wid, event="APPROVED", body="lgtm", config=shadow_caller_cfg)
    assert "error" not in live_r
    assert posted == ["comment:octo/live-target#91:live comment", "review:octo/live-target#91:APPROVED"]


@pytest.mark.parametrize("mode", ["env", "config"])
def test_pr_nudge_and_github_request_review_block_in_shadow_only(
    pr_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    from agent_worktrees import pr_nudge_ops
    from agent_worktrees.providers import github as gh_mod

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")

    config, wid, _wt, _ = pr_repo
    repo_key = next(iter(config.repos))
    gh_pr = replace(
        config.default_repo.pr,
        provider="github",
        api_base="",
        reviewer="copilot",
        shadow_only=(mode == "config"),
    )
    gh_cfg = replace(config, repos={**config.repos, repo_key: replace(config.default_repo, pr=gh_pr)})
    pr_ops.set_pr(wid, number=92, state="open", provider="github")
    rec = pr_ops._load_record_or_none(wid)
    assert rec is not None
    active = rec.active_pr()
    assert active is not None
    active.repo = "octo/demo"
    tracking.save_record(rec, cfg.tracking_dir() / f"{wid}.yaml")

    monkeypatch.setattr(
        pr_ops,
        "_reconcile_active_pr",
        lambda *_a, **_k: pytest.fail("shadow_only pr_nudge must refuse before _reconcile_active_pr"),
    )
    monkeypatch.setattr(
        providers_pkg,
        "get_provider",
        lambda *_a, **_k: pytest.fail("shadow_only pr_nudge must refuse before get_provider"),
    )
    monkeypatch.setattr(
        providers_pkg,
        "account_token_for_slug",
        lambda *_a, **_k: pytest.fail("shadow_only pr_nudge must refuse before account_token_for_slug"),
    )

    res = pr_nudge_ops.pr_nudge(wid, config=gh_cfg)
    assert res["supported"] is False
    assert res["requested"] is False
    assert SHADOW_ONLY_ERROR_CODE in res.get("error", "")

    if mode == "env":
        monkeypatch.setattr(
            gh_mod,
            "run_cli",
            lambda *_a, **_k: pytest.fail("shadow_only GitHubProvider.request_review must not call gh CLI"),
        )
        with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
            GitHubProvider().request_review("octo/demo", 92, reviewer="copilot")
        assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE
        assert exc_info.value.action == "request_review"


@pytest.mark.parametrize("mode", ["env", "config"])
def test_pr_threads_resolve_blocks_in_shadow_only_while_read_only_threads_succeed(
    pr_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    from agent_worktrees.pr_contract import Comment, CommentThread, ThreadsResult
    from agent_worktrees.providers import github as gh_mod

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")

    config, wid, _wt, _ = pr_repo
    repo_key = next(iter(config.repos))
    gh_pr = replace(
        config.default_repo.pr,
        provider="github",
        api_base="",
        shadow_only=(mode == "config"),
    )
    gh_cfg = replace(config, repos={**config.repos, repo_key: replace(config.default_repo, pr=gh_pr)})
    pr_ops.set_pr(wid, number=93, state="open", provider="github")
    rec = pr_ops._load_record_or_none(wid)
    assert rec is not None
    active = rec.active_pr()
    assert active is not None
    active.repo = "octo/demo"
    tracking.save_record(rec, cfg.tracking_dir() / f"{wid}.yaml")

    monkeypatch.setattr(
        providers_pkg,
        "get_provider",
        lambda *_a, **_k: pytest.fail("shadow_only pr_threads(resolve=True) must refuse before get_provider"),
    )
    monkeypatch.setattr(
        providers_pkg,
        "account_token_for_slug",
        lambda *_a, **_k: pytest.fail("shadow_only pr_threads(resolve=True) must refuse before auth"),
    )

    blocked = pr_ops.pr_threads(wid, resolve=True, config=gh_cfg)
    assert blocked["resolved"] is False
    assert SHADOW_ONLY_ERROR_CODE in blocked.get("error", "")
    assert SHADOW_ONLY_ERROR_CODE in blocked.get("resolve_error", "")

    # Read-only pr_threads(resolve=False) remains available in shadow_only mode!
    class _ReadOnlyThreadsProvider:
        def get_comment_threads(self, *_a: Any, **_k: Any) -> ThreadsResult:
            return ThreadsResult(
                threads=(
                    CommentThread(
                        id=1,
                        status="active",
                        file_path="a.py",
                        comments=(Comment(author="reviewer", content="nit"),),
                    ),
                ),
            )

        def resolve_threads(self, *_a: Any, **_k: Any) -> str:
            pytest.fail("read-only pr_threads(resolve=False) must never call resolve_threads")

    monkeypatch.setattr(providers_pkg, "get_provider", lambda _name: _ReadOnlyThreadsProvider())
    monkeypatch.setattr(providers_pkg, "account_token_for_slug", lambda *_a, **_k: "tok")

    read_res = pr_ops.pr_threads(wid, resolve=False, config=gh_cfg)
    assert read_res["supported"] is True
    assert read_res["active_count"] == 1
    assert len(read_res["threads"]) == 1

    if mode == "env":
        monkeypatch.setattr(
            gh_mod,
            "run_cli",
            lambda *_a, **_k: pytest.fail("shadow_only GitHubProvider.resolve_threads must not call gh CLI"),
        )
        with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
            GitHubProvider().resolve_threads("octo/demo", 93)
        assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE
        assert exc_info.value.action == "resolve_threads"


def test_resolve_target_pr_policy_fails_closed_on_broken_target_config(
    pr_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import pr_abandon_ops, pr_config, pr_nudge_ops
    from agent_worktrees.pr_selected_publication import PROTOCOL
    from agent_worktrees.providers.base import ProviderError
    from agent_worktrees.providers.shadow_only import resolve_target_pr_policy

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    config, wid, _wt, _ = pr_repo
    repo_key = next(iter(config.repos))
    live_pr = replace(
        config.default_repo.pr,
        provider="github",
        repository="octo/live-caller",
        api_base="",
        shadow_only=False,
    )
    live_cfg = replace(config, repos={**config.repos, repo_key: replace(config.default_repo, pr=live_pr)})

    rec = pr_ops._load_record_or_none(wid)
    assert rec is not None
    active = tracking.PRRecord(
        number=94,
        repo="octo/broken-target",
        state="open",
        provider="github",
        branch="feat/broken",
        attribution_mode="true",
        attribution_explicit=True,
    )
    rec.prs = [active]
    tracking.save_record(rec, cfg.tracking_dir() / f"{wid}.yaml")

    monkeypatch.setattr(
        pr_config,
        "resolve_repo_config_for_slug",
        lambda _cfg, slug: (
            pr_config.ForeignRepoResolution(
                None,
                "broken-target",
                error="Could not load registered project 'broken-target': invalid YAML",
            )
            if slug == "octo/broken-target"
            else pr_config.ForeignRepoResolution(None)
        ),
    )

    with pytest.raises(ProviderError, match="invalid YAML"):
        resolve_target_pr_policy(live_cfg, "octo/broken-target")

    # Error-free no-match still falls back cleanly to default_repo.pr.
    assert resolve_target_pr_policy(live_cfg, "octo/unregistered") is live_cfg.default_repo.pr

    monkeypatch.setattr(
        pr_ops,
        "_reconcile_active_pr",
        lambda *_a, **_k: pytest.fail("broken target config must refuse before _reconcile_active_pr"),
    )
    monkeypatch.setattr(
        providers_pkg,
        "get_provider",
        lambda *_a, **_k: pytest.fail("broken target config must refuse before get_provider"),
    )
    monkeypatch.setattr(
        providers_pkg,
        "account_token_for_slug",
        lambda *_a, **_k: pytest.fail("broken target config must refuse before account_token_for_slug"),
    )

    c_err = pr_reviewer_ops.pr_comment(wid, "note", config=live_cfg)
    assert "invalid YAML" in c_err.get("error", "")
    r_err = pr_reviewer_ops.pr_review(wid, event="APPROVED", body="lgtm", config=live_cfg)
    assert "invalid YAML" in r_err.get("error", "")
    ready_err = pr_ops.pr_ready(wid, live_cfg)
    assert ready_err["success"] is False and "invalid YAML" in ready_err.get("error", "")
    nudge_err = pr_nudge_ops.pr_nudge(wid, config=live_cfg)
    assert nudge_err["requested"] is False and "invalid YAML" in nudge_err.get("error", "")
    threads_err = pr_ops.pr_threads(wid, resolve=True, config=live_cfg)
    assert threads_err["resolved"] is False and "invalid YAML" in threads_err.get("error", "")
    abandon_err = pr_abandon_ops.abandon_pr(wid, live_cfg, reason="superseded", confirm=True)
    assert abandon_err["success"] is False and "invalid YAML" in abandon_err.get("error", "")
    attr_err = pr_ops.refresh_source_attribution(wid, live_cfg, rec, active, "c" * 40)
    assert "invalid YAML" in attr_err

    class _SubmitPub:
        protocol = PROTOCOL
        phase = "submit"

        def execute(self, **_kw: Any) -> dict[str, Any]:
            pytest.fail("broken target config must refuse selected publication submit before execute()")

    pub_err = pr_reviewer_ops.pr_comment(wid, "note", config=live_cfg, publication=_SubmitPub())
    assert "invalid YAML" in pub_err.get("error", "")


def test_pr_ready_and_abandon_recheck_policy_after_reconciliation_reselection(
    pr_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import pr_abandon_ops, pr_config

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    config, wid, _wt, _ = pr_repo
    repo_key = next(iter(config.repos))
    live_caller_pr = replace(
        config.default_repo.pr,
        provider="github",
        repository="octo/live-repo",
        api_base="",
        shadow_only=False,
    )
    live_caller_cfg = replace(
        config,
        repos={**config.repos, repo_key: replace(config.default_repo, pr=live_caller_pr)},
    )
    live_target = _make_config("github", "octo/live-repo", shadow_only=False).default_repo
    shadow_target = _make_config("github", "octo/shadow-repo", shadow_only=True).default_repo

    rec = pr_ops._load_record_or_none(wid)
    assert rec is not None
    rec.prs = [
        tracking.PRRecord(
            number=100,
            repo="octo/shadow-repo",
            state="open",
            provider="github",
            branch="feat/shadow",
        ),
        tracking.PRRecord(
            number=200,
            repo="octo/live-repo",
            state="open",
            provider="github",
            branch="feat/live",
        ),
    ]
    tracking.save_record(rec, cfg.tracking_dir() / f"{wid}.yaml")

    monkeypatch.setattr(
        pr_config,
        "resolve_repo_config_for_slug",
        lambda _cfg, slug: (
            pr_config.ForeignRepoResolution(live_target, "live-repo", same_as_active=True)
            if slug == "octo/live-repo"
            else (
                pr_config.ForeignRepoResolution(shadow_target, "shadow-repo", same_as_active=False)
                if slug == "octo/shadow-repo"
                else pr_config.ForeignRepoResolution(None)
            )
        ),
    )

    def _reconcile_merges_live(record_arg: tracking.WorktreeRecord, _cfg: Any, **_kw: Any) -> dict[str, Any]:
        for item in record_arg.prs:
            if item.number == 200:
                item.state = "merged"
        return {}

    monkeypatch.setattr(pr_ops, "_reconcile_active_pr", _reconcile_merges_live)
    monkeypatch.setattr(
        providers_pkg,
        "get_provider",
        lambda *_a, **_k: pytest.fail("reselected shadow_only target must refuse before get_provider"),
    )
    monkeypatch.setattr(
        providers_pkg,
        "account_token_for_slug",
        lambda *_a, **_k: pytest.fail("reselected shadow_only target must refuse before account_token_for_slug"),
    )

    ready_res = pr_ops.pr_ready(wid, live_caller_cfg)
    assert ready_res["success"] is False
    assert ready_res["repo"] == "octo/shadow-repo"
    assert ready_res["number"] == 100
    assert SHADOW_ONLY_ERROR_CODE in ready_res["error"]

    abandon_res = pr_abandon_ops.abandon_pr(wid, live_caller_cfg, reason="superseded", confirm=True)
    assert abandon_res["success"] is False
    assert abandon_res["repo"] == "octo/shadow-repo"
    assert abandon_res["number"] == 100
    assert SHADOW_ONLY_ERROR_CODE in abandon_res["error"]


@pytest.mark.parametrize(
    ("provider_name", "repo"),
    [
        ("azure-devops", "Proj/App"),
        ("github", "octo/demo"),
        ("gitea", "org/app"),
    ],
)
def test_refresh_source_attribution_and_push_side_labels_block_in_repo_shadow_only(
    pr_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
    repo: str,
) -> None:
    from agent_worktrees import pr_config, pr_publication_labels, pr_publish

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    config, wid, _wt, _ = pr_repo
    repo_key = next(iter(config.repos))
    api_base = "https://dev.azure.com/example" if provider_name == "azure-devops" else (
        "https://gitea.example" if provider_name == "gitea" else ""
    )
    shadow_pr = replace(
        config.default_repo.pr,
        provider=provider_name,
        repository=repo,
        api_base=api_base,
        shadow_only=True,
        source_attribution=True,
        source_attribution_configured=True,
    )
    shadow_cfg = replace(
        config,
        repos={**config.repos, repo_key: replace(config.default_repo, pr=shadow_pr)},
    )
    rec = pr_ops._load_record_or_none(wid)
    assert rec is not None
    active = tracking.PRRecord(
        number=95,
        repo=repo,
        url=f"https://github.com/{repo}/pull/95" if provider_name == "github" else "",
        state="open",
        provider=provider_name,
        branch="feat/shadow-attr",
        attribution_mode="true",
        attribution_explicit=True,
        attribution_head="",
        publication_origin=(
            {"id": "ci-bot", "labels": ["origin-label"]}
            if provider_name == "github"
            else {}
        ),
    )
    rec.prs = [active]
    tracking.save_record(rec, cfg.tracking_dir() / f"{wid}.yaml")
    rec = pr_ops._load_record_or_none(wid)
    assert rec is not None
    reloaded = rec.active_pr()
    assert reloaded is not None

    monkeypatch.setattr(
        providers_pkg,
        "get_provider",
        lambda *_a, **_k: pytest.fail("shadow_only refresh_source_attribution must refuse before get_provider"),
    )
    monkeypatch.setattr(
        providers_pkg,
        "account_token_for_slug",
        lambda *_a, **_k: pytest.fail("shadow_only refresh_source_attribution must refuse before credentials"),
    )

    head_sha = "d" * 40
    err = pr_ops.refresh_source_attribution(wid, shadow_cfg, rec, reloaded, head_sha)
    assert SHADOW_ONLY_ERROR_CODE in err
    assert provider_name in err
    assert reloaded.attribution_head == ""

    # Branch-only push recording still persists the pushed head without acquiring
    # publication-label or source-attribution credentials.
    persisted: list[str] = []
    monkeypatch.setattr(
        pr_publish,
        "_persist_head",
        lambda _cfg, _rec, _pr, sha, **_kw: persisted.append(sha),
    )
    monkeypatch.setattr(
        pr_ops,
        "refresh_head_observation",
        lambda *_a, **_k: "",
    )
    monkeypatch.setattr(
        pr_config,
        "resolve_repo_config_for_slug",
        lambda _cfg, slug: (
            pr_config.ForeignRepoResolution(shadow_cfg.default_repo, repo_key, same_as_active=True)
            if slug == repo
            else pr_config.ForeignRepoResolution(None)
        ),
    )
    if provider_name == "github":
        monkeypatch.setattr(
            providers_pkg,
            "get_provider",
            lambda _name: GitHubProvider(),
        )
        monkeypatch.setattr(
            pr_publication_labels,
            "reconcile",
            lambda *_a, **_k: pytest.fail("shadow_only must refuse publication-label writes"),
        )
    pr_publish.record_pushed_head(shadow_cfg, rec, wid, reloaded, head_sha)
    assert persisted == [head_sha]
    if provider_name == "github":
        assert reloaded.publication_labels.get("ok") is False
        assert SHADOW_ONLY_ERROR_CODE in str(reloaded.publication_labels.get("error", ""))


def test_github_and_gitea_provider_mutations_blocked_under_shadow_only_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.providers import gitea as gitea_mod
    from agent_worktrees.providers import github as gh_mod

    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    monkeypatch.setattr(
        gh_mod,
        "run_cli",
        lambda *_a, **_k: pytest.fail("shadow_only GitHubProvider must not invoke gh CLI"),
    )
    monkeypatch.setattr(
        gitea_mod,
        "run_cli",
        lambda *_a, **_k: pytest.fail("shadow_only GiteaProvider must not invoke curl"),
    )

    gh = GitHubProvider()
    for action, fn in (
        ("post_comment", lambda: gh.post_comment("octo/demo", 1, "hi")),
        ("submit_review", lambda: gh.submit_review("octo/demo", 1, event="APPROVED", body="lgtm")),
        ("publish_source_marker", lambda: gh.publish_source_marker("octo/demo", 1, "marker")),
        ("close_pull", lambda: gh.close_pull("octo/demo", 1, comment="closing")),
        ("mark_ready", lambda: gh.mark_ready("octo/demo", 1)),
        ("merge_pull", lambda: gh.merge_pull("octo/demo", 1)),
        ("request_auto_complete", lambda: gh.request_auto_complete("octo/demo", 1, automerge_label="auto")),
        ("enable_auto_merge", lambda: gh.enable_auto_merge("octo/demo", 1)),
        ("add_publication_labels", lambda: gh.add_publication_labels("octo/demo", 1, ("lbl",))),
        ("remove_label", lambda: gh.remove_label("octo/demo", 1, "do-not-merge")),
    ):
        with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
            fn()
        assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE
        assert exc_info.value.provider == "github"
        assert exc_info.value.action == action

    gt = GiteaProvider()
    monkeypatch.setattr(
        gt,
        "_curl",
        lambda *_a, **_k: pytest.fail("shadow_only GiteaProvider must not call _curl"),
    )
    for action, fn in (
        ("post_comment", lambda: gt.post_comment("org/app", 1, "hi", api_base="https://gitea.example", token="tok")),
        ("submit_review", lambda: gt.submit_review("org/app", 1, event="APPROVED", body="lgtm", api_base="https://gitea.example", token="tok")),
        ("publish_source_marker", lambda: gt.publish_source_marker("org/app", 1, "marker", api_base="https://gitea.example", token="tok")),
        ("close_pull", lambda: gt.close_pull("org/app", 1, api_base="https://gitea.example", token="tok", comment="closing")),
        ("mark_ready", lambda: gt.mark_ready("org/app", 1, api_base="https://gitea.example", token="tok", title="WIP: demo")),
        ("merge_pull", lambda: gt.merge_pull("org/app", 1, api_base="https://gitea.example", token="tok")),
        ("request_auto_complete", lambda: gt.request_auto_complete("org/app", 1, api_base="https://gitea.example", token="tok", automerge_label="auto")),
        ("add_label", lambda: gt.add_label("org/app", 1, "auto", api_base="https://gitea.example", token="tok")),
        ("remove_label", lambda: gt.remove_label("org/app", 1, "do-not-merge", api_base="https://gitea.example", token="tok")),
    ):
        with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
            fn()
        assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE
        assert exc_info.value.provider == "gitea"
        assert exc_info.value.action == action


@pytest.mark.parametrize("mode", ["env", "config"])
def test_pr_abandon_blocks_before_reconcile_and_credentials_in_shadow_only(
    pr_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    from agent_worktrees import pr_abandon_ops

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")

    config, wid, _wt, _ = pr_repo
    repo_key = next(iter(config.repos))
    gh_pr = replace(
        config.default_repo.pr,
        provider="github",
        api_base="",
        shadow_only=(mode == "config"),
    )
    gh_cfg = replace(config, repos={**config.repos, repo_key: replace(config.default_repo, pr=gh_pr)})
    pr_ops.set_pr(wid, number=96, state="open", provider="github")
    rec = pr_ops._load_record_or_none(wid)
    assert rec is not None
    active = rec.active_pr()
    assert active is not None
    active.repo = "octo/demo"
    tracking.save_record(rec, cfg.tracking_dir() / f"{wid}.yaml")

    monkeypatch.setattr(
        pr_ops,
        "_reconcile_active_pr",
        lambda *_a, **_k: pytest.fail("shadow_only pr_abandon must refuse before _reconcile_active_pr"),
    )
    monkeypatch.setattr(
        providers_pkg,
        "get_provider",
        lambda *_a, **_k: pytest.fail("shadow_only pr_abandon must refuse before get_provider"),
    )
    monkeypatch.setattr(
        providers_pkg,
        "account_token_for_slug",
        lambda *_a, **_k: pytest.fail("shadow_only pr_abandon must refuse before account_token_for_slug"),
    )

    unconfirmed = pr_abandon_ops.abandon_pr(wid, gh_cfg, reason="superseded", confirm=False)
    assert unconfirmed["success"] is False
    assert unconfirmed.get("needs_confirm") is True

    confirmed = pr_abandon_ops.abandon_pr(wid, gh_cfg, reason="superseded", confirm=True)
    assert confirmed["success"] is False
    assert confirmed["provider"] == "github"
    assert SHADOW_ONLY_ERROR_CODE in confirmed["error"]
