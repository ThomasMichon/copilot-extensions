"""Strictly typed tests for Azure DevOps support in global:pr-reviewer and pr_service_reviewer."""

from __future__ import annotations

from typing import Any

import pytest

from agent_dispatch.pr_reviewer_loops import synthesize_pr_service_reviewer_loop
from agent_dispatch.pr_service_client import (
    PRServiceScope,
    PRServiceUnavailableError,
    target_repo_for_identity,
    validate_identity,
    validate_repo_slug,
)
from agent_dispatch.producers.pr_service_actions import validate_emitter_identity
from agent_dispatch.producers.pr_service_reviewer import (
    _build_task_fields,
    validate_emitter_config,
    validate_evaluator_config,
)
from agent_dispatch.producers.pr_service_reviewer_evaluator import parse_task_pr_reference

REVIEWER_UUID = "11111111-2222-3333-4444-555555555555"
ADO_ENDPOINT = "https://dev.azure.com/exampleorg"
ADO_LEGACY_ENDPOINT = "https://exampleorg.visualstudio.com"
SPACED_REPO = "SharePoint Online/SPO.Core"
SPACED_LANE = "exampleorg.visualstudio.com/SharePoint%20Online/_git/SPO.Core"


@pytest.mark.parametrize(("provider", "repo", "expected"), [
    ("azure-devops", "SharePoint Online/SPO.Core", True),
    ("azure-devops", "Project/repo-name", True),
    ("azure-devops", "Project/repo with spaces", True),
    ("azure-devops", " Project/repo", False),
    ("azure-devops", "Project/repo ", False),
    ("azure-devops", "Project/../repo", False),
    ("azure-devops", "Project/repo#1", False),
    ("azure-devops", "Project/repo%20name", False),
    ("azure-devops", "Project/repo?x=1", False),
    ("azure-devops", "just-one-segment", False),
    ("github", "SharePoint Online/SPO.Core", False),
    ("github", "octocat/hello-world", True),
])
def test_validate_repo_slug_handles_ado_spaces_and_rejects_injection(
    provider: str, repo: str, expected: bool,
) -> None:
    assert validate_repo_slug(repo, provider=provider) is expected


def test_validate_identity_and_target_repo_for_ado_endpoints() -> None:
    raw = {
        "namespace": "pr-master",
        "provider": "azure-devops",
        "endpoint": ADO_LEGACY_ENDPOINT,
        "account": "ado-reader",
        "repo": SPACED_REPO,
    }
    scope = PRServiceScope(
        expected_provider="azure-devops",
        expected_endpoint=ADO_LEGACY_ENDPOINT,
        expected_repo=SPACED_REPO,
    )
    identity = validate_identity(raw, scope)
    assert identity["provider"] == "azure-devops"
    assert identity["repo"] == SPACED_REPO
    assert target_repo_for_identity(identity) == f"exampleorg.visualstudio.com/{SPACED_REPO}"

    modern = {**raw, "endpoint": ADO_ENDPOINT}
    modern_scope = PRServiceScope(
        expected_provider="azure-devops",
        expected_endpoint=ADO_ENDPOINT,
        expected_repo=SPACED_REPO,
    )
    modern_id = validate_identity(modern, modern_scope)
    assert target_repo_for_identity(modern_id) == f"dev.azure.com/exampleorg/{SPACED_REPO}"


def test_emitter_identity_allows_git_remote_ado_lane_when_scope_explicitly_pinned() -> None:
    raw = {
        "namespace": "pr-master",
        "provider": "azure-devops",
        "endpoint": ADO_LEGACY_ENDPOINT,
        "account": "ado-reader",
        "repo": SPACED_REPO,
    }
    pinned = PRServiceScope(
        expected_provider="azure-devops",
        expected_endpoint=ADO_LEGACY_ENDPOINT,
        expected_repo=SPACED_REPO,
    )
    identity = validate_emitter_identity(raw, pinned, SPACED_LANE)
    assert identity["repo"] == SPACED_REPO

    # Fail closed if ADO scope is not explicitly pinned (including omitted provider).
    for unpinned in (
        PRServiceScope(expected_provider="azure-devops"),
        PRServiceScope(),
        PRServiceScope(expected_repo=SPACED_REPO),
    ):
        with pytest.raises(PRServiceUnavailableError):
            validate_identity(raw, unpinned)
        with pytest.raises(PRServiceUnavailableError):
            validate_emitter_identity(raw, unpinned, SPACED_LANE)


def test_ado_emitter_and_evaluator_config_require_explicit_endpoint_and_expected_repo() -> None:
    base_cfg: dict[str, Any] = {
        "target": "spo-core",
        "reviewer": REVIEWER_UUID,
        "provider": "azure-devops",
        "endpoint": ADO_LEGACY_ENDPOINT,
        "expected_repo": SPACED_REPO,
    }
    assert validate_evaluator_config(base_cfg)["provider"] == "azure-devops"
    emitter_cfg = {**base_cfg, "task_label": "review-ado", "dispatch_repo": SPACED_LANE}
    assert validate_emitter_config(emitter_cfg)["dispatch_repo"] == SPACED_LANE

    # Missing endpoint or expected_repo fails closed for azure-devops.
    with pytest.raises(ValueError, match="explicit endpoint and expected_repo"):
        validate_evaluator_config({k: v for k, v in base_cfg.items() if k != "endpoint"})
    with pytest.raises(ValueError, match="explicit endpoint and expected_repo"):
        validate_evaluator_config({k: v for k, v in base_cfg.items() if k != "expected_repo"})

    # Traversal or .git suffix on dispatch_repo rejected.
    with pytest.raises(ValueError, match="canonical host/owner/repo lane"):
        validate_emitter_config({**emitter_cfg, "dispatch_repo": SPACED_LANE + ".git"})
    with pytest.raises(ValueError, match="canonical host/owner/repo lane"):
        validate_emitter_config({**emitter_cfg, "dispatch_repo": "exampleorg.visualstudio.com/../SPO.Core"})


