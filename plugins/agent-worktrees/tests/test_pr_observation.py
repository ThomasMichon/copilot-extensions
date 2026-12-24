"""Repository policy and honest readiness on the shared observation boundary."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from agent_worktrees.pr_observation import Gate, Observation, Vote, configured_snapshot
from agent_worktrees.pr_observation_config import ObservationConfig, parse_observation


def observation(*gates: Gate, **kwargs: Any) -> Observation:
    return Observation("azure-devops", "Project/repository", 7, "https://dev.azure.com/example",
                       "head", gates=tuple(gates), **kwargs)


def test_observation_config_missing_is_distinct_from_explicit_defaults() -> None:
    assert parse_observation(None) is None
    assert parse_observation({}) == ObservationConfig()


def test_related_configuration_has_independent_features_requirements_and_guidance() -> None:
    config = parse_observation({
        "features": {"builds": False},
        "requirements": {"minimum_approvals": 2, "approval_after_push": True, "non_author": True},
        "policy_rules": [{"context_name": "presence", "kind": "human"},
                         {"name": "Composite compliance", "kind": "composite"}],
        "guidance": "Keep the source branch; never perform human attestation.",
    })
    assert config is not None
    assert config.reviews and config.comments and config.policies
    assert not config.builds
    assert config.minimum_approvals == 2 and config.approval_after_push and config.non_author
    assert config.policy_rules[0].matches({"context_name": "Presence"})
    assert not config.policy_rules[0].matches({"context_name": "different"})
    assert config.guidance.startswith("Keep")


@pytest.mark.parametrize("raw", [
    [], {"extra": True}, {"features": {"comments": "false"}},
    {"features": {"typo": True}}, {"requirements": {"minimum_approvals": True}},
    {"requirements": {"minimum_approvals": -1}},
    {"requirements": {"minimum_approvals": 101}},
    {"requirements": {"approval_after_push": 1}},
    {"policy_rules": [{"kind": "human"}]},
    {"policy_rules": [{"name": "A", "kind": "ignore"}]},
    {"policy_rules": [{"name": "A", "unknown": "value"}]},
    {"enabled": "true"}, {"guidance": ["not", "text"]},
])
def test_malformed_policy_never_silently_selects_permissive_defaults(raw: Any) -> None:
    with pytest.raises(ValueError):
        parse_observation(raw)


def test_disabled_observation_is_explicit_not_a_false_ready_result() -> None:
    disabled = parse_observation({"enabled": False})
    assert disabled is not None
    assert disabled.enabled is False
    payload = observation().to_dict()
    assert not payload["ready_for_human"]
    assert not payload["all_required_satisfied"]


def test_human_checkpoint_requires_complete_nonhuman_evidence() -> None:
    human = Gate("latest_push_approval", "review", "blocked", "human", "Fresh approval needed")
    build = Gate("build", "build", "satisfied", "external", "Build passed")
    assert observation(human, build, complete=True).to_dict()["ready_for_human"]
    assert not observation(human, build).to_dict()["ready_for_human"]
    for state in ("unknown", "pending", "blocked"):
        assert not observation(human, replace(build, state=state), complete=True).to_dict()["ready_for_human"]


def test_unknown_human_evidence_is_not_a_known_human_checkpoint() -> None:
    payload = observation(Gate("review", "review", "unknown", "human", "Cannot read votes"),
                          complete=True).to_dict()
    assert payload["unknown"] == ["review"]
    assert not payload["ready_for_human"]


def test_composite_may_wait_on_known_human_gates_without_waiving_it() -> None:
    human = Gate("fresh", "review", "blocked", "human", "Fresh approval needed")
    composite = Gate("policy:1", "composite", "waiting", "external", "Waiting for review",
                     waiting_for=("fresh",))
    payload = observation(human, composite, complete=True).to_dict()
    assert payload["ready_for_human"]
    assert not payload["all_required_satisfied"]
    assert not observation(human, replace(composite, waiting_for=("missing",)),
                           complete=True).to_dict()["ready_for_human"]


def test_gate_satisfaction_and_action_are_not_an_overall_review_verdict() -> None:
    gate = Gate("comments", "discussion", "blocked", "agent", "Unresolved thread")
    payload = observation(gate, votes=(Vote("r", "Reviewer", 10),), complete=True).to_dict()
    assert payload["agent_actionable"] == ["comments"]
    assert not payload["all_required_satisfied"]
    assert not payload["ready_for_human"]


def test_fingerprints_include_vote_changes_and_do_not_depend_on_local_clock() -> None:
    first = observation(votes=(Vote("reviewer", "Reviewer", 10),), complete=True)
    assert first.to_dict()["fingerprints"] == first.to_dict()["fingerprints"]
    changed = replace(first, votes=(Vote("reviewer", "Reviewer", -5),))
    assert first.to_dict()["fingerprints"]["votes"] != changed.to_dict()["fingerprints"]["votes"]


def test_configured_driver_and_ordinary_provider_use_same_central_dispatch() -> None:
    class Config:
        observation = ObservationConfig()

    class Driver:
        def get_configured_snapshot(self, repo: str, number: int, **kwargs: Any) -> tuple[str, int, Any]:
            return repo, number, kwargs["observation"]

    class Legacy:
        def get_snapshot(self, repo: str, number: int, **kwargs: Any) -> tuple[str, int]:
            return repo, number

    assert configured_snapshot(Driver(), "P/r", 7, prcfg=Config()) == ("P/r", 7, Config.observation)
    assert configured_snapshot(Legacy(), "o/r", 8, prcfg=Config()) == ("o/r", 8)


def test_draft_or_hold_cannot_be_mistaken_for_only_human_work() -> None:
    from agent_worktrees.pr_snapshot import PRSnapshot

    class Config:
        observation = ObservationConfig()
        hold_labels = ("hold",)
        wip_title_prefixes: tuple[str, ...] = ()

    class Driver:
        draft: bool = False
        labels: tuple[str, ...] = ()

        def get_configured_snapshot(self, *args: Any, **kwargs: Any) -> PRSnapshot:
            evidence = observation(
                Gate("approval", "review", "blocked", "human", "Needs approval"), complete=True,
            )
            return PRSnapshot(draft=self.draft, labels=self.labels, observation=evidence)

    driver = Driver()
    driver.draft = True
    result = configured_snapshot(driver, "P/r", 7, prcfg=Config())
    assert result.observation is not None
    assert not result.observation.to_dict()["ready_for_human"]
    driver.draft, driver.labels = False, ("HOLD",)
    result = configured_snapshot(driver, "P/r", 7, prcfg=Config())
    assert result.observation is not None
    assert not result.observation.to_dict()["ready_for_human"]


def test_parse_observation_accepts_policy_extensions_extended_kinds_and_custom_requirements() -> None:
    from agent_worktrees.config import _parse_pr
    from agent_worktrees.pr_worker_config import _observation

    raw_observation = {
        "requirements": {
            "minimum_approvals": 2,
            "non_author": True,
            "require_security_signoff": True,
            "max_changed_files": 50,
            "release_ring": "prod",
        },
        "policy_rules": [
            {"policy_id": "42", "kind": "blocking", "label": "Security Gate"},
            {"name": "Human Sign-Off", "kind": "human"},
            {"context_genre": "example-policy-service", "context_name": "Aggregator", "kind": "composite"},
            {"policy_type": "Build", "kind": "informational"},
            {"name": "Advisory Size Check", "kind": "advisory"},
            {"name": "Agent Check", "kind": "agent"},
        ],
        "policy_extensions": [
            {
                "name": "approval-gate",
                "command": ["python3", "/path/to/approval_gate.py"],
                "timeout_s": 10,
                "required": True,
                "env": {"POLICY_MODE": "strict"},
            }
        ],
    }

    parsed = parse_observation(raw_observation)
    assert parsed is not None
    assert parsed.minimum_approvals == 2
    assert dict(parsed.extra_requirements) == {
        "max_changed_files": 50,
        "release_ring": "prod",
        "require_security_signoff": True,
    }
    assert [rule.kind for rule in parsed.policy_rules] == [
        "blocking", "human", "composite", "informational", "advisory", "agent",
    ]
    assert parsed.policy_rules[0].matches({"id": 42})
    assert parsed.policy_rules[3].matches({"policy_type": "build"})
    assert len(parsed.policy_extensions) == 1
    assert parsed.policy_extensions[0].name == "approval-gate"
    assert parsed.policy_extensions[0].command == ("python3", "/path/to/approval_gate.py")
    assert parsed.policy_extensions[0].timeout_s == 10.0
    assert parsed.policy_extensions[0].required is True
    assert parsed.policy_extensions[0].env == (("POLICY_MODE", "strict"),)

    # Full Worktrees PR config parsing and worker-config serialization round-trip cleanly.
    pr_cfg = _parse_pr({"provider": "azure-devops", "observation": raw_observation})
    assert pr_cfg.observation == parsed
    assert parse_observation(_observation(parsed)) == parsed

    # Malformed policy_extensions and bad requirement values still fail closed.
    for bad in (
        {"policy_extensions": "not-a-list"},
        {"policy_extensions": [{"name": "x", "command": []}]},
        {"policy_extensions": [{"name": "x", "command": ["py"], "timeout_s": -1}]},
        {"policy_extensions": [{"name": "x", "command": ["py"], "timeout_s": True}]},
        {"policy_extensions": [{"name": "x", "command": ["py"], "unknown": 1}]},
        {"requirements": {"bad_nested": {"a": 1}}},
    ):
        with pytest.raises(ValueError):
            parse_observation(bad)


def test_azure_observation_policy_type_matching_and_effective_blocking_semantics() -> None:
    from agent_worktrees.providers.azure_observation import (
        policies_from_evaluations,
        policy_gates,
    )

    obs_cfg = parse_observation({
        "policy_rules": [
            {"policy_id": "99", "kind": "blocking"},
            {"policy_type": "Build", "kind": "informational"},
            {"name": "Size Advisory", "kind": "advisory"},
        ],
    })
    assert obs_cfg is not None
    evaluations = [
        {
            "startedDate": "2026-12-23T01:00:00Z",
            "status": "rejected",
            "configuration": {
                "id": 99,
                "isEnabled": True,
                "isDeleted": False,
                "isBlocking": False,
                "type": {"id": "type-status", "displayName": "Status"},
                "settings": {"displayName": "Promoted Security Gate"},
            },
            "context": {},
        },
        {
            "startedDate": "2026-12-23T01:00:00Z",
            "status": "rejected",
            "configuration": {
                "id": 100,
                "isEnabled": True,
                "isDeleted": False,
                "isBlocking": True,
                "type": {"id": "type-build", "displayName": "Build"},
                "settings": {"displayName": "Info Build"},
            },
            "context": {},
        },
        {
            "startedDate": "2026-12-23T01:00:00Z",
            "status": "rejected",
            "configuration": {
                "id": 101,
                "isEnabled": True,
                "isDeleted": False,
                "isBlocking": True,
                "type": {"id": "type-status", "displayName": "Status"},
                "settings": {"displayName": "Size Advisory"},
            },
            "context": {},
        },
    ]
    policies = policies_from_evaluations(evaluations, [], obs_cfg, head="head-sha", iteration=1)
    by_id = {p.id: p for p in policies}
    assert by_id["99"].kind == "blocking"
    assert by_id["100"].kind == "informational"
    assert by_id["101"].kind == "advisory"

    gates = policy_gates(policies, known=True, existing=())
    gates_by_id = {g.id: g for g in gates}
    assert gates_by_id["policy:99"].required is True
    assert gates_by_id["policy:100"].required is False
    assert gates_by_id["policy:101"].required is False


def test_azure_observation_build_evidence_uses_effective_policy_required() -> None:
    from agent_worktrees.providers.azure_devops import AzureDevOpsProvider
    from agent_worktrees.providers.azure_observation import get_snapshot
    from agent_worktrees.providers.azure_observation_reads import Collection

    obs_cfg = parse_observation({
        "features": {"reviews": False, "comments": False, "policies": True, "builds": True},
        "policy_rules": [
            {"policy_id": "201", "kind": "blocking"},
            {"policy_id": "202", "kind": "informational"},
        ],
    })
    assert obs_cfg is not None

    fetched_build_ids: list[int] = []
    pr_doc: dict[str, Any] = {
        "pullRequestId": 7,
        "status": "active",
        "isDraft": False,
        "mergeStatus": "succeeded",
        "targetRefName": "refs/heads/main",
        "lastMergeSourceCommit": {"commitId": "head-sha"},
        "lastMergeTargetCommit": {"commitId": "base-sha"},
        "lastMergeCommit": {"commitId": "merge-sha"},
        "createdBy": {"id": "author-1"},
        "reviewers": [],
        "repository": {"id": "repo-1", "name": "repo", "project": {"id": "proj-1", "name": "Project"}},
    }
    eval_docs: list[dict[str, Any]] = [
        {
            "startedDate": "2026-12-23T01:00:00Z",
            "status": "approved",
            "configuration": {
                "id": 201,
                "isEnabled": True,
                "isDeleted": False,
                "isBlocking": False,
                "type": {"id": "0609b952-1397-4640-95ec-e00a01b2c241", "displayName": "Build"},
                "settings": {"displayName": "Promoted Optional Build"},
            },
            "context": {"buildId": 501},
        },
        {
            "startedDate": "2026-12-23T01:00:00Z",
            "status": "approved",
            "configuration": {
                "id": 202,
                "isEnabled": True,
                "isDeleted": False,
                "isBlocking": True,
                "type": {"id": "0609b952-1397-4640-95ec-e00a01b2c241", "displayName": "Build"},
                "settings": {"displayName": "Demoted Info Build"},
            },
            "context": {"buildId": 502},
        },
    ]

    class _FakeReader:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def pr(self) -> dict[str, Any]:
            return pr_doc

        def iterations(self) -> Collection:
            return Collection(records=(
                {"id": 1, "createdDate": "2026-12-23T00:30:00Z", "sourceRefCommit": {"commitId": "head-sha"}},
            ))

        def threads(self) -> Collection:
            return Collection(records=())

        def statuses(self) -> Collection:
            return Collection(records=())

        def configurations(self, _repo_id: Any, _target_ref: Any) -> Collection:
            return Collection(records=tuple(e["configuration"] for e in eval_docs))

        def evaluations(self, _proj_id: Any, _num: int) -> Collection:
            return Collection(records=tuple(eval_docs))

        def build(self, build_id: int) -> dict[str, Any]:
            fetched_build_ids.append(build_id)
            if build_id == 501:
                return {"sourceVersion": "older-sha"}
            raise AssertionError(f"unexpected build fetch for informational policy {build_id}")

        def failed_tasks(self, _build_id: int) -> tuple[str, ...]:
            return ()

    snap = get_snapshot(
        AzureDevOpsProvider(),
        "Project/repo",
        7,
        api_base="https://dev.azure.com/example",
        token="pat",
        observation=obs_cfg,
        reader_factory=_FakeReader,
    )
    assert fetched_build_ids == [501]
    assert snap.observation is not None
    by_id = {p.id: p for p in snap.observation.policies}
    assert by_id["201"].stale is True
    assert by_id["202"].stale is False



