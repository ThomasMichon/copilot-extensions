"""Tests for declarative PR policy rules and external policy extensions."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests.policy_extensions import (
    ALLOW_INREPO_EXTENSIONS_ENV,
    EXTENSION_PROTOCOL_SCHEMA,
    PolicyExtensionSpec,
    PolicyObservationConfig,
    PolicyRule,
    evaluate_pr_policies,
    extract_policy_observation_config,
)


def test_declarative_policy_rules_classify_human_composite_and_actionable_checks() -> None:
    cfg = extract_policy_observation_config(
        {
            "observation": {
                "requirements": {
                    "minimum_approvals": 1,
                    "non_author": True,
                    "approval_after_push": True,
                },
                "policy_rules": [
                    {
                        "context_name": "Compliance Aggregator",
                        "context_genre": "example-policy-service",
                        "kind": "composite",
                    },
                    {"name": "Human Sign-Off", "kind": "human"},
                    {"name": "Advisory Size Check", "kind": "advisory"},
                ],
            }
        },
        source="related",
    )
    assert cfg is not None
    checks_payload: dict[str, Any] = {
        "repo": "ExampleProj/example-app",
        "number": 77,
        "head_sha": "a" * 40,
        "state": "pending",
        "policy_evaluations_available": True,
        "provider": "azure-devops",
        "checks": [
            {
                "name": "example-policy-service/Compliance Aggregator",
                "context_genre": "example-policy-service",
                "context_name": "Compliance Aggregator",
                "status": "pending",
                "conclusion": "pending",
                "is_blocking": True,
                "kind": "ado_status",
            },
            {
                "name": "Status: Human Sign-Off",
                "settings_name": "Human Sign-Off",
                "status": "running",
                "conclusion": "running",
                "is_blocking": True,
                "kind": "ado_policy",
            },
            {
                "name": "Build: Main CI",
                "settings_name": "Main CI",
                "status": "approved",
                "conclusion": "approved",
                "is_blocking": True,
                "kind": "ado_policy",
            },
            {
                "name": "Advisory Size Check",
                "status": "failed",
                "conclusion": "failed",
                "is_blocking": True,
                "kind": "ado_status",
            },
        ],
    }

    evaluated = evaluate_pr_policies(checks_payload, policy_config=cfg)
    by_name = {c["name"]: c for c in evaluated["checks"]}
    assert by_name["example-policy-service/Compliance Aggregator"]["policy_kind"] == "composite"
    assert by_name["Status: Human Sign-Off"]["policy_kind"] == "human"
    assert by_name["Advisory Size Check"]["policy_kind"] == "advisory"

    summary = evaluated["policy_summary"]
    assert summary["schema"] == EXTENSION_PROTOCOL_SCHEMA
    assert len(summary["human_gates"]) == 1 and summary["human_gates"][0]["satisfied"] is False
    assert len(summary["composite_policies"]) == 1
    assert summary["actionable_blocking"] == []
    assert summary["only_human_gates_remaining"] is True


def test_executable_policy_extension_sanitizes_env_and_merges_barriers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ext_script = tmp_path / "ext_policy.py"
    ext_script.write_text(
        "\n".join([
            "import json, os, sys",
            "doc = json.loads(sys.stdin.read())",
            "assert 'GH_TOKEN' not in os.environ",
            "assert 'AZURE_DEVOPS_EXT_PAT' not in os.environ",
            "print(json.dumps({",
            "    'gates': [{'id': 'latest-iter-approval', 'kind': 'approval', 'satisfied': True}],",
            "    'barriers': [{'id': 'pre-review-attestation', 'active': True, 'summary': 'Re-review required'}],",
            "    'warnings': ['Custom extension ran'],",
            "}))",
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("GH_TOKEN", "should-not-leak")
    monkeypatch.setenv("AZURE_DEVOPS_EXT_PAT", "should-not-leak-either")

    cfg = PolicyObservationConfig(
        rules=(PolicyRule(kind="human", name="Human Sign-Off"),),
        extensions=(
            PolicyExtensionSpec(
                name="demo-ext",
                command=(sys.executable, str(ext_script)),
                timeout_s=10.0,
                trusted=True,
            ),
        ),
    )
    evaluated = evaluate_pr_policies(
        {
            "repo": "ExampleProj/example-app",
            "number": 88,
            "head_sha": "b" * 40,
            "state": "pending",
            "policy_evaluations_available": True,
            "provider": "azure-devops",
            "checks": [
                {"name": "Human Sign-Off", "status": "running", "is_blocking": True, "kind": "ado_policy"},
            ],
        },
        policy_config=cfg,
    )
    summary = evaluated["policy_summary"]
    assert summary["extension_errors"] == []
    assert len(summary["extension_gates"]) == 1
    assert summary["extension_gates"][0]["id"] == "latest-iter-approval"
    assert len(summary["barriers"]) == 1 and summary["barriers"][0]["active"] is True
    assert summary["warnings"] == ["[demo-ext] Custom extension ran"]
    # Active barrier prevents only_human_gates_remaining from reporting True.
    assert summary["only_human_gates_remaining"] is False


def test_untrusted_inrepo_policy_extension_refuses_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ALLOW_INREPO_EXTENSIONS_ENV, raising=False)
    cfg = extract_policy_observation_config(
        {
            "observation": {
                "policy_rules": [{"name": "Human Sign-Off", "kind": "human"}],
                "policy_extensions": [{"name": "untrusted", "command": [sys.executable, "-c", "print('{}')"]}],
            }
        },
        source="inrepo-committed",
    )
    assert cfg is not None
    evaluated = evaluate_pr_policies(
        {
            "repo": "ExampleProj/example-app",
            "number": 99,
            "head_sha": "c" * 40,
            "state": "pending",
            "policy_evaluations_available": True,
            "provider": "azure-devops",
            "checks": [
                {"name": "Human Sign-Off", "status": "running", "is_blocking": True, "kind": "ado_policy"},
            ],
        },
        policy_config=cfg,
    )
    summary = evaluated["policy_summary"]
    assert len(summary["extension_errors"]) == 1
    assert "untrusted_inrepo_policy_extension_refused" in summary["extension_errors"][0]["error"]
    assert summary["only_human_gates_remaining"] is False