def test_synthesize_pr_service_reviewer_loop_and_task_round_trip_for_ado() -> None:
    loop_decl: dict[str, Any] = {
        "name": "review-spo-core",
        "kind": "reviewer-loop",
        "repo": SPACED_LANE,
        "task_label": "review-spo-core",
        "pr_service": {
            "target": "spo-core",
            "reviewer": REVIEWER_UUID,
            "provider": "azure-devops",
            "endpoint": ADO_LEGACY_ENDPOINT,
            "expected_repo": SPACED_REPO,
        },
        "pool": {
            "body": {
                "type": "headless",
                "charter": "proxy-code-review:proxy-reviewer",
            }
        },
    }
    synthesized = synthesize_pr_service_reviewer_loop(loop_decl)
    emitter_cfg = synthesized["emitter"]["pr_service_reviewer"]
    assert emitter_cfg["provider"] == "azure-devops"
    assert emitter_cfg["dispatch_repo"] == SPACED_LANE
    assert emitter_cfg["expected_repo"] == SPACED_REPO

    identity = {
        "namespace": "pr-master",
        "provider": "azure-devops",
        "endpoint": ADO_LEGACY_ENDPOINT,
        "account": "ado-reader",
        "repo": SPACED_REPO,
    }
    action = {
        "pr": 4242,
        "action": "initial_verdict",
        "reason": "author_create",
        "candidate": {"head": "a" * 40, "base": "b" * 40},
        "cause": {"event_id": "evt-1"},
        "observed_at": 1700000000,
        "expires_at": 1700003600,
    }
    _dedup, _title, fields, payload = _build_task_fields(
        identity, emitter_cfg, action, emitter_id="emitter-spo",
    )
    assert fields["repo"] == SPACED_LANE
    assert fields["payload_ref"] == f"exampleorg.visualstudio.com/{SPACED_REPO}#4242"
    assert payload["repo"] == SPACED_REPO

    scope = PRServiceScope(
        expected_provider="azure-devops",
        expected_endpoint=ADO_LEGACY_ENDPOINT,
        expected_repo=SPACED_REPO,
    )
    parsed = parse_task_pr_reference(fields, scope)
    assert parsed is not None
    assert parsed.pr_number == 4242
    assert parsed.repo == SPACED_REPO
    assert parsed.target_repo == f"exampleorg.visualstudio.com/{SPACED_REPO}"

    # Mismatched payload_ref prefix vs inline target_repo fails closed (even with invalid suffix).
    for bad_ref in (
        "exampleorg.visualstudio.com/Other Project/OtherRepo#4242",
        "exampleorg.visualstudio.com/Other Project/OtherRepo#invalid",
    ):
        tampered = {**fields, "payload_ref": bad_ref}
        assert parse_task_pr_reference(tampered, scope) is None


