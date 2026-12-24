"""Edge-case regression tests for PR policy observation and extension guards."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from agent_pull_requests.policy_extensions import (
    PolicyExtensionSpec,
    PolicyObservationConfig,
    PolicyRule,
    effective_check_is_blocking,
    ensure_checks_policy_evaluated,
    evaluate_pr_policies,
    extract_policy_observation_config,
)
from agent_pull_requests.repo_config import ResolvedRepoConfig
from agent_pull_requests.standalone_cli import normalize_check_rows


def test_observation_enabled_false_disables_rules_and_extensions(tmp_path: Path) -> None:
    marker = tmp_path / "ran.txt"
    ext = tmp_path / "ext.py"
    ext.write_text(
        f"import pathlib; pathlib.Path({str(marker)!r}).write_text('ran'); print('{{}}')\n",
        encoding="utf-8",
    )
    cfg = extract_policy_observation_config(
        {
            "observation": {
                "enabled": False,
                "policy_rules": [{"name": "Human Sign-Off", "kind": "human"}],
                "policy_extensions": [{"name": "disabled-ext", "command": [sys.executable, str(ext)]}],
            }
        },
        source="project",
    )
    assert cfg is None
    payload: dict[str, Any] = {"repo": "example-org/example-app", "number": 81, "checks": []}
    out = evaluate_pr_policies(payload, policy_config=cfg)
    assert out is payload
    assert not marker.exists()


def test_composite_check_preserves_native_is_blocking_flag() -> None:
    cfg = PolicyObservationConfig(
        rules=(PolicyRule(kind="composite", name="Compliance Aggregator"),),
    )
    evaluated = evaluate_pr_policies(
        {
            "repo": "ExampleProj/example-app",
            "number": 82,
            "head_sha": "a" * 40,
            "state": "pending",
            "provider": "azure-devops",
            "checks": [
                {
                    "name": "Compliance Aggregator",
                    "status": "running",
                    "is_blocking": True,
                    "kind": "ado_policy",
                },
                {
                    "name": "Optional Aggregator",
                    "status": "running",
                    "is_blocking": False,
                    "kind": "ado_policy",
                },
            ],
        },
        policy_config=cfg,
    )
    summary = evaluated["policy_summary"]
    assert len(summary["composite_policies"]) == 1
    assert summary["composite_policies"][0]["is_blocking"] is True
    assert summary["actionable_blocking"] == []
    assert effective_check_is_blocking({"policy_kind": "composite", "is_blocking": True}) is True
    assert effective_check_is_blocking({"policy_kind": "composite", "is_blocking": False}) is False
    rows = {r["name"]: r for r in normalize_check_rows("ExampleProj/example-app", 82, evaluated)}
    assert rows["Compliance Aggregator"]["is_blocking"] is True


def test_truncated_reviewers_blocks_extension_execution_and_fails_closed(tmp_path: Path) -> None:
    marker = tmp_path / "truncated_ran.txt"
    ext = tmp_path / "ext.py"
    ext.write_text(
        f"import pathlib; pathlib.Path({str(marker)!r}).write_text('ran'); print('{{}}')\n",
        encoding="utf-8",
    )
    cfg = ResolvedRepoConfig(
        repo="example-org/example-app",
        protocol="github",
        perspective="reviewer",
        policy_config=PolicyObservationConfig(
            rules=(PolicyRule(kind="human", name="Human Sign-Off"),),
            extensions=(PolicyExtensionSpec(name="appr", command=(sys.executable, str(ext)), trusted=True),),
        ),
    )
    payload: dict[str, Any] = {
        "repo": "example-org/example-app",
        "number": 83,
        "head_sha": "a" * 40,
        "state": "pending",
        "checks": [
            {"name": "Human Sign-Off", "status": "in_progress", "conclusion": "", "kind": "check_run"},
        ],
    }
    evaluated = ensure_checks_policy_evaluated(
        payload,
        config=cfg,
        status={
            "state": "OPEN",
            "author": "alice",
            "headRefOid": "a" * 40,
            "reviewers": [{"login": "bob", "state": "APPROVED"}],
            "reviewers_truncated": True,
        },
    )
    assert not marker.exists()
    assert evaluated["checks"][0]["policy_kind"] == "human"
    summary = evaluated["policy_summary"]
    assert summary["only_human_gates_remaining"] is False
    assert any(
        err["extension"] == "status-snapshot" and "truncated" in err["error"]
        for err in summary["extension_errors"]
    )


def test_head_sha_mismatch_blocks_extension_execution_and_fails_closed(tmp_path: Path) -> None:
    marker = tmp_path / "mismatch_ran.txt"
    ext = tmp_path / "ext.py"
    ext.write_text(
        f"import pathlib; pathlib.Path({str(marker)!r}).write_text('ran'); print('{{}}')\n",
        encoding="utf-8",
    )
    cfg = ResolvedRepoConfig(
        repo="example-org/example-app",
        protocol="github",
        perspective="reviewer",
        policy_config=PolicyObservationConfig(
            rules=(PolicyRule(kind="human", name="Human Sign-Off"),),
            extensions=(PolicyExtensionSpec(name="appr", command=(sys.executable, str(ext)), trusted=True),),
        ),
    )
    payload: dict[str, Any] = {
        "repo": "example-org/example-app",
        "number": 84,
        "head_sha": "a" * 40,
        "state": "pending",
        "checks": [
            {"name": "Human Sign-Off", "status": "in_progress", "conclusion": "", "kind": "check_run"},
        ],
    }
    evaluated = ensure_checks_policy_evaluated(
        payload,
        config=cfg,
        status={
            "state": "OPEN",
            "author": "alice",
            "headRefOid": "b" * 40,
            "reviewers": [{"login": "bob", "state": "APPROVED"}],
        },
    )
    assert not marker.exists()
    assert evaluated["checks"][0]["policy_kind"] == "human"
    summary = evaluated["policy_summary"]
    assert summary["only_human_gates_remaining"] is False
    assert any(
        err["extension"] == "status-snapshot" and "head mismatch" in err["error"]
        for err in summary["extension_errors"]
    )
