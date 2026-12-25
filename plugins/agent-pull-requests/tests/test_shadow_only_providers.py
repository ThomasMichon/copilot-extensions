"""Provider-general opt-in shadow_only tests across GitHub, Gitea, and Azure DevOps."""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import (
    __main__ as cli,
)
from agent_pull_requests import (
    protocol_azure_devops,
    protocol_gitea,
    protocol_github,
)
from agent_pull_requests.protocol_azure_devops import AzureDevOpsProtocolDriver
from agent_pull_requests.protocol_base import (
    SHADOW_ONLY_ENV,
    SHADOW_ONLY_ERROR_CODE,
    ResolvedToken,
    ShadowOnlyMutationBlockedError,
    is_shadow_only_enabled,
)
from agent_pull_requests.protocol_gitea import GiteaProtocolDriver
from agent_pull_requests.protocol_github import GitHubProtocolDriver
from agent_pull_requests.repo_config import ResolvedRepoConfig, resolve_repo_config
from agent_pull_requests.shadow_only import parse_shadow_only_flag


def _gh_cfg(*, shadow_only: bool = False) -> ResolvedRepoConfig:
    return ResolvedRepoConfig(
        repo="octo/demo",
        protocol="github",
        perspective="reviewer",
        api_base="https://api.github.com",
        reviewer="reviewer-bot",
        shadow_only=shadow_only,
        source="config",
    )


def _gt_cfg(*, shadow_only: bool = False) -> ResolvedRepoConfig:
    return ResolvedRepoConfig(
        repo="org/app",
        protocol="gitea",
        perspective="reviewer",
        api_base="https://gitea.example",
        reviewer="reviewer-bot",
        shadow_only=shadow_only,
        source="config",
    )


def _ado_cfg(*, shadow_only: bool = False) -> ResolvedRepoConfig:
    return ResolvedRepoConfig(
        repo="Proj/App",
        protocol="azure-devops",
        perspective="reviewer",
        api_base="https://dev.azure.com/example",
        shadow_only=shadow_only,
        source="config",
    )


def test_shadow_only_is_default_off_across_all_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    assert is_shadow_only_enabled() is False
    assert _gh_cfg().shadow_only is False
    assert _gt_cfg().shadow_only is False
    assert _ado_cfg().shadow_only is False

    gh_calls: list[tuple[str, str]] = []

    def _gh_http(method: str, url: str, **_kw: Any) -> tuple[int, dict[str, Any], dict[str, str]]:
        gh_calls.append((method, url))
        return 201, {"id": 11, "html_url": "https://github.com/octo/demo/pull/1#issuecomment-11"}, {}

    monkeypatch.setattr(protocol_github, "http_json_request", _gh_http)
    gh_res = GitHubProtocolDriver().post_comment(
        "octo/demo", 1, "live comment", config=_gh_cfg(), token=ResolvedToken("tok"),
    )
    assert gh_res["comment_id"] == "11" and len(gh_calls) == 1

    gt_calls: list[tuple[str, str]] = []

    def _gt_http(method: str, url: str, **_kw: Any) -> tuple[int, dict[str, Any], dict[str, str]]:
        gt_calls.append((method, url))
        return 201, {"id": 22, "html_url": "https://gitea.example/org/app/pulls/2#issuecomment-22"}, {}

    monkeypatch.setattr(protocol_gitea, "http_json_request", _gt_http)
    gt_res = GiteaProtocolDriver().post_comment(
        "org/app", 2, "live comment", config=_gt_cfg(), token=ResolvedToken("tok"),
    )
    assert gt_res["comment_id"] == "22" and len(gt_calls) == 1

    ado_calls: list[tuple[str, str]] = []

    def _ado_http(method: str, url: str, **_kw: Any) -> tuple[int, dict[str, Any], dict[str, str]]:
        ado_calls.append((method, url))
        return 200, {"id": 33}, {}

    monkeypatch.setattr(protocol_azure_devops, "http_json_request", _ado_http)
    ado_res = AzureDevOpsProtocolDriver().post_comment(
        "Proj/App", 3, "live comment", config=_ado_cfg(), token=ResolvedToken("tok"),
    )
    assert ado_res["thread_id"] == "33" and len(ado_calls) == 1