class _FakeAuditClient:
    def __init__(self, doc: dict[str, Any]) -> None:
        self._doc = doc

    def audit(
        self,
        _target: str,
        *,
        number: int,
        reviewer: str,
        max_age_seconds: int,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        _ = (number, reviewer, max_age_seconds, deadline)
        return dict(self._doc)


def test_evaluator_settles_confirmed_complete_scan_deselection() -> None:
    from agent_dispatch.producers.evaluator import Abandon
    from agent_dispatch.producers.pr_service_reviewer_evaluator import (
        PRServiceReviewerEvaluator,
        check_retained_tasks,
    )
    from agent_dispatch.relevance_evaluation import RelevanceJudgment

    now = 1_700_000_060
    cfg: dict[str, Any] = {
        "target": "spo-core",
        "reviewer": REVIEWER_UUID,
        "provider": "azure-devops",
        "endpoint": ADO_LEGACY_ENDPOINT,
        "expected_repo": SPACED_REPO,
    }
    pull_doc: dict[str, Any] = {
        "outcome": "observed",
        "number": 4242,
        "member": False,
        "observed_at": 1_700_000_000,
        "error": "",
        "facts": {
            "pr_state": "open",
            "merged": False,
            "head_sha": "a" * 40,
            "base_sha": "b" * 40,
        },
    }
    doc = {
        "identity": {
            "namespace": "pr-master",
            "provider": "azure-devops",
            "endpoint": ADO_LEGACY_ENDPOINT,
            "account": "ado-reader",
            "repo": SPACED_REPO,
        },
        "inventory": {
            "outcome": "complete",
            "observed_at": now - 10,
            "error": "",
            "filter_revision": "f" * 64,
        },
        "pull": pull_doc,
    }
    client = _FakeAuditClient(doc)
    task = {
        "task_id": "t-ado-1",
        "payload_ref": f"exampleorg.visualstudio.com/{SPACED_REPO}#4242",
        "payload_inline": (
            '{"reviewer_loop":{"pr_number":4242,"repo":"SharePoint Online/SPO.Core",'
            '"provider":"azure-devops","endpoint":"https://exampleorg.visualstudio.com",'
            '"target_repo":"exampleorg.visualstudio.com/SharePoint Online/SPO.Core"}}'
        ),
    }

    retained = check_retained_tasks(
        cfg,
        [{"snapshot": task}],
        clock=lambda: float(now),
        pr_client=client,  # type: ignore[arg-type]
    )
    assert retained["t-ado-1"]["verdict"] == "obsolete"
    assert "deselected" in retained["t-ado-1"]["reason"]

    evaluator = PRServiceReviewerEvaluator(
        cfg, clock=lambda: float(now), pr_client=client,  # type: ignore[arg-type]
    )
    reconsider = evaluator.evaluate({"type": "task.reconsider", "task": task})
    assert len(reconsider) == 1
    assert isinstance(reconsider[0], RelevanceJudgment)
    assert reconsider[0].verdict == "obsolete"

    submitted = evaluator.evaluate({"type": "task.submitted", "task": task})
    assert len(submitted) == 1
    assert isinstance(submitted[0], Abandon)
    assert "deselected" in (submitted[0].reason or "")


@pytest.mark.parametrize("inv_outcome", ["partial", "unavailable"])
def test_evaluator_never_cancels_on_partial_or_unavailable_inventory(inv_outcome: str) -> None:
    from agent_dispatch.producers.evaluator import NoOp
    from agent_dispatch.producers.pr_service_reviewer_evaluator import (
        PRServiceReviewerEvaluator,
        check_retained_tasks,
    )
    from agent_dispatch.relevance_evaluation import RelevanceJudgment

    now = 1_700_000_060
    cfg: dict[str, Any] = {
        "target": "spo-core",
        "reviewer": REVIEWER_UUID,
        "provider": "azure-devops",
        "endpoint": ADO_LEGACY_ENDPOINT,
        "expected_repo": SPACED_REPO,
    }
    doc = {
        "identity": {
            "namespace": "pr-master",
            "provider": "azure-devops",
            "endpoint": ADO_LEGACY_ENDPOINT,
            "account": "ado-reader",
            "repo": SPACED_REPO,
        },
        "inventory": {"outcome": inv_outcome, "observed_at": now - 10, "error": "page_limit"},
        "pull": {"number": 4242, "outcome": "not_observed"},
    }
    client = _FakeAuditClient(doc)
    task = {
        "task_id": "t-ado-2",
        "payload_ref": f"exampleorg.visualstudio.com/{SPACED_REPO}#4242",
        "payload_inline": (
            '{"reviewer_loop":{"pr_number":4242,"repo":"SharePoint Online/SPO.Core",'
            '"provider":"azure-devops","endpoint":"https://exampleorg.visualstudio.com",'
            '"target_repo":"exampleorg.visualstudio.com/SharePoint Online/SPO.Core"}}'
        ),
    }

    retained = check_retained_tasks(
        cfg,
        [{"snapshot": task}],
        clock=lambda: float(now),
        pr_client=client,  # type: ignore[arg-type]
    )
    assert retained["t-ado-2"]["verdict"] == "unknown"

    evaluator = PRServiceReviewerEvaluator(
        cfg, clock=lambda: float(now), pr_client=client,  # type: ignore[arg-type]
    )
    reconsider = evaluator.evaluate({"type": "task.reconsider", "task": task})
    assert len(reconsider) == 1
    assert isinstance(reconsider[0], RelevanceJudgment)
    assert reconsider[0].verdict == "unknown"

    submitted = evaluator.evaluate({"type": "task.submitted", "task": task})
    assert len(submitted) == 1
    assert isinstance(submitted[0], NoOp)


@pytest.mark.parametrize(("provider", "endpoint", "repo", "lane"), [
    ("github", "https://api.github.com", "owner/repo", "github.com/owner/repo"),
    ("gitea", "https://gitea.example.test", "owner/repo", "gitea.example.test/owner/repo"),
])
def test_evaluator_never_deselects_unfiltered_github_or_gitea_repositories(
    provider: str, endpoint: str, repo: str, lane: str,
) -> None:
    from agent_dispatch.producers.evaluator import NoOp, Reject
    from agent_dispatch.producers.pr_service_reviewer_evaluator import (
        PRServiceReviewerEvaluator,
        check_retained_tasks,
    )
    from agent_dispatch.relevance_evaluation import RelevanceJudgment

    now = 1_700_000_060
    cfg: dict[str, Any] = {
        "target": "unfiltered-repo",
        "reviewer": "reviewer-bot",
        "provider": provider,
        "endpoint": endpoint,
        "expected_repo": repo,
    }
    identity = {
        "namespace": "pr-master",
        "provider": provider,
        "endpoint": endpoint,
        "account": "reviewer-bot",
        "repo": repo,
    }
    task = {
        "task_id": "t-unfiltered-1",
        "payload_ref": f"{lane}#99",
        "payload_inline": (
            f'{{"reviewer_loop":{{"pr_number":99,"repo":"{repo}",'
            f'"provider":"{provider}","endpoint":"{endpoint}","target_repo":"{lane}"}}}}'
        ),
    }

    # Case 1: Unfiltered inventory (no filter_revision) + pull outcome="not_observed"
    # MUST fail closed (unknown / NoOp), NEVER settle as deselected!
    doc_missing = {
        "identity": identity,
        "inventory": {"outcome": "complete", "observed_at": now - 10, "error": ""},
        "pull": {"number": 99, "outcome": "not_observed"},
    }
    client_missing = _FakeAuditClient(doc_missing)
    retained_missing = check_retained_tasks(
        cfg, [{"snapshot": task}], clock=lambda: float(now), pr_client=client_missing,  # type: ignore[arg-type]
    )
    assert retained_missing["t-unfiltered-1"]["verdict"] == "unknown"
    ev_missing = PRServiceReviewerEvaluator(
        cfg, clock=lambda: float(now), pr_client=client_missing,  # type: ignore[arg-type]
    )
    rec_missing = ev_missing.evaluate({"type": "task.reconsider", "task": task})
    assert isinstance(rec_missing[0], RelevanceJudgment) and rec_missing[0].verdict == "unknown"
    sub_missing = ev_missing.evaluate({"type": "task.submitted", "task": task})
    assert isinstance(sub_missing[0], NoOp)

    # Case 2: Unfiltered inventory (no filter_revision) + member=False with unreconciled open facts
    # MUST NOT abandon as deselected (reconciliation may yet confirm merged=True!).
    doc_nonmember_open = {
        "identity": identity,
        "inventory": {"outcome": "complete", "observed_at": now - 10, "error": ""},
        "pull": {
            "outcome": "observed",
            "number": 99,
            "member": False,
            "observed_at": now - 20,
            "error": "",
            "facts": {
                "pr_state": "open",
                "merged": False,
                "head_sha": "a" * 40,
                "base_sha": "b" * 40,
            },
        },
    }
    client_open = _FakeAuditClient(doc_nonmember_open)
    retained_open = check_retained_tasks(
        cfg, [{"snapshot": task}], clock=lambda: float(now), pr_client=client_open,  # type: ignore[arg-type]
    )
    assert retained_open["t-unfiltered-1"]["verdict"] == "needed"
    ev_open = PRServiceReviewerEvaluator(
        cfg, clock=lambda: float(now), pr_client=client_open,  # type: ignore[arg-type]
    )
    sub_open = ev_open.evaluate({"type": "task.submitted", "task": task})
    assert isinstance(sub_open[0], Reject)


def test_evaluator_keeps_reconcile_pending_departure_unknown_until_reconciled() -> None:
    from agent_dispatch.producers.evaluator import Abandon, NoOp
    from agent_dispatch.producers.pr_service_reviewer_evaluator import (
        PRServiceReviewerEvaluator,
        check_retained_tasks,
    )
    from agent_dispatch.relevance_evaluation import RelevanceJudgment

    now = 1_700_000_060
    cfg: dict[str, Any] = {
        "target": "spo-core",
        "reviewer": REVIEWER_UUID,
        "provider": "azure-devops",
        "endpoint": ADO_LEGACY_ENDPOINT,
        "expected_repo": SPACED_REPO,
    }
    base_doc: dict[str, Any] = {
        "identity": {
            "namespace": "pr-master",
            "provider": "azure-devops",
            "endpoint": ADO_LEGACY_ENDPOINT,
            "account": "ado-reader",
            "repo": SPACED_REPO,
        },
        "inventory": {
            "outcome": "complete",
            "observed_at": now - 10,
            "error": "",
            "filter_revision": "f" * 64,
        },
    }
    task = {
        "task_id": "t-ado-pending",
        "payload_ref": f"exampleorg.visualstudio.com/{SPACED_REPO}#4242",
        "payload_inline": (
            '{"reviewer_loop":{"pr_number":4242,"repo":"SharePoint Online/SPO.Core",'
            '"provider":"azure-devops","endpoint":"https://exampleorg.visualstudio.com",'
            '"target_repo":"exampleorg.visualstudio.com/SharePoint Online/SPO.Core"}}'
        ),
    }

    # While reconcile_pending=True, departed PR MUST stay unknown / NoOp (never Abandon!).
    pending_doc = {
        **base_doc,
        "pull": {
            "outcome": "observed",
            "number": 4242,
            "member": False,
            "reconcile_pending": True,
            "observed_at": now - 20,
            "error": "",
            "facts": {
                "pr_state": "open",
                "merged": False,
                "head_sha": "a" * 40,
                "base_sha": "b" * 40,
            },
        },
    }
    pending_client = _FakeAuditClient(pending_doc)
    retained_pending = check_retained_tasks(
        cfg, [{"snapshot": task}], clock=lambda: float(now), pr_client=pending_client,  # type: ignore[arg-type]
    )
    assert retained_pending["t-ado-pending"]["verdict"] == "unknown"
    assert "pr_audit_reconcile_pending" in retained_pending["t-ado-pending"]["reason"]

    ev_pending = PRServiceReviewerEvaluator(
        cfg, clock=lambda: float(now), pr_client=pending_client,  # type: ignore[arg-type]
    )
    rec_pending = ev_pending.evaluate({"type": "task.reconsider", "task": task})
    assert isinstance(rec_pending[0], RelevanceJudgment) and rec_pending[0].verdict == "unknown"
    sub_pending = ev_pending.evaluate({"type": "task.submitted", "task": task})
    assert isinstance(sub_pending[0], NoOp)

    # Evicted pending departure (outcome='reconcile_pending', reconcile_pending=True) MUST also stay
    # unknown / NoOp with pr_audit_reconcile_pending rather than settling as deselected!
    evicted_pending_doc = {
        **base_doc,
        "pull": {
            "number": 4242,
            "outcome": "reconcile_pending",
            "member": False,
            "reconcile_pending": True,
        },
    }
    evicted_client = _FakeAuditClient(evicted_pending_doc)
    retained_evicted = check_retained_tasks(
        cfg, [{"snapshot": task}], clock=lambda: float(now), pr_client=evicted_client,  # type: ignore[arg-type]
    )
    assert retained_evicted["t-ado-pending"]["verdict"] == "unknown"
    assert "pr_audit_reconcile_pending" in retained_evicted["t-ado-pending"]["reason"]
    ev_evicted = PRServiceReviewerEvaluator(
        cfg, clock=lambda: float(now), pr_client=evicted_client,  # type: ignore[arg-type]
    )
    sub_evicted = ev_evicted.evaluate({"type": "task.submitted", "task": task})
    assert isinstance(sub_evicted[0], NoOp)

    # Once post-departure snapshot confirms open and clears reconcile_pending, settle as deselected.
    reconciled_doc = {
        **base_doc,
        "pull": {
            "outcome": "observed",
            "number": 4242,
            "member": False,
            "reconcile_pending": False,
            "observed_at": now - 5,
            "error": "",
            "facts": {
                "pr_state": "open",
                "merged": False,
                "head_sha": "a" * 40,
                "base_sha": "b" * 40,
            },
        },
    }
    reconciled_client = _FakeAuditClient(reconciled_doc)
    retained_done = check_retained_tasks(
        cfg, [{"snapshot": task}], clock=lambda: float(now), pr_client=reconciled_client,  # type: ignore[arg-type]
    )
    assert retained_done["t-ado-pending"]["verdict"] == "obsolete"
    assert "deselected" in retained_done["t-ado-pending"]["reason"]

    ev_done = PRServiceReviewerEvaluator(
        cfg, clock=lambda: float(now), pr_client=reconciled_client,  # type: ignore[arg-type]
    )
    sub_done = ev_done.evaluate({"type": "task.submitted", "task": task})
    assert isinstance(sub_done[0], Abandon)
    assert "deselected" in (sub_done[0].reason or "")


def _ado_snapshot(
    number: int,
    *,
    pr_state: str = "open",
    merged: bool = False,
) -> Any:
    from agent_pull_requests.watch_provider import decode_snapshot

    return decode_snapshot({
        "schema": "agent-worktrees.pr-snapshot",
        "version": 1,
        "provider": "azure-devops",
        "api_base": ADO_LEGACY_ENDPOINT,
        "repo": SPACED_REPO,
        "pr": number,
        "pr_state": pr_state,
        "merged": merged,
        "head_sha": f"{number:040x}",
        "base_ref": "main",
        "base_sha": "b" * 40,
        "mergeable": True,
        "checks_state": "success",
        "checks_complete": True,
        "title": f"PR {number}",
        "draft": False,
        "author": "44444444-4444-4444-4444-555555555555",
        "reviews": [],
        "reviews_complete": True,
        "check_failures": [],
        "updated_at": "2026-12-16T10:00:00Z",
    }, SPACED_REPO, number)


def test_evaluator_keeps_evicted_merged_summary_and_failed_refresh_unknown(
    tmp_path: Any,
) -> None:
    from pathlib import Path

    from agent_dispatch.producers.evaluator import Confirm, NoOp
    from agent_dispatch.producers.pr_service_reviewer_evaluator import (
        PRServiceReviewerEvaluator,
        check_retained_tasks,
    )
    from agent_dispatch.relevance_evaluation import RelevanceJudgment
    from agent_pull_requests.repository_audit import audit as repository_audit
    from agent_pull_requests.repository_contract import RepositoryIdentity
    from agent_pull_requests.repository_projection import (
        RepositoryProjection,
        _evict_departed_tombstone,
    )
    from agent_pull_requests.watch_replay_store import ReplayStore

    now = [1_700_000_060]
    rev = "f" * 64
    store = ReplayStore(
        Path(tmp_path) / "store-merged-edge",
        "pr-master",
        clock=lambda: float(now[0]),
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    identity = RepositoryIdentity(
        "pr-master", "azure-devops", ADO_LEGACY_ENDPOINT, "ado-reader", SPACED_REPO,
    )
    projection = RepositoryProjection(
        store, (identity,), filtered_inventory_revisions={identity.key: rev},
    )
    key = (identity.key, identity.repo, 4242)

    # Admit PR #4242, depart it on a complete scan, then confirm post-scan merge.
    projection.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": [4242], "pages": 1, "error": "",
                "filter_revision": rev,
            }
        },
        {key: _ado_snapshot(4242, pr_state="open", merged=False)},
        expires_at=now[0] + 600,
    )
    now[0] += 5
    projection.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": [], "pages": 1, "error": "",
                "filter_revision": rev,
            }
        },
        {},
        expires_at=now[0] + 600,
    )
    now[0] += 5
    projection.apply(
        {},
        {key: _ado_snapshot(4242, pr_state="closed", merged=True)},
        expires_at=now[0] + 600,
    )

    cfg: dict[str, Any] = {
        "target": "spo-core",
        "reviewer": REVIEWER_UUID,
        "provider": "azure-devops",
        "endpoint": ADO_LEGACY_ENDPOINT,
        "expected_repo": SPACED_REPO,
    }
    task: dict[str, Any] = {
        "task_id": "t-ado-merged",
        "payload_ref": f"exampleorg.visualstudio.com/{SPACED_REPO}#4242",
        "payload_inline": (
            '{"reviewer_loop":{"pr_number":4242,"repo":"SharePoint Online/SPO.Core",'
            '"provider":"azure-devops","endpoint":"https://exampleorg.visualstudio.com",'
            '"target_repo":"exampleorg.visualstudio.com/SharePoint Online/SPO.Core"}}'
        ),
    }

    # Baseline: confirmed merged summary yields Confirm on task.submitted.
    state_merged = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=now[0] + 600,
    )
    audit_merged = repository_audit(
        state_merged, identity, "consumer-1", now=now[0], number=4242, activity=True,
    )
    ev_merged = PRServiceReviewerEvaluator(
        cfg, clock=lambda: float(now[0]), pr_client=_FakeAuditClient(audit_merged),  # type: ignore[arg-type]
    )
    sub_merged = ev_merged.evaluate({"type": "task.submitted", "task": task})
    assert len(sub_merged) == 1 and isinstance(sub_merged[0], Confirm)

    # Finding 2 regression: failed refresh hint sets error="snapshot_unavailable" while retaining
    # merged facts. Evaluator MUST hold as unknown / NoOp rather than abandoning as deselected!
    now[0] += 5
    projection.apply({}, {key: None}, expires_at=now[0] + 600)
    state_err = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=now[0] + 600,
    )
    audit_err = repository_audit(
        state_err, identity, "consumer-1", now=now[0], number=4242, activity=True,
    )
    assert audit_err["pull"]["error"] == "snapshot_unavailable"
    assert audit_err["pull"]["facts"]["merged"] is True
    assert audit_err["pull"]["member"] is False
    err_client = _FakeAuditClient(audit_err)
    retained_err = check_retained_tasks(
        cfg, [{"snapshot": task}], clock=lambda: float(now[0]), pr_client=err_client,  # type: ignore[arg-type]
    )
    assert retained_err["t-ado-merged"]["verdict"] == "unknown"
    assert "pr_audit_entry_errored" in retained_err["t-ado-merged"]["reason"]
    ev_err = PRServiceReviewerEvaluator(
        cfg, clock=lambda: float(now[0]), pr_client=err_client,  # type: ignore[arg-type]
    )
    rec_err = ev_err.evaluate({"type": "task.reconsider", "task": task})
    assert isinstance(rec_err[0], RelevanceJudgment) and rec_err[0].verdict == "unknown"
    sub_err = ev_err.evaluate({"type": "task.submitted", "task": task})
    assert len(sub_err) == 1 and isinstance(sub_err[0], NoOp)

    # Finding 1 regression: evict the confirmed merged tombstone via _evict_departed_tombstone().
    # Audit now reports outcome="not_observed" on a complete filtered inventory; evaluator MUST
    # treat absent rows as unknown / NoOp rather than abandoning a potentially merged task!
    now[0] += 5
    projection.apply(
        {},
        {key: _ado_snapshot(4242, pr_state="closed", merged=True)},
        expires_at=now[0] + 600,
    )

    def _evict_merged(doc: dict[str, Any]) -> bool:
        row = doc["repository_cache"]["repositories"][0]
        return _evict_departed_tombstone(row, allow_deselected_open=True)

    assert store._review_transaction(_evict_merged, expires_at=now[0] + 600, persist=True) is True
    state_evicted = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=now[0] + 600,
    )
    audit_evicted = repository_audit(
        state_evicted, identity, "consumer-1", now=now[0], number=4242, activity=True,
    )
    assert audit_evicted["inventory"]["outcome"] == "complete"
    assert audit_evicted["inventory"]["filter_revision"] == rev
    assert audit_evicted["pull"] == {"number": 4242, "outcome": "not_observed"}

    evicted_client = _FakeAuditClient(audit_evicted)
    retained_evicted = check_retained_tasks(
        cfg, [{"snapshot": task}], clock=lambda: float(now[0]), pr_client=evicted_client,  # type: ignore[arg-type]
    )
    assert retained_evicted["t-ado-merged"]["verdict"] == "unknown"
    assert "pr_audit_unobserved" in retained_evicted["t-ado-merged"]["reason"]
    ev_evicted = PRServiceReviewerEvaluator(
        cfg, clock=lambda: float(now[0]), pr_client=evicted_client,  # type: ignore[arg-type]
    )
    rec_evicted = ev_evicted.evaluate({"type": "task.reconsider", "task": task})
    assert isinstance(rec_evicted[0], RelevanceJudgment) and rec_evicted[0].verdict == "unknown"
    sub_evicted = ev_evicted.evaluate({"type": "task.submitted", "task": task})
    assert len(sub_evicted) == 1 and isinstance(sub_evicted[0], NoOp)


