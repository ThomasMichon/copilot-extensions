"""Deny-by-construction tests for fail-closed shadow_only ADO mutation fencing."""

from __future__ import annotations

from collections.abc import Callable
import copy
import json
import time
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import protocol_azure_devops, protocol_base
from agent_pull_requests.protocol_azure_devops import AzureDevOpsProtocolDriver
from agent_pull_requests.protocol_base import (
    ADO_NATIVE_VOTE_CODES,
    SHADOW_ONLY_ENV,
    SHADOW_ONLY_ERROR_CODE,
    ShadowOnlyMutationBlockedError,
    is_shadow_only_enabled,
)
from agent_pull_requests.repo_config import ResolvedRepoConfig
from agent_pull_requests.review_executor import execute_review
from agent_pull_requests.review_workspace import _digest, build_generation
from agent_pull_requests.watch_replay_store import ReplayStore

ALL_FIVE_EXECUTOR_VERDICTS: list[tuple[str, int]] = [
    ("REJECTED", -10),
    ("CHANGES_REQUESTED", -10),
    ("WAITING_FOR_AUTHOR", -5),
    ("NO_VOTE", 0),
    ("APPROVED_WITH_SUGGESTIONS", 5),
    ("APPROVED", 10),
]

ALL_FIVE_DRIVER_EVENTS: list[tuple[str, int]] = [
    ("REJECTED", -10),
    ("WAITING_FOR_AUTHOR", -5),
    ("CHANGES_REQUESTED", -5),
    ("NO_VOTE", 0),
    ("COMMENTED", 0),
    ("APPROVED_WITH_SUGGESTIONS", 5),
    ("APPROVED", 10),
]


def _ado_config() -> ResolvedRepoConfig:
    return ResolvedRepoConfig(
        repo="Project/repository",
        protocol="azure-devops",
        perspective="reviewer",
        api_base="https://dev.azure.com/example",
        reviewer="11111111-1111-1111-1111-111111111111",
        source="config",
    )


def _review_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: dict[str, Any],
) -> tuple[ReplayStore, dict[str, Any], dict[str, Any], dict[str, Any]]:
    root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(root / "plugins" / "agent-worktrees" / "src"))
    evidence = json.loads(
        (root / "plugins" / "agent-pull-requests" / "docs" / "review-evidence.example.json")
        .read_text(encoding="utf-8")
    )
    evidence["sections"]["discussions"] = {
        "observed_from": "2026-10-30T00:00:03Z",
        "observed_to": "2026-10-30T00:00:04Z",
        "data": [],
        "complete": True,
        "errors": [],
    }
    evidence["sections"]["changes"]["data"] = []
    generation = build_generation(evidence)["generation"]
    scope = generation["scope"]
    source: dict[str, Any] = {
        "schema": "agent-pull-requests.local-source",
        "version": 1,
        "scope": copy.deepcopy(scope),
        "revision": copy.deepcopy(generation["revision"]),
        "complete": True,
        "errors": [],
        "files": [],
        "workspace_id": "synthetic-source",
    }
    source["id"] = _digest(source)
    attachment: dict[str, Any] = {
        "state": "ready",
        "scope": copy.deepcopy(scope),
        "generation_id": generation["id"],
        "source": source,
    }
    selected: dict[str, Any] = {
        "schema": "agent-pull-requests.review-intent",
        "version": 1,
        "operation_id": f"shadow-op-{action['id']}",
        "scope": copy.deepcopy(scope),
        "generation_id": generation["id"],
        "source_id": source["id"],
        "revision": {k: generation["revision"][k] for k in ("head_sha", "common_sha", "iteration")},
        "actions": [action],
    }
    store = ReplayStore(tmp_path.resolve(), "shadow-owner")
    store.provision()
    store.adopt_review_operations(
        lifecycle_checkpoint=lambda: None, expires_at=int(time.time()) + 600,
    )
    return store, selected, generation, attachment