@pytest.mark.parametrize("mode", ["env", "driver", "config"])
def test_github_driver_shadow_only_blocks_all_mutations_and_allows_reads(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    driver = GitHubProtocolDriver(shadow_only=(mode == "driver"))
    cfg = _gh_cfg(shadow_only=(mode == "config"))

    def forbidden(*_a: Any, **_k: Any) -> Any:
        pytest.fail("shadow_only must block GitHub writes before credential lookup or HTTP")

    monkeypatch.setattr(protocol_github, "resolve_driver_token", forbidden)
    monkeypatch.setattr(protocol_github, "http_json_request", forbidden)

    actions: list[tuple[str, Callable[[], dict[str, Any]]]] = [
        ("create_pull", lambda: driver.create_pull("octo/demo", head="feat", base="main", title="T", config=cfg)),
        ("update_pull", lambda: driver.update_pull("octo/demo", 5, title="New", config=cfg)),
        ("merge_pull", lambda: driver.merge_pull("octo/demo", 5, config=cfg)),
        ("close_pull", lambda: driver.close_pull("octo/demo", 5, config=cfg)),
        ("mark_ready", lambda: driver.mark_ready("octo/demo", 5, config=cfg)),
        ("post_comment", lambda: driver.post_comment("octo/demo", 5, "hi", config=cfg)),
        ("submit_review", lambda: driver.submit_review("octo/demo", 5, event="APPROVED", config=cfg)),
        ("set_thread_resolved", lambda: driver.set_thread_resolved("octo/demo", 5, "PRRT_1", resolved=True, config=cfg)),
        ("request_review", lambda: driver.request_review("octo/demo", 5, reviewer="alice", config=cfg)),
    ]
    for action_name, fn in actions:
        with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
            fn()
        assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE
        assert exc_info.value.provider == "github"
        assert exc_info.value.action == action_name

    # Method-level shadow_only=True also blocks even when driver/config/env are all False.
    if mode == "driver":
        live_driver = GitHubProtocolDriver()
        live_cfg = _gh_cfg()
        with pytest.raises(ShadowOnlyMutationBlockedError) as m_exc:
            live_driver.post_comment("octo/demo", 5, "hi", config=live_cfg, shadow_only=True)
        assert m_exc.value.provider == "github"
        with pytest.raises(ShadowOnlyMutationBlockedError) as r_exc:
            live_driver.submit_review("octo/demo", 5, event="COMMENTED", body="note", config=live_cfg, shadow_only=True)
        assert r_exc.value.provider == "github"

    # Read-only operations continue to succeed while shadow_only is enabled.
    monkeypatch.setattr(
        protocol_github,
        "http_json_request",
        lambda _m, _u, **_kw: (
            200,
            {"data": {"repository": {"pullRequests": {"nodes": []}}}},
            {},
        ),
    )
    pulls = driver.list_pulls("octo/demo", config=cfg, token=ResolvedToken("tok"))
    assert pulls == []


@pytest.mark.parametrize("mode", ["env", "driver", "config"])
def test_gitea_driver_shadow_only_blocks_all_mutations_and_allows_reads(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    driver = GiteaProtocolDriver(shadow_only=(mode == "driver"))
    cfg = _gt_cfg(shadow_only=(mode == "config"))

    def forbidden(*_a: Any, **_k: Any) -> Any:
        pytest.fail("shadow_only must block Gitea writes before credential lookup or HTTP")

    monkeypatch.setattr(protocol_gitea, "resolve_driver_token", forbidden)
    monkeypatch.setattr(protocol_gitea, "http_json_request", forbidden)

    actions: list[tuple[str, Callable[[], dict[str, Any]]]] = [
        ("create_pull", lambda: driver.create_pull("org/app", head="feat", base="main", title="T", config=cfg)),
        ("update_pull", lambda: driver.update_pull("org/app", 5, title="New", config=cfg)),
        ("merge_pull", lambda: driver.merge_pull("org/app", 5, config=cfg)),
        ("close_pull", lambda: driver.close_pull("org/app", 5, config=cfg)),
        ("mark_ready", lambda: driver.mark_ready("org/app", 5, config=cfg)),
        ("post_comment", lambda: driver.post_comment("org/app", 5, "hi", config=cfg)),
        ("submit_review", lambda: driver.submit_review("org/app", 5, event="APPROVED", config=cfg)),
        ("set_thread_resolved", lambda: driver.set_thread_resolved("org/app", 5, "1", resolved=True, config=cfg)),
        ("request_review", lambda: driver.request_review("org/app", 5, reviewer="alice", config=cfg)),
    ]
    for action_name, fn in actions:
        with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
            fn()
        assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE
        assert exc_info.value.provider == "gitea"
        assert exc_info.value.action == action_name

    # Read-only list_pulls still works in shadow_only mode.
    monkeypatch.setattr(
        protocol_gitea,
        "http_json_request",
        lambda _m, _u, **_kw: (200, [], {}),
    )
    pulls = driver.list_pulls("org/app", config=cfg, token=ResolvedToken("tok"))
    assert pulls == []


def test_repo_config_parses_per_repo_shadow_only_and_rejects_non_boolean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    home = tmp_path / "home"
    wt_home = home / ".agent-worktrees"
    wt_home.mkdir(parents=True)
    (wt_home / "repos.yaml").write_text(
        "repos:\n"
        "  shadow-gh:\n"
        "    url: https://github.com/octo/shadow-repo.git\n"
        "  live-gh:\n"
        "    url: https://github.com/octo/live-repo.git\n"
        "  bad-gh:\n"
        "    url: https://github.com/octo/bad-repo.git\n",
        encoding="utf-8",
    )
    (home / ".shadow-gh").mkdir()
    (home / ".shadow-gh" / "config.yaml").write_text(
        "repos:\n"
        "  shadow-gh:\n"
        "    pr:\n"
        "      provider: github\n"
        "      repository: octo/shadow-repo\n"
        "      shadow_only: true\n",
        encoding="utf-8",
    )
    (home / ".live-gh").mkdir()
    (home / ".live-gh" / "config.yaml").write_text(
        "repos:\n"
        "  live-gh:\n"
        "    pr:\n"
        "      provider: github\n"
        "      repository: octo/live-repo\n",
        encoding="utf-8",
    )
    (home / ".bad-gh").mkdir()
    (home / ".bad-gh" / "config.yaml").write_text(
        "repos:\n"
        "  bad-gh:\n"
        "    pr:\n"
        "      provider: github\n"
        "      repository: octo/bad-repo\n"
        "      shadow_only: 'true'\n",
        encoding="utf-8",
    )

    shadow_cfg = resolve_repo_config("octo/shadow-repo", home=home, worktrees_home=wt_home)
    live_cfg = resolve_repo_config("octo/live-repo", home=home, worktrees_home=wt_home)
    assert shadow_cfg.shadow_only is True
    assert live_cfg.shadow_only is False

    with pytest.raises(ValueError, match="pr.shadow_only must be a boolean"):
        resolve_repo_config("octo/bad-repo", home=home, worktrees_home=wt_home)
    with pytest.raises(ValueError, match="pr.shadow_only must be a boolean"):
        parse_shadow_only_flag(1)


def test_github_and_gitea_review_dry_run_block_in_shadow_only_before_auth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir()
    monkeypatch.setenv("AGENT_PULL_REQUESTS_STATE_ROOT", str(state_root))
    monkeypatch.setenv("AGENT_PULL_REQUESTS_DISABLE_WATCH_AUTOSTART", "1")
    monkeypatch.setattr(cli, "_state_root", lambda: state_root)
    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")

    def forbidden(*_a: Any, **_k: Any) -> Any:
        pytest.fail("shadow_only dry-run must never resolve credentials or issue HTTP")

    monkeypatch.setattr(protocol_github, "resolve_driver_token", forbidden)
    monkeypatch.setattr(protocol_gitea, "resolve_driver_token", forbidden)
    monkeypatch.setattr(protocol_github, "http_json_request", forbidden)
    monkeypatch.setattr(protocol_gitea, "http_json_request", forbidden)

    for argv in (
        ["comment", "--repo", "octo/demo", "--number", "4", "--protocol", "github", "--body", "hi", "--dry-run", "--json"],
        ["review", "--repo", "octo/demo", "--number", "4", "--protocol", "github", "--approve", "--dry-run", "--json"],
        ["resolve-thread", "--repo", "octo/demo", "--number", "4", "--protocol", "github", "--thread", "PRRT_1", "--dry-run", "--json"],
        ["comment", "--repo", "org/app", "--number", "4", "--protocol", "gitea", "--api-base", "https://gitea.example", "--body", "hi", "--dry-run", "--json"],
        ["review", "--repo", "org/app", "--number", "4", "--protocol", "gitea", "--api-base", "https://gitea.example", "--approve", "--dry-run", "--json"],
        ["merge", "--repo", "octo/demo", "--number", "4", "--protocol", "github", "--now", "--dry-run", "--json"],
    ):
        rc = cli.main(argv)
        assert rc == 1
        err = json.loads(capsys.readouterr().out)
        assert err["ok"] is False and err["dry_run"] is True
        assert SHADOW_ONLY_ERROR_CODE in err["error"]


def test_comment_write_config_parse_accepts_and_validates_shadow_only() -> None:
    from agent_pull_requests.repository_stale_comments import (
        CommentWriteConfig,
        StaleReminderTargetConfig,
    )

    assert CommentWriteConfig.parse({}).shadow_only is False
    assert CommentWriteConfig.parse({"shadow_only": False}).shadow_only is False
    assert CommentWriteConfig.parse({"shadow_only": True}).shadow_only is True
    target = StaleReminderTargetConfig.parse(
        {"comments": {"shadow_only": True}}, provider="github",
    )
    assert target.comments.shadow_only is True
    with pytest.raises(ValueError, match="shadow_only"):
        CommentWriteConfig.parse({"shadow_only": "yes"})


@pytest.mark.parametrize("mode", ["env", "config"])
def test_create_new_dry_run_blocks_before_auth_and_list_pulls_while_no_open_works(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    import argparse

    from agent_pull_requests.standalone_dry_run import execute_create_dry_run

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    cfg = _gh_cfg(shadow_only=(mode == "config"))

    class _ForbidDriver:
        shadow_only = False

        def resolve_token(self, _cfg: Any) -> Any:
            pytest.fail("create --new --dry-run must refuse before resolve_token")

        def list_pulls(self, *_a: Any, **_k: Any) -> Any:
            pytest.fail("create --new --dry-run must refuse before list_pulls")

    args_new = argparse.Namespace(
        command="create",
        repo="octo/demo",
        new=True,
        no_open=False,
        draft=False,
        dry_run=True,
    )
    with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
        execute_create_dry_run(
            args_new,
            driver=_ForbidDriver(),
            repo="octo/demo",
            head="feat/x",
            base="main",
            eff_title="T",
            eff_body="B",
            explicit_head="feat/x",
            config=cfg,
            cwd=tmp_path,
            worktree_id=None,
            source_head_sha="a" * 40,
            peer_prefix=None,
        )
    assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE
    assert exc_info.value.action == "create_pull"
    assert exc_info.value.provider == "github"

    # --no-open remains non-publishing and unblocked in shadow_only mode.
    args_no_open = argparse.Namespace(
        command="create",
        repo="octo/demo",
        new=True,
        no_open=True,
        draft=False,
        dry_run=True,
    )
    rc = execute_create_dry_run(
        args_no_open,
        driver=_ForbidDriver(),
        repo="octo/demo",
        head="feat/x",
        base="main",
        eff_title="T",
        eff_body="B",
        explicit_head="feat/x",
        config=cfg,
        cwd=tmp_path,
        worktree_id=None,
        source_head_sha="a" * 40,
        peer_prefix=None,
    )
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] is True
    assert plan["steps"][0]["prerequisites"]["no_open"] is True


@pytest.mark.parametrize("command", ["comment", "review"])
@pytest.mark.parametrize("source", ["local-repo-config", "explicit-config-file", "peer-capability"])
def test_native_feedback_enforces_shadow_only_even_against_older_worktrees_peer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    source: str,
) -> None:
    import argparse

    from agent_pull_requests import native_author, native_feedback, repo_config

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    head = "a" * 40
    config_file: str | None = None
    if source == "explicit-config-file":
        cfg_path = tmp_path / "worker.yaml"
        cfg_path.write_text(
            "repo_name: pr-worker\n"
            "repos:\n"
            "  pr-worker:\n"
            "    pr:\n"
            "      provider: github\n"
            "      repository: octo/demo\n"
            "      shadow_only: true\n",
            encoding="utf-8",
        )
        config_file = str(cfg_path)

    # Mocked older Worktrees peer omits "shadow_only" from capabilities when source != peer-capability.
    caps: dict[str, Any] = {
        "schema": "agent-worktrees.pr-author-capabilities",
        "version": 1,
        "repo": "octo/demo",
        "provider": "github",
        "operations": {
            "comment-post": True,
            "review-submit": True,
            "worker-policy-config": True,
        },
    }
    if source == "peer-capability":
        caps["shadow_only"] = True

    monkeypatch.setattr(native_author, "capability", lambda *_a, **_k: caps)
    monkeypatch.setattr(
        repo_config,
        "resolve_repo_config",
        lambda *_a, **_k: _gh_cfg(shadow_only=(source == "local-repo-config")),
    )
    monkeypatch.setattr(
        native_feedback,
        "run_command",
        lambda *_a, **_k: pytest.fail("shadow_only must refuse before invoking Worktrees subprocess"),
    )

    args = argparse.Namespace(
        command=command,
        repo="octo/demo",
        number=7,
        expected_head=head,
        operation_id="op-shadow-fb",
        event="APPROVED" if command == "review" else "",
        body="note",
        body_file=None,
        config=config_file,
        claimant_dir=None,
    )
    with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
        native_feedback.run(args, ["agent-worktrees"])
    assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE
    assert exc_info.value.provider == "github"


@pytest.mark.parametrize("mode", ["env", "config"])
def test_live_standalone_create_blocks_before_ledger_auth_and_push_while_no_open_works(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    import argparse

    from agent_pull_requests import standalone_create_merge
    from agent_pull_requests.cli_idempotency import IdempotencyLedger

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    state_root = tmp_path / "state"
    state_root.mkdir()
    monkeypatch.setenv("AGENT_PULL_REQUESTS_STATE_ROOT", str(state_root))
    cfg = _gh_cfg(shadow_only=(mode == "config"))

    class _ForbidDriver:
        shadow_only = False

        def list_pulls(self, *_a: Any, **_k: Any) -> Any:
            pytest.fail("shadow_only live create must not call list_pulls")

        def create_pull(self, *_a: Any, **_k: Any) -> Any:
            pytest.fail("shadow_only live create must not call create_pull")

        def resolve_token(self, *_a: Any, **_k: Any) -> Any:
            pytest.fail("shadow_only live create must not resolve credentials")

    monkeypatch.setattr(
        standalone_create_merge,
        "resolve_target_with_master",
        lambda *_a, **_k: ("octo/demo", None, cfg, None),
    )
    monkeypatch.setattr(
        standalone_create_merge, "get_protocol_driver", lambda _proto: _ForbidDriver(),
    )
    monkeypatch.setattr(
        standalone_create_merge, "validate_checkout_push_binding", lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        standalone_create_merge, "resolve_active_tracked_pr_entry", lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        standalone_create_merge, "current_git_branch", lambda _cwd: "feat/shadow-test",
    )
    monkeypatch.setattr(
        standalone_create_merge, "current_git_head_sha", lambda _cwd: "a" * 40,
    )
    monkeypatch.setattr(
        standalone_create_merge,
        "git_push_branch",
        lambda *_a, **_k: pytest.fail("shadow_only live create must not push commits"),
    )
    monkeypatch.setattr(
        IdempotencyLedger,
        "acquire_or_wait",
        lambda *_a, **_k: pytest.fail("shadow_only live create must not reserve ledger retry key"),
    )

    args_create = argparse.Namespace(
        command="create",
        repo="octo/demo",
        title="Shadow create",
        body="Body",
        body_file=None,
        head=None,
        base="main",
        branch="feat/shadow-test",
        topic=None,
        draft=False,
        new=True,
        no_open=False,
        dry_run=False,
        key="k-shadow-create",
        json=True,
        cwd=str(tmp_path),
        project=None,
        claimant_dir=None,
        allow_mentions=False,
        no_attribution=True,
        confirm_fork=False,
    )
    rc = standalone_create_merge.run_create(args_create, state_root=state_root)
    assert rc == 1
    err = json.loads(capsys.readouterr().out)
    assert SHADOW_ONLY_ERROR_CODE in err["error"]
    assert "create_pull" in err["error"]

    # --no-open branch-only push remains unblocked in shadow_only mode.
    pushed: list[str] = []

    def _fake_push(branch: str, **_kw: Any) -> dict[str, str]:
        pushed.append(branch)
        return {"branch": branch, "head_sha": "a" * 40}

    monkeypatch.setattr(standalone_create_merge, "git_push_branch", _fake_push)
    args_no_open = argparse.Namespace(**{**vars(args_create), "no_open": True, "key": ""})
    rc_no_open = standalone_create_merge.run_create(args_no_open, state_root=state_root)
    assert rc_no_open == 0
    out_no_open = json.loads(capsys.readouterr().out)
    assert out_no_open["pr_opened"] is False
    assert pushed == ["feat/shadow-test"]


@pytest.mark.parametrize("mode", ["env", "config"])
@pytest.mark.parametrize("protocol", ["github", "azure-devops"])
def test_live_standalone_review_comment_close_block_before_expected_head_readback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    protocol: str,
) -> None:
    import argparse

    from agent_pull_requests import standalone_mutations

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    state_root = tmp_path / "state"
    state_root.mkdir()
    monkeypatch.setenv("AGENT_PULL_REQUESTS_STATE_ROOT", str(state_root))
    cfg = _ado_cfg(shadow_only=(mode == "config")) if protocol == "azure-devops" else _gh_cfg(shadow_only=(mode == "config"))
    repo = cfg.repo

    class _ForbidReadbackDriver:
        shadow_only = False

        def get_snapshot(self, *_a: Any, **_k: Any) -> Any:
            pytest.fail("shadow_only must refuse before _verify_expected_head / get_snapshot")

        def submit_review(self, *_a: Any, **_k: Any) -> Any:
            pytest.fail("shadow_only must refuse before submit_review")

        def post_comment(self, *_a: Any, **_k: Any) -> Any:
            pytest.fail("shadow_only must refuse before post_comment")

        def close_pull(self, *_a: Any, **_k: Any) -> Any:
            pytest.fail("shadow_only must refuse before close_pull")

    monkeypatch.setattr(
        standalone_mutations,
        "resolve_pr_target_with_master",
        lambda *_a, **_k: (repo, 5, cfg, None),
    )
    monkeypatch.setattr(
        standalone_mutations, "get_protocol_driver", lambda _proto: _ForbidReadbackDriver(),
    )
    monkeypatch.setattr(
        protocol_github,
        "resolve_driver_token",
        lambda *_a, **_k: pytest.fail("shadow_only must not resolve GitHub token"),
    )
    monkeypatch.setattr(
        protocol_azure_devops,
        "resolve_driver_token",
        lambda *_a, **_k: pytest.fail("shadow_only must not resolve ADO token"),
    )

    review_args = argparse.Namespace(
        command="review",
        repo=repo,
        number=5,
        event="APPROVED",
        body="lgtm",
        body_file=None,
        comments_file=None,
        expected_head="a" * 40,
        dry_run=False,
        json=True,
        allow_mentions=False,
    )
    assert standalone_mutations.run_review(review_args, state_root=state_root) == 1
    rev_err = json.loads(capsys.readouterr().out)
    assert SHADOW_ONLY_ERROR_CODE in rev_err["error"]
    if protocol == "azure-devops":
        assert "vote=10" in rev_err["error"]

    comment_args = argparse.Namespace(
        command="comment",
        repo=repo,
        number=5,
        body="hello",
        body_file=None,
        path=None,
        line=None,
        end_line=None,
        side=None,
        thread=None,
        expected_head="a" * 40,
        dry_run=False,
        json=True,
        allow_mentions=False,
    )
    assert standalone_mutations.run_comment(comment_args, state_root=state_root) == 1
    com_err = json.loads(capsys.readouterr().out)
    assert SHADOW_ONLY_ERROR_CODE in com_err["error"]

    close_args = argparse.Namespace(
        command="close",
        repo=repo,
        number=5,
        confirm=True,
        comment="closing",
        comment_file=None,
        expected_head="a" * 40,
        dry_run=False,
        json=True,
        allow_mentions=False,
    )
    assert standalone_mutations.run_close_or_abandon(close_args, state_root=state_root) == 1
    close_err = json.loads(capsys.readouterr().out)
    assert SHADOW_ONLY_ERROR_CODE in close_err["error"]


def test_live_standalone_review_and_comment_preserve_expected_head_when_shadow_only_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse
    from types import SimpleNamespace

    from agent_pull_requests import standalone_mutations

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    state_root = tmp_path / "state"
    state_root.mkdir()
    live_cfg = _gh_cfg(shadow_only=False)
    snapshots_called: list[int] = []

    class _HeadMismatchDriver:
        shadow_only = False

        def get_snapshot(self, _repo: str, number: int, **_k: Any) -> Any:
            snapshots_called.append(number)
            return SimpleNamespace(head_sha="b" * 40)

        def submit_review(self, *_a: Any, **_k: Any) -> Any:
            pytest.fail("expected_head mismatch must still block submit_review when live")

        def post_comment(self, *_a: Any, **_k: Any) -> Any:
            pytest.fail("expected_head mismatch must still block post_comment when live")

    monkeypatch.setattr(
        standalone_mutations,
        "resolve_pr_target_with_master",
        lambda *_a, **_k: ("octo/demo", 5, live_cfg, None),
    )
    monkeypatch.setattr(
        standalone_mutations, "get_protocol_driver", lambda _proto: _HeadMismatchDriver(),
    )

    review_args = argparse.Namespace(
        command="review",
        repo="octo/demo",
        number=5,
        event="APPROVED",
        body="lgtm",
        body_file=None,
        comments_file=None,
        expected_head="a" * 40,
        dry_run=False,
        json=True,
        allow_mentions=False,
    )
    assert standalone_mutations.run_review(review_args, state_root=state_root) == 2
    rev_err = json.loads(capsys.readouterr().out)
    assert "head SHA mismatch" in rev_err["error"]

    comment_args = argparse.Namespace(
        command="comment",
        repo="octo/demo",
        number=5,
        body="hi",
        body_file=None,
        path=None,
        line=None,
        end_line=None,
        side=None,
        thread=None,
        expected_head="a" * 40,
        dry_run=False,
        json=True,
        allow_mentions=False,
    )
    assert standalone_mutations.run_comment(comment_args, state_root=state_root) == 2
    com_err = json.loads(capsys.readouterr().out)
    assert "head SHA mismatch" in com_err["error"]
    assert snapshots_called == [5, 5]