def test_evaluator_settles_overflow_open_reconciliation_as_deselected(
    tmp_path: Any,
) -> None:
    from pathlib import Path

    from agent_dispatch.producers.evaluator import Abandon, NoOp
    from agent_dispatch.producers.pr_service_reviewer_evaluator import (
        PRServiceReviewerEvaluator,
        check_retained_tasks,
    )
    from agent_dispatch.relevance_evaluation import RelevanceJudgment
    from agent_pull_requests.repository_audit import audit as repository_audit
    from agent_pull_requests.repository_contract import MAX_PULLS, RepositoryIdentity
    from agent_pull_requests.repository_projection import RepositoryProjection
    from agent_pull_requests.watch_replay_store import ReplayStore

    now = [1_700_000_060]
    rev = "f" * 64
    store = ReplayStore(
        Path(tmp_path) / "store-overflow-open",
        "pr-master",
        clock=lambda: float(now[0]),
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    identity = RepositoryIdentity(
        "pr-master", "azure-devops", ADO_LEGACY_ENDPOINT, "ado-reader", SPACED_REPO,
    )
    projection = RepositoryProjection(
        store, (identity,), filtered_inventory_revisions={identity.key: rev},
    )

    # Fill all 400 rows with active open members via two partial scans, then depart all 400
    # and admit #401 so PR #1 overflows into pending_reconciliations.
    cap = MAX_PULLS * 2
    batch1 = list(range(1, MAX_PULLS + 1))
    batch2 = list(range(MAX_PULLS + 1, cap + 1))
    projection.apply(
        {
            identity.key: {
                "outcome": "partial", "numbers": batch1, "pages": 20, "error": "page_limit",
                "filter_revision": rev,
            }
        },
        {(identity.key, identity.repo, n): _ado_snapshot(n) for n in batch1},
        expires_at=now[0] + 600,
    )
    now[0] += 5
    projection.apply(
        {
            identity.key: {
                "outcome": "partial", "numbers": batch2, "pages": 20, "error": "page_limit",
                "filter_revision": rev,
            }
        },
        {(identity.key, identity.repo, n): _ado_snapshot(n) for n in batch2},
        expires_at=now[0] + 600,
    )
    now[0] += 5
    projection.apply(
        {
            identity.key: {
                "outcome": "complete", "numbers": [cap + 1], "pages": 1, "error": "",
                "filter_revision": rev,
            }
        },
        {(identity.key, identity.repo, cap + 1): _ado_snapshot(cap + 1)},
        expires_at=now[0] + 600,
    )

    cfg: dict[str, Any] = {
        "target": "spo-core",
        "reviewer": REVIEWER_UUID,
        "provider": "azure-devops",
        "endpoint": ADO_LEGACY_ENDPOINT,
        "expected_repo": SPACED_REPO,
    }
    task: dict[str, Any] = {
        "task_id": "t-ado-overflow-open",
        "payload_ref": f"exampleorg.visualstudio.com/{SPACED_REPO}#1",
        "payload_inline": (
            '{"reviewer_loop":{"pr_number":1,"repo":"SharePoint Online/SPO.Core",'
            '"provider":"azure-devops","endpoint":"https://exampleorg.visualstudio.com",'
            '"target_repo":"exampleorg.visualstudio.com/SharePoint Online/SPO.Core"}}'
        ),
    }

    # Before post-scan reconciliation, overflow PR #1 stays reconcile_pending -> unknown / NoOp.
    state_pending = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=now[0] + 600,
    )
    audit_pending = repository_audit(
        state_pending, identity, "consumer-1", now=now[0], number=1, activity=True,
    )
    assert audit_pending["pull"]["outcome"] == "reconcile_pending"
    retained_pending = check_retained_tasks(
        cfg, [{"snapshot": task}], clock=lambda: float(now[0]), pr_client=_FakeAuditClient(audit_pending),  # type: ignore[arg-type]
    )
    assert retained_pending["t-ado-overflow-open"]["verdict"] == "unknown"
    assert "pr_audit_reconcile_pending" in retained_pending["t-ado-overflow-open"]["reason"]

    # Reconcile overflow PR #1 as still open -> audit() returns outcome="deselected" with facts,
    # and Dispatch settles the task as obsolete / Abandon (NOT pr_audit_unobserved!).
    now[0] += 5
    projection.apply(
        {},
        {(identity.key, identity.repo, 1): _ado_snapshot(1, pr_state="open", merged=False)},
        expires_at=now[0] + 600,
    )
    state_deselected = store._review_transaction(
        lambda d: d["repository_cache"], expires_at=now[0] + 600,
    )
    audit_deselected = repository_audit(
        state_deselected, identity, "consumer-1", now=now[0], number=1, activity=True,
    )
    assert audit_deselected["pull"]["outcome"] == "deselected"
    assert audit_deselected["pull"]["member"] is False
    assert audit_deselected["pull"]["facts"]["pr_state"] == "open"
    assert audit_deselected["pull"]["facts"]["merged"] is False

    deselected_client = _FakeAuditClient(audit_deselected)
    retained_deselected = check_retained_tasks(
        cfg, [{"snapshot": task}], clock=lambda: float(now[0]), pr_client=deselected_client,  # type: ignore[arg-type]
    )
    assert retained_deselected["t-ado-overflow-open"]["verdict"] == "obsolete"
    assert "deselected" in retained_deselected["t-ado-overflow-open"]["reason"]

    ev_deselected = PRServiceReviewerEvaluator(
        cfg, clock=lambda: float(now[0]), pr_client=deselected_client,  # type: ignore[arg-type]
    )
    rec_deselected = ev_deselected.evaluate({"type": "task.reconsider", "task": task})
    assert isinstance(rec_deselected[0], RelevanceJudgment) and rec_deselected[0].verdict == "obsolete"
    sub_deselected = ev_deselected.evaluate({"type": "task.submitted", "task": task})
    assert len(sub_deselected) == 1 and isinstance(sub_deselected[0], Abandon)
    assert "deselected" in (sub_deselected[0].reason or "")

    # Fail closed if deselected outcome lacks filtered complete inventory.
    unfiltered_doc = {
        **audit_deselected,
        "inventory": {
            "outcome": "complete",
            "observed_at": now[0],
            "error": "",
        },
    }
    retained_unfiltered = check_retained_tasks(
        cfg, [{"snapshot": task}], clock=lambda: float(now[0]), pr_client=_FakeAuditClient(unfiltered_doc),  # type: ignore[arg-type]
    )
    assert retained_unfiltered["t-ado-overflow-open"]["verdict"] == "unknown"
    assert "pr_audit_unobserved" in retained_unfiltered["t-ado-overflow-open"]["reason"]
    sub_unfiltered = PRServiceReviewerEvaluator(
        cfg, clock=lambda: float(now[0]), pr_client=_FakeAuditClient(unfiltered_doc),  # type: ignore[arg-type]
    ).evaluate({"type": "task.submitted", "task": task})
    assert len(sub_unfiltered) == 1 and isinstance(sub_unfiltered[0], NoOp)