@pytest.mark.parametrize(("verdict", "expected_vote"), ALL_FIVE_EXECUTOR_VERDICTS)
@pytest.mark.parametrize("via_env", [False, True])
def test_execute_review_shadow_only_blocks_all_five_ado_votes_before_context_or_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    verdict: str,
    expected_vote: int,
    via_env: bool,
) -> None:
    assert expected_vote in ADO_NATIVE_VOTE_CODES
    if via_env:
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    else:
        monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    store, selected, generation, attachment = _review_fixture(
        tmp_path, monkeypatch, {"id": "verdict-1", "kind": "verdict", "verdict": verdict},
    )

    def forbidden_context(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("shadow_only must block before invoking context_factory or any transport/auth")

    with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
        execute_review(
            store,
            selected,
            generation,
            attachment,
            context_factory=forbidden_context,
            checkpoint=lambda: None,
            expires_at=int(time.time()) + 600,
            budget_seconds=10.0,
            shadow_only=not via_env,
        )
    assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE
    assert exc_info.value.vote == expected_vote
    assert SHADOW_ONLY_ERROR_CODE in str(exc_info.value)
    # Zero operations admitted to ReplayStore.
    reviews = store._review_transaction(lambda d: d["reviews"], expires_at=int(time.time()) + 600)
    assert reviews == []


def test_execute_review_shadow_only_blocks_comment_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    store, selected, generation, attachment = _review_fixture(
        tmp_path, monkeypatch, {"id": "comment-1", "kind": "comment", "body": "Shadow test finding"},
    )

    def forbidden_context(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("shadow_only must block comments before invoking context_factory")

    with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
        execute_review(
            store,
            selected,
            generation,
            attachment,
            context_factory=forbidden_context,
            checkpoint=lambda: None,
            expires_at=int(time.time()) + 600,
            budget_seconds=10.0,
            shadow_only=True,
        )
    assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE
    assert exc_info.value.action == "comment"


@pytest.mark.parametrize(("event", "expected_vote"), ALL_FIVE_DRIVER_EVENTS)
@pytest.mark.parametrize("mode", ["ctor", "call", "env"])
def test_ado_driver_shadow_only_blocks_all_five_votes_before_auth_or_http(
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    expected_vote: int,
    mode: str,
) -> None:
    assert expected_vote in ADO_NATIVE_VOTE_CODES
    monkeypatch.setenv("AZURE_DEVOPS_EXT_PAT", "ambient-pat-must-never-be-read")

    def forbidden_token(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("shadow_only must block BEFORE resolve_driver_token / az / PAT lookup")

    def forbidden_http(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("shadow_only must block BEFORE http_json_request")

    monkeypatch.setattr(protocol_azure_devops, "resolve_driver_token", forbidden_token)
    monkeypatch.setattr(protocol_base, "_az_aad_access_token", forbidden_token)
    monkeypatch.setattr(protocol_azure_devops, "http_json_request", forbidden_http)

    if mode == "env":
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
        driver = AzureDevOpsProtocolDriver()
        call_shadow = False
    elif mode == "ctor":
        monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
        driver = AzureDevOpsProtocolDriver(shadow_only=True)
        call_shadow = False
    else:
        monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
        driver = AzureDevOpsProtocolDriver()
        call_shadow = True

    with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
        driver.submit_review(
            "Project/repository",
            42,
            event=event,
            body="shadow review",
            config=_ado_config(),
            shadow_only=call_shadow,
        )
    assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE
    assert exc_info.value.vote == expected_vote


def test_ado_driver_shadow_only_blocks_comments_and_other_mutations_but_allows_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    driver = AzureDevOpsProtocolDriver(shadow_only=True)
    cfg = _ado_config()

    def forbidden_token(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("shadow_only mutation must never resolve credentials")

    def forbidden_http(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("shadow_only mutation must never invoke HTTP")

    monkeypatch.setattr(protocol_azure_devops, "resolve_driver_token", forbidden_token)
    monkeypatch.setattr(protocol_azure_devops, "http_json_request", forbidden_http)

    with pytest.raises(ShadowOnlyMutationBlockedError) as c_exc:
        driver.post_comment("Project/repository", 42, "hello", config=cfg)
    assert c_exc.value.code == SHADOW_ONLY_ERROR_CODE

    mutations: tuple[Callable[[], dict[str, Any]], ...] = (
        lambda: driver.create_pull("Project/repository", head="feat", base="main", title="T", config=cfg),
        lambda: driver.update_pull("Project/repository", 42, title="T2", config=cfg),
        lambda: driver.merge_pull("Project/repository", 42, config=cfg),
        lambda: driver.close_pull("Project/repository", 42, config=cfg),
        lambda: driver.mark_ready("Project/repository", 42, config=cfg),
        lambda: driver.set_thread_resolved("Project/repository", 42, "1", resolved=True, config=cfg),
    )
    for fn in mutations:
        with pytest.raises(ShadowOnlyMutationBlockedError) as m_exc:
            fn()
        assert m_exc.value.code == SHADOW_ONLY_ERROR_CODE

    # Confirm read-only status succeeds even when shadow_only=True.
    monkeypatch.setattr(
        protocol_azure_devops,
        "http_json_request",
        lambda _m, _u, **_kw: (
            200,
            {
                "pullRequestId": 42,
                "status": "active",
                "title": "Read OK",
                "repository": {"name": "repository", "project": {"name": "Project"}},
            },
            {},
        ),
    )
    tok = protocol_base.ResolvedToken(value="tok", auth_kind="bearer")
    status = driver.get_status("Project/repository", 42, config=cfg, token=tok)
    assert status["number"] == 42 and status["state"] == "OPEN"


def test_is_shadow_only_enabled_fails_closed_on_unknown_env_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    assert is_shadow_only_enabled() is False
    assert is_shadow_only_enabled(shadow_only=True) is True
    for falsy in ("0", "false", "FALSE", "no", "off", ""):
        monkeypatch.setenv(SHADOW_ONLY_ENV, falsy)
        assert is_shadow_only_enabled() is False
    for truthy in ("1", "true", "yes", "enabled", "unexpected"):
        monkeypatch.setenv(SHADOW_ONLY_ENV, truthy)
        assert is_shadow_only_enabled() is True


def test_stale_reminder_ado_comments_fail_closed_before_credentials_or_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from agent_pull_requests.repository_contract import RepositoryIdentity
    from agent_pull_requests.repository_projection import RepositoryProjection
    from agent_pull_requests.repository_stale_comments import (
        CommentWriteConfig,
        ForgeCommentClient,
        StaleReminderRunner,
        StaleReminderTargetConfig,
    )
    from agent_pull_requests.repository_stale_reminders import StaleReminderPolicy
    from agent_pull_requests.watch_provider import decode_snapshot

    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    ado_identity = RepositoryIdentity(
        "ns-stale", "azure-devops", "https://dev.azure.com/example", "ado-reader", "Project/repository",
    )
    gh_identity = RepositoryIdentity(
        "ns-stale", "github", "https://api.github.com", "gh-reader", "owner/repo",
    )
    ado_comment_cfg = CommentWriteConfig(
        enabled=True,
        dry_run=False,
        shadow_only=True,
        credential_command=(sys.executable, "-c", "print('ado-unused')"),
    )
    gh_comment_cfg = CommentWriteConfig(
        enabled=True,
        dry_run=False,
        shadow_only=False,
        credential_command=(sys.executable, "-c", "print('gh-ok')"),
    )

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("shadow_only must block ADO stale-reminder comments before credentials or HTTP")

    # Direct ForgeCommentClient.post_comment still fails closed with ShadowOnlyMutationBlockedError.
    client = ForgeCommentClient(ado_comment_cfg, token_provider=forbidden)
    with pytest.raises(ShadowOnlyMutationBlockedError) as exc_info:
        client.post_comment(ado_identity, 42, "reminder body", marker="<!-- marker -->")
    assert exc_info.value.code == SHADOW_ONLY_ERROR_CODE

    # StaleReminderRunner.process_cycle skips ADO comment delivery non-abortingly (no ADO client
    # constructed, zero credential/HTTP calls), still emits the local ADO durable event, AND
    # continues cleanly to deliver the remaining GitHub candidate!
    now = 1_797_418_800
    store = ReplayStore(
        tmp_path / "stale-store",
        "ns-stale",
        clock=lambda: float(now),
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
        repository_stale_reminders=True,
    )
    store.provision()
    projection = RepositoryProjection(store, (ado_identity, gh_identity))

    def _stale_snap(ident: RepositoryIdentity, num: int) -> Any:
        return decode_snapshot(
            {
                "schema": "agent-worktrees.pr-snapshot",
                "version": 1,
                "provider": ident.provider,
                "api_base": ident.endpoint,
                "repo": ident.repo,
                "pr": num,
                "pr_state": "open",
                "merged": False,
                "head_sha": "a" * 40,
                "base_ref": "main",
                "base_sha": "b" * 40,
                "mergeable": True,
                "checks_state": "success",
                "checks_complete": True,
                "title": f"Stale PR {num}",
                "draft": False,
                "author": "11111111-1111-1111-1111-111111111111",
                "reviews": [
                    {
                        "id": 9,
                        "state": "CHANGES_REQUESTED",
                        "user": "22222222-2222-2222-2222-222222222222",
                        "commit_id": "a" * 40,
                        "dismissed": False,
                        "submitted_at": "2026-12-10T00:00:00Z",
                    }
                ],
                "reviews_complete": True,
                "updated_at": "2026-12-10T00:00:00Z",
            },
            ident.repo,
            num,
        )

    projection.apply(
        {
            ado_identity.key: {"outcome": "complete", "numbers": [42], "pages": 1, "error": ""},
            gh_identity.key: {"outcome": "complete", "numbers": [43], "pages": 1, "error": ""},
        },
        {
            (ado_identity.key, ado_identity.repo, 42): _stale_snap(ado_identity, 42),
            (gh_identity.key, gh_identity.repo, 43): _stale_snap(gh_identity, 43),
        },
        expires_at=now + 600,
    )
    policy = StaleReminderPolicy(thresholds=(("1d", 86400),), not_before=now - 30 * 86400)
    posted_repos: list[str] = []

    class _FakeGHClient(ForgeCommentClient):
        def list_comments(
            self,
            identity: RepositoryIdentity,
            number: int,
            *,
            remaining_budget: Callable[[], float] | None = None,
        ) -> list[dict[str, Any]]:
            assert identity.provider == "github"
            _ = (number, remaining_budget)
            return []

        def post_comment(
            self,
            identity: RepositoryIdentity,
            number: int,
            body: str,
            *,
            marker: str,
            remaining_budget: Callable[[], float] | None = None,
        ) -> dict[str, Any]:
            assert identity.provider == "github"
            _ = (number, body, marker, remaining_budget)
            posted_repos.append(identity.repo)
            return {"id": 9001, "url": "https://github.com/owner/repo/pull/43#issuecomment-9001"}

    def client_factory(cfg: CommentWriteConfig) -> ForgeCommentClient:
        if cfg == ado_comment_cfg:
            pytest.fail("shadow_only must never construct the ADO credential-bearing comment client")
        return _FakeGHClient(cfg, token_provider=forbidden)

    runner = StaleReminderRunner(
        projection,
        {
            ado_identity.key: StaleReminderTargetConfig(policy=policy, comments=ado_comment_cfg),
            gh_identity.key: StaleReminderTargetConfig(policy=policy, comments=gh_comment_cfg),
        },
        comment_client_factory=client_factory,
    )
    summary = runner.process_cycle(expires_at=now + 600)
    assert summary["emitted"] == 2
    assert summary["posted"] == 1
    assert summary["failed"] == 0
    assert posted_repos == ["owner/repo"]

    events = store._review_transaction(lambda d: d["repository_cache"]["events"], expires_at=now + 600)
    ado_events = [
        e for e in events
        if e["kind"] == "stale_reminder_due" and e["target"] == ado_identity.key
    ]
    assert len(ado_events) == 1
    assert ado_events[0]["facts"]["forge_comment_status"] == "disabled"
    assert SHADOW_ONLY_ERROR_CODE in ado_events[0]["facts"]["forge_comment_error"]
