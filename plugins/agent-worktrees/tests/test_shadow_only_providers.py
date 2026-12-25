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