def test_pr_service_client_capabilities_parses_ado_identity_for_pinned_callers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch.pr_service_client import (
        REPOSITORY_PROTOCOL,
        PRServiceClient,
        PRServiceConnectionConfig,
    )

    client = PRServiceClient(PRServiceConnectionConfig(url="http://127.0.0.1:18788"))
    raw_identity = {
        "namespace": "pr-master",
        "provider": "azure-devops",
        "endpoint": ADO_LEGACY_ENDPOINT,
        "account": "ado-reader",
        "repo": SPACED_REPO,
    }
    monkeypatch.setattr(
        client,
        "_http_json",
        lambda *_a, **_kw: {
            "protocol": REPOSITORY_PROTOCOL,
            "namespace": "pr-master",
            "repository_key": "repo-key-spo",
            "identity": raw_identity,
            "subscriptions": {"protocol": "agent-pull-requests.repository-subscriptions/v1"},
        },
    )
    caps = client.capabilities("spo-core")
    assert caps.identity["provider"] == "azure-devops"
    assert caps.identity["repo"] == SPACED_REPO
    pinned = PRServiceScope(
        expected_provider="azure-devops",
        expected_endpoint=ADO_LEGACY_ENDPOINT,
        expected_repo=SPACED_REPO,
    )
    assert validate_emitter_identity(caps.identity, pinned, SPACED_LANE)["repo"] == SPACED_REPO
    with pytest.raises(PRServiceUnavailableError):
        validate_identity(caps.identity, PRServiceScope())


