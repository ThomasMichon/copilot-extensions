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
