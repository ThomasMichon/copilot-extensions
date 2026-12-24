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


def test_custom_token_env_stripped_reclassification_recomputed_and_malformed_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ext_script = tmp_path / "reclassify.py"
    ext_script.write_text(
        "\n".join([
            "import json, os, sys",
            "_ = sys.stdin.read()",
            "assert 'MY_CUSTOM_FORGE_PAT' not in os.environ",
            "print(json.dumps({'classifications': [{'name': 'Custom Gate', 'kind': 'human'}]}))",
        ]),
        encoding="utf-8",
    )
    monkeypatch.setenv("MY_CUSTOM_FORGE_PAT", "top-secret")

    # Even when merged source is machine-local, an extension originating from inrepo_pr stays untrusted.
    inrepo_cfg = extract_policy_observation_config(
        {"observation": {"policy_extensions": [{"name": "inrepo-ext", "command": [sys.executable, str(ext_script)]}]}},
        source="machine-local",
        inrepo_pr={"observation": {"policy_extensions": [{"name": "inrepo-ext", "command": [sys.executable, str(ext_script)]}]}},
    )
    assert inrepo_cfg is not None and inrepo_cfg.extensions[0].trusted is False

    # Reclassifying an unsatisfied blocking check to human recomputes human_gates and actionable_blocking.
    cfg = PolicyObservationConfig(
        extensions=(PolicyExtensionSpec(name="recls", command=(sys.executable, str(ext_script)), trusted=True),),
    )
    ev = evaluate_pr_policies(
        {
            "repo": "octo/demo",
            "number": 12,
            "head_sha": "d" * 40,
            "state": "pending",
            "policy_evaluations_available": True,
            "provider": "github",
            "checks": [{"name": "Custom Gate", "status": "pending", "is_blocking": True, "kind": "check_run"}],
        },
        policy_config=cfg,
        extra_secret_envs=("MY_CUSTOM_FORGE_PAT",),
    )
    assert ev["policy_summary"]["actionable_blocking"] == []
    assert len(ev["policy_summary"]["human_gates"]) == 1
    assert ev["policy_summary"]["only_human_gates_remaining"] is True

    # Malformed config records explicit extension_errors and prevents only_human_gates_remaining.
    bad_cfg = extract_policy_observation_config(
        {"observation": {"policy_extensions": [{"name": "broken", "command": "not-a-list", "required": True}]}},
        source="related",
    )
    assert bad_cfg is not None and len(bad_cfg.config_errors) == 1
    ev_bad = evaluate_pr_policies(
        {"repo": "octo/demo", "number": 12, "checks": [], "policy_evaluations_available": True},
        policy_config=bad_cfg,
    )
    assert len(ev_bad["policy_summary"]["extension_errors"]) == 1
    assert ev_bad["policy_summary"]["only_human_gates_remaining"] is False