def test_evaluator_confirms_full_member_terminal_overflow_and_rejects_malformed_terminal(
    tmp_path: Any,
) -> None:
    from pathlib import Path

    from agent_dispatch.producers.evaluator import Abandon, Confirm, NoOp
    from agent_dispatch.producers.pr_service_reviewer_evaluator import (
        PRServiceReviewerEvaluator,
        check_retained_tasks,
    )
    from agent_dispatch.relevance_evaluation import RelevanceJudgment
    from agent_pull_requests.repository_audit import audit as repository_audit
    from agent_pull_requests.repository_contract import (
        MAX_PENDING_RECONCILIATIONS,
        MAX_PULLS,
        RepositoryIdentity,
    )
    from agent_pull_requests.repository_projection import RepositoryProjection
    from agent_pull_requests.repository_state import validate as validate_state
    from agent_pull_requests.watch_replay_store import ReplayStore

    now = [1_700_000_060]
    rev = "f" * 64
    store = ReplayStore(
        Path(tmp_path) / "store-overflow-terminal",
        "pr-master",
        clock=lambda: float(now[0]),
        repository_cache=True,
        repository_continuing=True,
        repository_activity=True,
    )
    store.provision()
    identity = RepositoryIdentity(
        "pr-master", "azure-devops", ADO_LEGACY_ENDPOINT, "ado-reader", SPACED_REPO,
    )
    projection = RepositoryProjection(
        store, (identity,), filtered_inventory_revisions={identity.key: rev},
    )

    # Fill full pending_reconciliations (800 entries: #1..#800) AND all 400 rows in row["pulls"]
    # with active members (#801..#1200) so no row can be evicted when overflow PRs reconcile!
    for batch_idx in range(6):
        start = batch_idx * MAX_PULLS + 1
        nums = list(range(start, start + MAX_PULLS))
        outcome = "partial" if batch_idx in (0, 1, 5) else "complete"
        projection.apply(
            {
                identity.key: {
                    "outcome": outcome,
                    "numbers": nums,
                    "pages": 1,
                    "error": "" if outcome == "complete" else "page_limit",
                    "filter_revision": rev,
                }
            },
            {(identity.key, identity.repo, n): _ado_snapshot(n) for n in nums},
            expires_at=now[0] + 600,
        )
        now[0] += 5
    state_full = store._review_transaction(lambda d: d["repository_cache"], expires_at=now[0] + 600)
    assert len(projection.members(expires_at=now[0] + 600)) == MAX_PULLS * 2
    assert len(state_full["repositories"][0]["pending_reconciliations"]) == MAX_PENDING_RECONCILIATIONS

    # Reconcile overflow PR #1 as merged and PR #2 as closed-unmerged with 400 active members still full.
    projection.apply(
        {},
        {
            (identity.key, identity.repo, 1): _ado_snapshot(1, pr_state="closed", merged=True),
            (identity.key, identity.repo, 2): _ado_snapshot(2, pr_state="closed", merged=False),
        },
        expires_at=now[0] + 600,
    )
    state = store._review_transaction(lambda d: d["repository_cache"], expires_at=now[0] + 600)
    validate_state(state, "pr-master", version=2, activity=True)
    assert len(state["repositories"][0]["pending_reconciliations"]) == MAX_PENDING_RECONCILIATIONS - 2
    # Mark inventory complete for audit validation while terminal_reconciliations holds #1 and #2.
    state["repositories"][0]["inventory"].update(outcome="complete", error="", observed_at=now[0])

    audit_merged = repository_audit(state, identity, "consumer-1", now=now[0], number=1, activity=True)
    assert audit_merged["pull"]["outcome"] == "terminal"
    assert audit_merged["pull"]["member"] is False
    assert audit_merged["pull"]["facts"]["merged"] is True

    audit_closed = repository_audit(state, identity, "consumer-1", now=now[0], number=2, activity=True)
    assert audit_closed["pull"]["outcome"] == "terminal"
    assert audit_closed["pull"]["member"] is False
    assert audit_closed["pull"]["facts"]["pr_state"] == "closed"
    assert audit_closed["pull"]["facts"]["merged"] is False

    cfg: dict[str, Any] = {
        "target": "spo-core",
        "reviewer": REVIEWER_UUID,
        "provider": "azure-devops",
        "endpoint": ADO_LEGACY_ENDPOINT,
        "expected_repo": SPACED_REPO,
    }

    def _task(num: int) -> dict[str, Any]:
        return {
            "task_id": f"t-overflow-term-{num}",
            "payload_ref": f"exampleorg.visualstudio.com/{SPACED_REPO}#{num}",
            "payload_inline": (
                f'{{"reviewer_loop":{{"pr_number":{num},"repo":"SharePoint Online/SPO.Core",'
                '"provider":"azure-devops","endpoint":"https://exampleorg.visualstudio.com",'
                '"target_repo":"exampleorg.visualstudio.com/SharePoint Online/SPO.Core"}}'
            ),
        }

    # Merged terminal overflow -> Confirm & obsolete!
    sub_merged = PRServiceReviewerEvaluator(
        cfg, clock=lambda: float(now[0]), pr_client=_FakeAuditClient(audit_merged),  # type: ignore[arg-type]
    ).evaluate({"type": "task.submitted", "task": _task(1)})
    assert len(sub_merged) == 1 and isinstance(sub_merged[0], Confirm)
    ret_merged = check_retained_tasks(
        cfg, [{"snapshot": _task(1)}], clock=lambda: float(now[0]), pr_client=_FakeAuditClient(audit_merged),  # type: ignore[arg-type]
    )
    assert ret_merged["t-overflow-term-1"]["verdict"] == "obsolete"

    # Closed-unmerged terminal overflow -> Abandon & obsolete!
    sub_closed = PRServiceReviewerEvaluator(
        cfg, clock=lambda: float(now[0]), pr_client=_FakeAuditClient(audit_closed),  # type: ignore[arg-type]
    ).evaluate({"type": "task.submitted", "task": _task(2)})
    assert len(sub_closed) == 1 and isinstance(sub_closed[0], Abandon)

    # Malformed outcome="terminal" with open/unmerged facts MUST fail closed (unknown / NoOp).
    bad_terminal_doc = {
        **audit_closed,
        "pull": {
            **audit_closed["pull"],
            "facts": {**audit_closed["pull"]["facts"], "pr_state": "open", "merged": False},
        },
    }
    ev_bad = PRServiceReviewerEvaluator(
        cfg, clock=lambda: float(now[0]), pr_client=_FakeAuditClient(bad_terminal_doc),  # type: ignore[arg-type]
    )
    rec_bad = ev_bad.evaluate({"type": "task.reconsider", "task": _task(2)})
    assert isinstance(rec_bad[0], RelevanceJudgment) and rec_bad[0].verdict == "unknown"
    sub_bad = ev_bad.evaluate({"type": "task.submitted", "task": _task(2)})
    assert len(sub_bad) == 1 and isinstance(sub_bad[0], NoOp)

