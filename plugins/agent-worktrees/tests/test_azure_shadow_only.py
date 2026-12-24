"""Regression tests proving AGENT_PULL_REQUESTS_SHADOW_ONLY blocks all agent-worktrees ADO writes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import pr_reviewer_ops
from agent_worktrees.providers import azure_devops as azure_devops_mod
from agent_worktrees.providers.azure_devops import AzureDevOpsProvider
from agent_worktrees.providers.azure_owned_review import (
    ADO_VERDICT_VOTES,
    SHADOW_ONLY_ENV,
    SHADOW_ONLY_ERROR_CODE,
    AdoReviewContext,
    NativeReviewResponse,
    ShadowOnlyMutationBlockedError,
)
from agent_worktrees.providers.azure_review_transport import ado_review_context_factory


def _scope() -> dict[str, Any]:
    return {
        "provider": "azure-devops",
        "endpoint": "https://dev.azure.com/example",
        "project_id": "11111111-1111-1111-1111-111111111111",
        "repository_id": "22222222-2222-2222-2222-222222222222",
        "number": 42,
        "principal_id": "33333333-3333-3333-3333-333333333333",
    }


class _CredRef:
    pass


@pytest.mark.parametrize(("verdict", "expected_vote"), list(ADO_VERDICT_VOTES.items()))
def test_ado_review_context_perform_blocks_all_five_votes_in_shadow_only(
    monkeypatch: pytest.MonkeyPatch, verdict: str, expected_vote: int,
) -> None:
    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    cred = _CredRef()

    def forbidden_request(*_args: Any, **_kwargs: Any) -> NativeReviewResponse:
        pytest.fail("shadow_only must block before transport request")

    ctx = AdoReviewContext(
        _scope(),
        request=forbidden_request,
        credential_binding=lambda: cred,
        checkpoint=lambda: None,
        review_check=lambda *_a, **_kw: None,
    )
    ctx.remaining = lambda: 30.0
    operation = {
        "intent": {"scope": _scope(), "operation_id": "op-1"},
        "intent_id": "a" * 64,
    }
    with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
        ctx.perform(operation, {"id": "a1", "kind": "verdict", "verdict": verdict})
    assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE
    assert exc_info.value.vote == expected_vote


@pytest.mark.parametrize("action", [
    {"id": "c1", "kind": "comment", "body": "Shadow comment"},
    {"id": "r1", "kind": "reply", "thread_id": 10, "body": "Shadow reply"},
    {"id": "e1", "kind": "edit_owned_comment", "thread_id": 10, "comment_id": 1, "body": "Edit"},
])
def test_ado_review_context_perform_and_call_block_writes_but_allow_get(
    monkeypatch: pytest.MonkeyPatch, action: dict[str, Any],
) -> None:
    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    cred = _CredRef()
    seen: list[str] = []

    def transport(method: str, *_args: Any, **_kwargs: Any) -> NativeReviewResponse:
        if method != "GET":
            pytest.fail("shadow_only must block non-GET transport calls")
        seen.append(method)
        return NativeReviewResponse(status=200, body={"ok": True})

    ctx = AdoReviewContext(
        _scope(),
        request=transport,
        credential_binding=lambda: cred,
        checkpoint=lambda: None,
        review_check=lambda *_a, **_kw: None,
    )
    ctx.remaining = lambda: 30.0
    operation = {
        "intent": {"scope": _scope(), "operation_id": "op-2"},
        "intent_id": "b" * 64,
    }
    with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
        ctx.perform(operation, action)
    assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE

    with pytest.raises(ShadowOnlyMutationBlockedError):
        ctx.call("POST", ctx.reader.base + "/threads?api-version=7.1", {"status": 1})

    # GET reads remain allowed.
    resp = ctx.call("GET", ctx.reader.base + "?api-version=7.1", None)
    assert resp.status == 200 and seen == ["GET"]


def test_ado_review_context_factory_blocks_before_credential_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(root / "fleet-manager" / "src"))
    from fleet_manager.gateway_contract import ReviewScope

    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    scope = _scope()
    review = ReviewScope(
        api_base=scope["endpoint"],
        repository="Project/repository",
        project_id=scope["project_id"],
        repository_id=scope["repository_id"],
        number=scope["number"],
        principal_id=scope["principal_id"],
        actions=("comment", "verdict"),
        authentication="bearer",
    )

    def forbidden_credentials() -> Any:
        pytest.fail("shadow_only must block BEFORE credential_source() is invoked")

    with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
        ado_review_context_factory(
            scope,
            review=review,
            credential_source=forbidden_credentials,
            source="test",
            account="ado-reader",
            audience="ado",
            checkpoint=lambda _m: None,
            review_check=lambda *_a, **_kw: None,
        )
    assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE


def test_azure_devops_provider_and_pr_reviewer_ops_block_before_auth_or_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    provider = AzureDevOpsProvider()

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("shadow_only must block before auth lookup, HTTP, or az CLI")

    monkeypatch.setattr(provider, "_auth_header", forbidden)
    monkeypatch.setattr(provider, "_rest_call", forbidden)
    monkeypatch.setattr(azure_devops_mod, "run_cli", forbidden)

    with pytest.raises(ShadowOnlyMutationBlockedError) as c_exc:
        provider.post_comment("Project/repository", 42, "hello", api_base="https://dev.azure.com/example")
    assert c_exc.value.code == SHADOW_ONLY_ERROR_CODE

    for ev in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED", "WAITING_FOR_AUTHOR", "REJECTED"):
        with pytest.raises(ShadowOnlyMutationBlockedError) as r_exc:
            provider.submit_review(
                "Project/repository", 42, event=ev, body="note", api_base="https://dev.azure.com/example",
            )
        assert r_exc.value.code == SHADOW_ONLY_ERROR_CODE

    # pr-comment and pr-review fail closed BEFORE account_token_for_slug!
    class _ActivePR:
        number = 42

    class _FakePRPolicy:
        pass

    class _FakeDefaultRepo:
        pr = _FakePRPolicy()

    class _FakeConfig:
        default_repo = _FakeDefaultRepo()

    monkeypatch.setattr(
        pr_reviewer_ops,
        "_resolve_active_pr",
        lambda _wid, _cfg: (
            {"worktree": "wt-1"},
            _ActivePR(),
            "azure-devops",
            "Project/repository",
            "https://dev.azure.com/example",
            _FakeConfig(),
            None,
        ),
    )
    from agent_worktrees import providers as providers_pkg
    monkeypatch.setattr(providers_pkg, "account_token_for_slug", forbidden)

    c_res = pr_reviewer_ops.pr_comment("wt-1", "shadow comment")
    assert SHADOW_ONLY_ERROR_CODE in c_res["error"]

    r_res = pr_reviewer_ops.pr_review("wt-1", event="APPROVED", body="shadow verdict")
    assert SHADOW_ONLY_ERROR_CODE in r_res["error"]


def test_azure_devops_provider_remaining_mutations_and_rest_backstop_block_in_shadow_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Callable
    from agent_worktrees.providers.base import PRScope

    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    provider = AzureDevOpsProvider()

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("shadow_only must block before auth lookup, HTTP, or az CLI")

    monkeypatch.setattr(provider, "_auth_header", forbidden)
    monkeypatch.setattr(azure_devops_mod, "run_cli", forbidden)

    scope = PRScope(
        repo="Project/repository",
        head="feature",
        base="main",
        title="Test PR",
        body="Body",
        api_base="https://dev.azure.com/example",
    )
    mutations: tuple[Callable[[], Any], ...] = (
        lambda: provider.create_pull(scope),
        lambda: provider.publish_source_marker(
            "Project/repository", 42, "<!-- marker -->", api_base="https://dev.azure.com/example",
        ),
        lambda: provider.resolve_threads(
            "Project/repository", 42, api_base="https://dev.azure.com/example", thread_ids=(7,),
        ),
        lambda: provider.request_auto_complete(
            "Project/repository", 42, api_base="https://dev.azure.com/example",
        ),
        lambda: provider.update_pull_metadata(
            "Project/repository", 42, title="New", api_base="https://dev.azure.com/example",
        ),
        lambda: provider.add_publication_labels(
            "Project/repository", 42, ("lbl",), api_base="https://dev.azure.com/example",
        ),
        lambda: provider.resolve_selected_thread(
            "Project/repository", 42, 7, api_base="https://dev.azure.com/example",
        ),
        lambda: provider.reopen_selected_thread(
            "Project/repository", 42, 7, api_base="https://dev.azure.com/example",
        ),
        lambda: provider.ready_pull(
            "Project/repository", 42, api_base="https://dev.azure.com/example",
        ),
        lambda: provider._rest_call(
            "POST", "https://dev.azure.com/example/_apis/test", "Authorization: Bearer x", "{}",
        ),
        lambda: provider._rest_call(
            "PATCH", "https://dev.azure.com/example/_apis/test", "Authorization: Bearer x", "{}",
        ),
        lambda: provider._rest_call(
            "PUT", "https://dev.azure.com/example/_apis/test", "Authorization: Bearer x", "{}",
        ),
    )
    for fn in mutations:
        with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
            fn()
        assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE

    # GET reads through _rest_call remain allowed.
    class _OkProc:
        returncode = 0
        stdout = '{"ok":true}\n200'
        stderr = ""

    monkeypatch.setattr(azure_devops_mod, "run_cli", lambda *_a, **_kw: _OkProc())
    status, body = provider._rest_call(
        "GET", "https://dev.azure.com/example/_apis/test", "Authorization: Bearer x",
    )
    assert status == 200 and body == '{"ok":true}'


def test_pr_remediation_cli_and_ado_mutator_write_block_in_shadow_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json
    from types import SimpleNamespace
    from agent_worktrees import pr_config, pr_read_context, pr_remediation_cli, providers as providers_pkg
    from agent_worktrees.providers.azure_remediation import AdoMutator

    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    text_file = tmp_path / "reply.txt"
    text_file.write_text("shadow reply", encoding="utf-8")

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("shadow_only must block before credential acquisition, remediator, or HTTP")

    monkeypatch.setattr(pr_read_context, "load_read_config", lambda _p=None: SimpleNamespace())
    monkeypatch.setattr(
        pr_config,
        "resolve_repo_config_for_slug",
        lambda _c, _r: SimpleNamespace(
            resolved=True,
            error="",
            repo_config=SimpleNamespace(
                pr=SimpleNamespace(provider="azure-devops", api_base="https://dev.azure.com/example"),
            ),
        ),
    )
    monkeypatch.setattr(providers_pkg, "account_token_for_slug", forbidden)

    rc_reply = pr_remediation_cli.dispatch(
        [
            "reply",
            "Project/repository",
            "42",
            "--thread",
            "7",
            "--text-file",
            str(text_file),
            "--expected-thread",
            "sha256:" + "a" * 64,
            "--idempotency-key",
            "k1",
            "--json",
        ],
        remediator_factory=forbidden,
    )
    assert rc_reply == 2
    reply_doc = json.loads(capsys.readouterr().out)
    assert SHADOW_ONLY_ERROR_CODE in reply_doc["error"]

    rc_requeue = pr_remediation_cli.dispatch(
        [
            "requeue",
            "Project/repository",
            "42",
            "--policy",
            "10",
            "--reason",
            "flaky",
            "--expected-head",
            "a" * 40,
            "--json",
        ],
        remediator_factory=forbidden,
    )
    assert rc_requeue == 2
    requeue_doc = json.loads(capsys.readouterr().out)
    assert SHADOW_ONLY_ERROR_CODE in requeue_doc["error"]

    # Direct AdoMutator._write sink fails closed before opener.open().
    mutator = AdoMutator.__new__(AdoMutator)
    mutator.deadline = 999_999_999.0
    mutator.clock = lambda: 1.0
    mutator._authorization = "Bearer unused"
    mutator.opener = SimpleNamespace(open=forbidden)
    with pytest.raises(ShadowOnlyMutationBlockedError) as w_exc:
        mutator._write("POST", "https://dev.azure.com/example/_apis/test", {"status": 1})
    assert w_exc.value.code == SHADOW_ONLY_ERROR_CODE


def test_shadow_only_error_inherits_permanent_provider_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.providers.base import ProviderError, PRScope

    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    err = ShadowOnlyMutationBlockedError("create_pull")
    assert isinstance(err, ProviderError)
    assert err.transient is False
    assert err.code == SHADOW_ONLY_ERROR_CODE

    provider = AzureDevOpsProvider()
    scope = PRScope(
        repo="Project/repository",
        head="feature",
        base="main",
        title="Test PR",
        body="Body",
        api_base="https://dev.azure.com/example",
    )
    caught: ProviderError | None = None
    try:
        provider.create_pull(scope)
    except ProviderError as exc:
        caught = exc
    assert isinstance(caught, ShadowOnlyMutationBlockedError)
    assert caught.transient is False


def test_pr_comment_and_pr_review_block_before_reconcile_with_real_resolver(
    pr_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from agent_worktrees import pr_ops, providers as providers_pkg
    from agent_worktrees.pr_contract import PRDiff
    from agent_worktrees.providers.base import PullResult

    config, wid, _wt, _ = pr_repo
    ado_pr_cfg = replace(
        config.default_repo.pr,
        provider="azure-devops",
        api_base="https://dev.azure.com/example",
    )
    ado_repo_cfg = replace(config.default_repo, pr=ado_pr_cfg)
    repo_key = next(iter(config.repos))
    ado_config = replace(config, repos={**config.repos, repo_key: ado_repo_cfg})
    pr_ops.set_pr(wid, number=42, state="open", provider="azure-devops")
    from agent_worktrees import config as cfg, tracking
    rec_init = pr_ops._load_record_or_none(wid)
    assert rec_init is not None
    active_init = rec_init.active_pr()
    assert active_init is not None
    active_init.repo = "Project/repository"
    tracking.save_record(rec_init, cfg.tracking_dir() / f"{wid}.yaml")

    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("shadow_only must refuse before reconciliation, credential lookup, or get_pull")

    monkeypatch.setattr(providers_pkg, "get_provider", forbidden)
    monkeypatch.setattr(providers_pkg, "account_token_for_slug", forbidden)
    monkeypatch.setattr(AzureDevOpsProvider, "get_pull", forbidden)
    monkeypatch.setattr(AzureDevOpsProvider, "_auth_header", forbidden)

    # Real _resolve_active_pr() is NOT monkeypatched: both pr_comment and pr_review must refuse
    # before reconciliation touches credentials or provider.get_pull().
    c_res = pr_reviewer_ops.pr_comment(wid, "shadow comment", config=ado_config)
    assert c_res["worktree_id"] == wid
    assert c_res["has_pr"] is True
    assert c_res["number"] == 42
    assert SHADOW_ONLY_ERROR_CODE in c_res["error"]

    for ev in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED", "WAITING_FOR_AUTHOR", "REJECTED"):
        r_res = pr_reviewer_ops.pr_review(wid, event=ev, body="shadow verdict", config=ado_config)
        assert r_res["worktree_id"] == wid
        assert r_res["has_pr"] is True
        assert r_res["number"] == 42
        assert r_res["event"] == ev
        assert SHADOW_ONLY_ERROR_CODE in r_res["error"]

    # Also verify preflight works when PRRecord.provider is unset (inherited from repo config).
    record = pr_ops._load_record_or_none(wid)
    assert record is not None
    active = record.active_pr()
    assert active is not None
    active.provider = ""
    tracking.save_record(record, cfg.tracking_dir() / f"{wid}.yaml")
    c_inherited = pr_reviewer_ops.pr_comment(wid, "shadow comment", config=ado_config)
    assert SHADOW_ONLY_ERROR_CODE in c_inherited["error"]
    r_inherited = pr_reviewer_ops.pr_review(wid, event="APPROVED", config=ado_config)
    assert SHADOW_ONLY_ERROR_CODE in r_inherited["error"]

    # Read-only pr_diff remains available under shadow_only mode!
    calls: list[str] = []

    class _ReadOnlyAdoProv:
        name = "azure-devops"

        def get_pull(
            self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        ) -> PullResult:
            calls.append(f"get_pull:{repo}#{number}")
            return PullResult(state="open", number=number, url=f"{api_base}/{repo}/pullrequest/{number}")

        def get_diff(
            self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        ) -> PRDiff:
            calls.append(f"get_diff:{repo}#{number}")
            return PRDiff(diff="diff --git a/a.py b/a.py\n")

    monkeypatch.setattr(providers_pkg, "get_provider", lambda _name: _ReadOnlyAdoProv())
    monkeypatch.setattr(providers_pkg, "account_token_for_slug", lambda _repo, _prcfg: "read-tok")
    d_res = pr_reviewer_ops.pr_diff(wid, config=ado_config)
    assert d_res["has_pr"] is True
    assert d_res["supported"] is True
    assert d_res["diff"] == "diff --git a/a.py b/a.py\n"
    assert "error" not in d_res
    assert calls == ["get_pull:Project/repository#42", "get_diff:Project/repository#42"]


def test_historical_ado_association_does_not_block_active_github_pr_in_shadow_only(
    pr_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from agent_worktrees import config as cfg, pr_ops, providers as providers_pkg, tracking
    from agent_worktrees.providers.base import PullResult

    config, wid, _wt, _ = pr_repo
    gh_pr_cfg = replace(config.default_repo.pr, provider="github", api_base="")
    gh_repo_cfg = replace(config.default_repo, pr=gh_pr_cfg)
    repo_key = next(iter(config.repos))
    gh_config = replace(config, repos={**config.repos, repo_key: gh_repo_cfg})

    # Seed a historical merged ADO PR alongside an active open GitHub PR on the same worktree.
    rec = pr_ops._load_record_or_none(wid)
    assert rec is not None
    rec.prs = [
        tracking.PRRecord(
            number=10,
            repo="Project/legacy-ado",
            state="merged",
            provider="azure-devops",
            opened_at="2026-01-01T00:00:00Z",
        ),
        tracking.PRRecord(
            number=77,
            repo="owner/active-gh",
            state="open",
            provider="github",
            opened_at="2026-06-01T00:00:00Z",
        ),
    ]
    tracking.save_record(rec, cfg.tracking_dir() / f"{wid}.yaml")

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    calls: list[str] = []

    class _FakeGitHubProvider:
        name = "github"

        def get_pull(
            self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        ) -> PullResult:
            calls.append(f"get_pull:{repo}#{number}")
            return PullResult(state="open", number=number, url=f"https://github.com/{repo}/pull/{number}")

        def post_comment(
            self, repo: str, number: int, body: str, *, api_base: str = "", token: str | None = None,
        ) -> str:
            calls.append(f"post_comment:{repo}#{number}:{body}")
            return ""

        def submit_review(
            self, repo: str, number: int, *, event: str, body: str = "",
            api_base: str = "", token: str | None = None,
        ) -> str:
            calls.append(f"submit_review:{repo}#{number}:{event}:{body}")
            return ""

    monkeypatch.setattr(providers_pkg, "get_provider", lambda _name: _FakeGitHubProvider())
    monkeypatch.setattr(providers_pkg, "account_token_for_slug", lambda _repo, _prcfg: "gh-tok")

    # With default shadow_only=False on the GitHub repo, active GitHub PR writes succeed even with
    # a historical ADO PR on the same worktree.
    c_res = pr_reviewer_ops.pr_comment(wid, "github comment", config=gh_config)
    assert "error" not in c_res
    assert c_res["has_pr"] is True and c_res["number"] == 77

    r_res = pr_reviewer_ops.pr_review(wid, event="APPROVED", body="lgtm", config=gh_config)
    assert "error" not in r_res
    assert r_res["has_pr"] is True and r_res["number"] == 77 and r_res["event"] == "APPROVED"
    assert "post_comment:owner/active-gh#77:github comment" in calls
    assert "submit_review:owner/active-gh#77:APPROVED:lgtm" in calls

    # When AGENT_PULL_REQUESTS_SHADOW_ONLY=1 is enabled globally, active GitHub PR writes ARE
    # blocked fail-closed across providers.
    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    calls_before = len(calls)
    c_blocked = pr_reviewer_ops.pr_comment(wid, "blocked gh comment", config=gh_config)
    assert SHADOW_ONLY_ERROR_CODE in c_blocked.get("error", "")
    assert "github" in c_blocked.get("error", "")
    r_blocked = pr_reviewer_ops.pr_review(wid, event="APPROVED", body="blocked", config=gh_config)
    assert SHADOW_ONLY_ERROR_CODE in r_blocked.get("error", "")
    assert "github" in r_blocked.get("error", "")
    assert len(calls) == calls_before

    # Active PR with unset provider="" falls back to GitHub repo config -> still blocked under global env.
    rec_unset = pr_ops._load_record_or_none(wid)
    assert rec_unset is not None
    active_unset = rec_unset.active_pr()
    assert active_unset is not None
    active_unset.provider = ""
    tracking.save_record(rec_unset, cfg.tracking_dir() / f"{wid}.yaml")

    c_unset = pr_reviewer_ops.pr_comment(wid, "inherited gh comment", config=gh_config)
    assert SHADOW_ONLY_ERROR_CODE in c_unset.get("error", "")
    r_unset = pr_reviewer_ops.pr_review(wid, event="COMMENTED", body="note", config=gh_config)
    assert SHADOW_ONLY_ERROR_CODE in r_unset.get("error", "")

    # Only historical terminal PRs (most recent is a merged ADO PR) on a GitHub-configured repo
    # yields no-open-PR rather than a shadow_only block!
    rec_hist = pr_ops._load_record_or_none(wid)
    assert rec_hist is not None
    for pr in rec_hist.prs:
        pr.state = "merged"
        if pr.number == 10:
            pr.opened_at = "2026-07-01T00:00:00Z"
    hist_active = rec_hist.active_pr()
    assert hist_active is not None and hist_active.provider == "azure-devops"
    tracking.save_record(rec_hist, cfg.tracking_dir() / f"{wid}.yaml")
    c_hist = pr_reviewer_ops.pr_comment(wid, "no open pr", config=gh_config)
    assert c_hist["has_pr"] is False
    assert SHADOW_ONLY_ERROR_CODE not in c_hist.get("error", "")
    r_hist = pr_reviewer_ops.pr_review(wid, event="APPROVED", body="no open pr", config=gh_config)
    assert r_hist["has_pr"] is False
    assert SHADOW_ONLY_ERROR_CODE not in r_hist.get("error", "")


def test_pr_author_close_blocks_in_shadow_only_without_consuming_operation_id_and_retries_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from agent_worktrees import config as cfg, pr_author_close, providers as providers_pkg
    from agent_worktrees.providers import pr_close_exec

    ado_repo = "ExampleProject/ExampleRepo"
    ado_org = "https://dev.azure.com/example-org"
    head_sha = "a" * 40
    op_id = "op-ado-shadow-retry-1"

    config = cfg.Config(
        srcroot="/tmp",
        machine="host",
        platform="linux",
        repo_name="ado",
        repos={
            "ado": cfg.RepoConfig(
                anchor="/tmp/ado",
                worktree_root="/tmp/ado-wt",
                default_branch="main",
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="azure-devops",
                    repository=ado_repo,
                    api_base=ado_org,
                ),
            ),
        },
    )

    # Step 1: With SHADOW_ONLY enabled, pr-author-close refuses BEFORE credential acquisition,
    # HTTP calls, or ledger consumption — leaving state_dir completely untouched.
    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("shadow_only must refuse pr-author-close before auth, HTTP, or ledger")

    monkeypatch.setattr(providers_pkg, "account_token_for_slug", forbidden)
    monkeypatch.setattr(AzureDevOpsProvider, "_auth_header", forbidden)
    monkeypatch.setattr(AzureDevOpsProvider, "_rest_call", forbidden)
    monkeypatch.setattr(azure_devops_mod, "run_cli", forbidden)

    refused = pr_author_close.close_pull_request(
        config,
        ado_repo,
        42,
        expected_head=head_sha,
        operation_id=op_id,
        confirm=True,
        comment="Closing superseded PR.",
        state_dir=tmp_path,
    )
    assert refused["ok"] is False
    assert refused["provider"] == "azure-devops"
    assert refused["reason"] == "preflight-refused"
    assert SHADOW_ONLY_ERROR_CODE in refused["error"]
    assert refused["actions"] == {
        "comment": {"status": "not-attempted"},
        "close": {"status": "not-attempted"},
    }
    assert list(tmp_path.iterdir()) == []

    # Direct close_azure_devops entrypoint also preflights before ledger consumption.
    direct_refused = pr_close_exec.close_azure_devops(
        AzureDevOpsProvider(),
        ado_repo,
        42,
        expected_head=head_sha,
        operation_id=op_id,
        comment="Closing superseded PR.",
        api_base=ado_org,
        state_dir=tmp_path,
    )
    assert direct_refused["ok"] is False
    assert direct_refused["reason"] == "preflight-refused"
    assert SHADOW_ONLY_ERROR_CODE in direct_refused["error"]
    assert list(tmp_path.iterdir()) == []

    # Step 2: Disable SHADOW_ONLY and retry the EXACT SAME operation_id — close must execute cleanly!
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    monkeypatch.setattr(providers_pkg, "account_token_for_slug", lambda _repo, _policy: "ado-pat")
    monkeypatch.setattr(AzureDevOpsProvider, "_auth_header", lambda _self, _tok: ("Authorization: Basic dG9r", ""))

    pr_status = {"status": "active"}
    writes: list[str] = []

    def fake_rest_call(
        _self: AzureDevOpsProvider,
        method: str,
        url: str,
        _auth_header: str,
        payload: str | None = None,
        **_kwargs: Any,
    ) -> tuple[int, str]:
        if method == "GET" and "/_apis/connectionData" in url:
            return 200, json.dumps({"authorizedUser": {"id": "user-uuid-1"}})
        if method == "GET" and "/pullRequests/42?" in url:
            return 200, json.dumps({
                "pullRequestId": 42,
                "status": pr_status["status"],
                "url": f"{ado_org}/ExampleProject/_git/ExampleRepo/pullrequest/42",
                "repository": {
                    "id": "repo-uuid-1",
                    "name": "ExampleRepo",
                    "project": {"id": "proj-uuid-1", "name": "ExampleProject"},
                },
                "lastMergeSourceCommit": {"commitId": head_sha},
            })
        if method == "POST" and "/pullRequests/42/threads" in url:
            writes.append("comment")
            assert payload is not None
            return 201, json.dumps({"id": 701})
        if method == "PATCH" and "/pullRequests/42?" in url:
            writes.append("close")
            assert json.loads(payload or "{}") == {"status": "abandoned"}
            pr_status["status"] = "abandoned"
            return 200, json.dumps({
                "status": "abandoned",
                "url": f"{ado_org}/ExampleProject/_git/ExampleRepo/pullrequest/42",
            })
        raise AssertionError(f"unexpected ADO REST call: {method} {url}")

    monkeypatch.setattr(AzureDevOpsProvider, "_rest_call", fake_rest_call)

    retried = pr_author_close.close_pull_request(
        config,
        ado_repo,
        42,
        expected_head=head_sha,
        operation_id=op_id,
        confirm=True,
        comment="Closing superseded PR.",
        state_dir=tmp_path,
    )
    assert retried["ok"] is True
    assert retried["reason"] == "confirmed"
    assert retried["actor"] == "user-uuid-1"
    assert retried["actions"] == {
        "comment": {"status": "confirmed"},
        "close": {"status": "confirmed"},
    }
    assert retried["receipt"]["comment"]["thread_id"] == 701
    assert writes == ["comment", "close"]


