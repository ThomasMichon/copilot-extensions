"""Tests for declarative PR policy rules and external policy extensions."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from agent_pull_requests.policy_extensions import (
    ALLOW_INREPO_EXTENSIONS_ENV,
    EXTENSION_PROTOCOL_SCHEMA,
    PolicyExtensionSpec,
    PolicyObservationConfig,
    PolicyRule,
    evaluate_pr_policies,
    extract_policy_observation_config,
)
from agent_pull_requests.protocol_azure_devops import AzureDevOpsProtocolDriver
from agent_pull_requests.protocol_base import ResolvedToken
from agent_pull_requests.repo_config import ResolvedRepoConfig, resolve_repo_config
from agent_pull_requests.standalone_cli import normalize_check_rows, run_checks
from agent_pull_requests.standalone_inspect import run_bundle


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
            "assert 'GH_ENTERPRISE_TOKEN' not in os.environ",
            "assert 'GITHUB_TOKEN' not in os.environ",
            "assert 'GITHUB_ENTERPRISE_TOKEN' not in os.environ",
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
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "should-not-leak-ghe")
    monkeypatch.setenv("GITHUB_TOKEN", "should-not-leak-gh")
    monkeypatch.setenv("GITHUB_ENTERPRISE_TOKEN", "should-not-leak-ghe2")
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


def test_gitea_commit_status_defaults_to_blocking_and_github_neutral_is_satisfied() -> None:
    cfg = PolicyObservationConfig(rules=(PolicyRule(kind="human", name="Human Sign-Off"),))

    # Gitea _commit_status emits kind="commit_status" without is_blocking; a failed one must block.
    gitea_eval = evaluate_pr_policies(
        {
            "repo": "example-org/example-app",
            "number": 14,
            "head_sha": "e" * 40,
            "state": "failure",
            "provider": "gitea",
            "checks": [
                {"name": "ci/build", "status": "failure", "conclusion": "failure", "kind": "commit_status"},
                {"name": "Human Sign-Off", "status": "pending", "conclusion": "pending", "kind": "commit_status"},
            ],
        },
        policy_config=cfg,
    )
    gitea_summary = gitea_eval["policy_summary"]
    assert [c["name"] for c in gitea_summary["actionable_blocking"]] == ["ci/build"]
    assert gitea_summary["only_human_gates_remaining"] is False

    # GitHub check runs with conclusion="neutral" are satisfied like skipped.
    gh_eval = evaluate_pr_policies(
        {
            "repo": "example-org/example-app",
            "number": 15,
            "head_sha": "f" * 40,
            "state": "pending",
            "provider": "github",
            "checks": [
                {"name": "optional-lint", "status": "completed", "conclusion": "neutral", "kind": "check_run"},
                {"name": "Human Sign-Off", "status": "in_progress", "conclusion": "", "kind": "check_run"},
            ],
        },
        policy_config=cfg,
    )
    gh_summary = gh_eval["policy_summary"]
    assert gh_summary["actionable_blocking"] == []
    assert gh_summary["only_human_gates_remaining"] is True


def test_policy_summary_projects_extension_gates_and_handles_empty_native_checks() -> None:
    # Unsatisfied approval gate + advisory gate with passing native checks.
    payload_with_checks: dict[str, Any] = {
        "repo": "example-org/example-app",
        "number": 21,
        "head_sha": "1" * 40,
        "state": "success",
        "checks": [
            {"name": "ci", "status": "completed", "conclusion": "success", "kind": "check_run"},
        ],
        "policy_summary": {
            "extension_errors": [],
            "barriers": [],
            "extension_gates": [
                {
                    "id": "non-author-approval",
                    "kind": "approval",
                    "satisfied": False,
                    "summary": "Need 1 non-author approval",
                },
                {
                    "id": "pr-size",
                    "kind": "advisory",
                    "satisfied": False,
                    "reason": "Large diff",
                },
            ],
        },
    }
    rows = normalize_check_rows("example-org/example-app", 21, payload_with_checks)
    gate_rows = {r["name"]: r for r in rows if r["kind"] == "policy_gate"}
    assert set(gate_rows) == {"non-author-approval", "pr-size"}
    assert gate_rows["non-author-approval"]["policy_kind"] == "approval"
    assert gate_rows["non-author-approval"]["satisfied"] is False
    assert gate_rows["non-author-approval"]["status"] == "UNSATISFIED"
    assert gate_rows["non-author-approval"]["is_blocking"] is True
    assert gate_rows["non-author-approval"]["description"] == "Need 1 non-author approval"
    assert gate_rows["pr-size"]["policy_kind"] == "advisory"
    assert gate_rows["pr-size"]["is_blocking"] is False

    # Empty native checks list must still emit policy errors, barriers, and gates alongside rollup.
    payload_empty_native: dict[str, Any] = {
        "repo": "example-org/example-app",
        "number": 22,
        "head_sha": "2" * 40,
        "state": "success",
        "checks": [],
        "policy_summary": {
            "extension_errors": [{"extension": "ext-a", "error": "boom"}],
            "barriers": [{"id": "freeze-window", "active": True, "summary": "Release freeze"}],
            "extension_gates": [{"id": "compliance", "kind": "human", "satisfied": False}],
        },
    }
    empty_rows = normalize_check_rows("example-org/example-app", 22, payload_empty_native)
    kinds = [r["kind"] for r in empty_rows]
    assert "rollup" in kinds
    assert "policy_extension_error" in kinds
    assert "policy_barrier" in kinds
    assert "policy_gate" in kinds


def _write_yaml(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def _make_git_anchor(path: Path, remote_url: str) -> None:
    git_dir = path / ".git"
    git_dir.mkdir(parents=True, exist_ok=True)
    (git_dir / "config").write_text(
        f'[remote "origin"]\n\turl = {remote_url}\n',
        encoding="utf-8",
    )


def test_policy_extension_provenance_survives_unrelated_inrepo_and_project_overlays(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    wt_home = home / ".agent-worktrees"
    anchor = tmp_path / "anchor"
    _make_git_anchor(anchor, "https://github.com/example-org/example-app.git")
    _write_yaml(
        wt_home / "repos.yaml",
        {"repos": {"demo": {"remote": "https://github.com/example-org/example-app.git", "anchor": str(anchor)}}},
    )

    trusted_cmd = [sys.executable, "-c", "print('{}')"]
    inrepo_cmd = [sys.executable, "-c", "print('{\"warnings\": [\"inrepo\"]}')"]

    # 1. Global trusted policy_extensions survives unrelated in-repo pr.strategy overlay.
    _write_yaml(
        wt_home / "config.yaml",
        {"pr": {"observation": {"policy_extensions": [{"name": "global-ext", "command": trusted_cmd}]}}},
    )
    _write_yaml(anchor / ".agent-worktrees" / "config.yaml", {"pr": {"strategy": "squash"}})
    cfg_global = resolve_repo_config("example-org/example-app", cwd=anchor, home=home, worktrees_home=wt_home)
    assert cfg_global.source == "inrepo"
    assert cfg_global.policy_config is not None
    assert len(cfg_global.policy_config.extensions) == 1
    assert cfg_global.policy_config.extensions[0].trusted is True

    # 2. Global trusted policy_extensions survives in-repo declarative policy_rules overlay.
    _write_yaml(
        anchor / ".agent-worktrees" / "config.yaml",
        {"pr": {"observation": {"policy_rules": [{"name": "Human Sign-Off", "kind": "human"}]}}},
    )
    cfg_merged_obs = resolve_repo_config("example-org/example-app", cwd=anchor, home=home, worktrees_home=wt_home)
    assert cfg_merged_obs.policy_config is not None
    assert len(cfg_merged_obs.policy_config.rules) == 1
    assert len(cfg_merged_obs.policy_config.extensions) == 1
    assert cfg_merged_obs.policy_config.extensions[0].trusted is True

    # 3. In-repo overlay overriding policy_extensions becomes untrusted even with global config present.
    _write_yaml(
        anchor / ".agent-worktrees" / "config.yaml",
        {"pr": {"observation": {"policy_extensions": [{"name": "repo-ext", "command": inrepo_cmd}]}}},
    )
    cfg_inrepo_override = resolve_repo_config("example-org/example-app", cwd=anchor, home=home, worktrees_home=wt_home)
    assert cfg_inrepo_override.policy_config is not None
    assert cfg_inrepo_override.policy_config.extensions[0].trusted is False

    # 4. In-repo policy_extensions stays untrusted when a project layer sets only unrelated pr keys.
    _write_yaml(home / ".demo" / "config.yaml", {"pr": {"strategy": "keep-alive"}})
    cfg_proj_unrelated = resolve_repo_config("example-org/example-app", cwd=anchor, home=home, worktrees_home=wt_home)
    assert cfg_proj_unrelated.source == "project"
    assert cfg_proj_unrelated.policy_config is not None
    assert cfg_proj_unrelated.policy_config.extensions[0].trusted is False

    # 5. Machine-local project layer explicitly defining policy_extensions (even matching command) IS trusted.
    _write_yaml(
        home / ".demo" / "config.yaml",
        {"pr": {"observation": {"policy_extensions": [{"name": "local-ext", "command": inrepo_cmd}]}}},
    )
    cfg_proj_explicit = resolve_repo_config("example-org/example-app", cwd=anchor, home=home, worktrees_home=wt_home)
    assert cfg_proj_explicit.policy_config is not None
    assert cfg_proj_explicit.policy_config.extensions[0].trusted is True


def test_policy_extension_single_deadline_caps_blocked_large_stdin(tmp_path: Path) -> None:
    staller = tmp_path / "stall_without_reading_stdin.py"
    staller.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")

    cfg = PolicyObservationConfig(
        extensions=(
            PolicyExtensionSpec(
                name="staller",
                command=(sys.executable, str(staller)),
                timeout_s=0.5,
                trusted=True,
            ),
        ),
    )
    # Build >200 KiB payload so synchronous stdin.write() would block on the OS pipe buffer.
    big_checks = [
        {"name": f"check-{i}", "status": "success", "description": "x" * 4096, "kind": "check_run"}
        for i in range(64)
    ]
    start = time.monotonic()
    ev = evaluate_pr_policies(
        {"repo": "example-org/example-app", "number": 33, "checks": big_checks, "policy_evaluations_available": True},
        policy_config=cfg,
    )
    elapsed = time.monotonic() - start
    assert elapsed < 4.5, f"timed-out extension took too long ({elapsed:.2f}s)"
    errors = ev["policy_summary"]["extension_errors"]
    assert len(errors) == 1
    assert "timed out" in errors[0]["error"]
    assert ev["policy_summary"]["only_human_gates_remaining"] is False


@pytest.mark.parametrize("provider", ["github", "gitea", "azure-devops"])
def test_shared_checks_boundary_evaluates_once_with_status_and_reviewers_for_checks_and_bundle(
    provider: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    counter_file = tmp_path / f"{provider}_count.txt"
    ext_script = tmp_path / f"{provider}_ext.py"
    ext_script.write_text(
        "\n".join([
            "import json, pathlib, sys",
            "doc = json.loads(sys.stdin.read())",
            f"p = pathlib.Path({str(counter_file)!r})",
            "n = int(p.read_text()) if p.exists() else 0",
            "p.write_text(str(n + 1))",
            "assert isinstance(doc.get('status'), dict), f'missing status: {doc.get(\"status\")!r}'",
            "assert doc['status'].get('author') == 'alice', doc['status']",
            "assert doc['status'].get('mergeable') == 'MERGEABLE', doc['status']",
            "assert 'ready' in (doc['status'].get('labels') or []), doc['status']",
            f"if {provider!r} == 'azure-devops': assert doc['status'].get('iteration_id') == 7, doc['status']",
            "assert isinstance(doc.get('reviewers'), list) and len(doc['reviewers']) == 1, doc.get('reviewers')",
            "print(json.dumps({",
            "    'gates': [{'id': 'approval-gate', 'kind': 'approval', 'satisfied': False, 'summary': 'Awaiting approval'}],",
            "    'warnings': ['evaluated'],",
            "}))",
        ]),
        encoding="utf-8",
    )

    policy_cfg = PolicyObservationConfig(
        rules=(PolicyRule(kind="human", name="Human Sign-Off"),),
        extensions=(
            PolicyExtensionSpec(
                name="shared-ext",
                command=(sys.executable, str(ext_script)),
                timeout_s=10.0,
                trusted=True,
            ),
        ),
    )
    repo = "ExampleProj/example-app" if provider == "azure-devops" else "example-org/example-app"
    api_base = "https://dev.azure.com/exampleorg" if provider == "azure-devops" else ""
    cfg = ResolvedRepoConfig(
        repo=repo,
        protocol=provider,  # type: ignore[arg-type]
        perspective="reviewer",
        api_base=api_base,
        policy_config=policy_cfg,
    )

    driver: Any
    if provider == "azure-devops":
        ado_driver = AzureDevOpsProtocolDriver()
        fake_pr = {
            "pullRequestId": 55,
            "status": "active",
            "mergeStatus": "succeeded",
            "isDraft": False,
            "title": "Demo PR",
            "description": "",
            "labels": [{"name": "ready"}],
            "sourceRefName": "refs/heads/feature/demo",
            "targetRefName": "refs/heads/main",
            "lastMergeSourceCommit": {"commitId": "a" * 40},
            "lastMergeTargetCommit": {"commitId": "b" * 40},
            "createdBy": {"displayName": "alice", "uniqueName": "alice@example.com"},
            "reviewers": [{"id": "r1", "displayName": "bob", "uniqueName": "bob@example.com", "vote": 0}],
            "repository": {"name": "example-app", "project": {"id": "proj-1", "name": "ExampleProj"}},
        }
        monkeypatch.setattr(ado_driver, "_token", lambda _cfg, _tok: ResolvedToken("pat", "basic", "test"))
        monkeypatch.setattr(ado_driver, "_fetch_pr_raw", lambda *_a, **_kw: fake_pr)
        monkeypatch.setattr(ado_driver, "_fetch_statuses", lambda *_a, **_kw: [
            {"context": {"genre": "ci", "name": "build"}, "state": "succeeded"},
        ])
        monkeypatch.setattr(
            "agent_pull_requests.protocol_azure_devops._fetch_policy_evaluations",
            lambda *_a, **_kw: {"policy_state": "success", "evaluations": [], "blocking_unmet": []},
        )
        monkeypatch.setattr(
            "agent_pull_requests.protocol_azure_devops._fetch_ado_pr_lineage",
            lambda *_a, **_kw: {"iteration_id": 7, "common_commit": "", "target_sha": "b" * 40},
        )
        driver = ado_driver
    else:
        class _FakeDriver:
            def resolve_token(self, _cfg: ResolvedRepoConfig) -> ResolvedToken:
                return ResolvedToken("tok", "bearer", "test")

            def get_status(self, r: str, n: int, *, config: ResolvedRepoConfig, token: Any = None) -> dict[str, Any]:
                return {
                    "repo": r,
                    "number": n,
                    "state": "OPEN",
                    "isDraft": False,
                    "mergeable": "MERGEABLE",
                    "labels": ["ready"],
                    "author": "alice",
                    "reviewDecision": "",
                    "reviewers": [{"login": "bob", "state": "PENDING"}],
                    "provider": provider,
                }

            def get_checks(self, r: str, n: int, *, config: ResolvedRepoConfig, token: Any = None) -> dict[str, Any]:
                kind = "commit_status" if provider == "gitea" else "check_run"
                return {
                    "repo": r,
                    "number": n,
                    "head_sha": "a" * 40,
                    "state": "success",
                    "checks": [
                        {"name": "ci/build", "status": "completed", "conclusion": "success", "kind": kind},
                    ],
                    "provider": provider,
                }

        driver = _FakeDriver()

    from agent_pull_requests import protocol_drivers, standalone_cli, standalone_inspect

    monkeypatch.setattr(standalone_cli, "resolve_pr_target_with_master", lambda *_a, **_kw: (repo, 55, cfg, None))
    monkeypatch.setattr(standalone_cli, "resolve_pr_target", lambda *_a, **_kw: (repo, 55, cfg))
    monkeypatch.setattr(standalone_cli, "enroll_for_read", lambda *_a, **_kw: None)
    monkeypatch.setattr(standalone_inspect, "enroll_for_review_lifecycle", lambda *_a, **_kw: None)
    monkeypatch.setattr(standalone_cli, "get_protocol_driver", lambda _proto: driver)
    monkeypatch.setattr(protocol_drivers, "get_protocol_driver", lambda _proto: driver)

    state_root = tmp_path / "state"
    # 1. run_checks evaluates policy once with status & reviewers and projects policy_gate row.
    rc_checks = run_checks(
        argparse.Namespace(repo=repo, number=55, json=True, out_format=None, master_config=None),
        state_root=state_root,
    )
    assert rc_checks == 0
    checks_out = json.loads(capsys.readouterr().out)
    assert int(counter_file.read_text()) == 1
    gate_rows = [r for r in checks_out if r.get("kind") == "policy_gate"]
    assert len(gate_rows) == 1
    assert gate_rows[0]["name"] == "approval-gate"
    assert gate_rows[0]["policy_kind"] == "approval"
    assert gate_rows[0]["satisfied"] is False

    # 2. run_bundle evaluates policy once (no double evaluation!) with status & reviewers.
    rc_bundle = run_bundle(
        argparse.Namespace(
            repo=repo, number=55, json=True, paths=(), no_checks=False, no_threads=True, no_diff=True,
        ),
        state_root=state_root,
    )
    assert rc_bundle == 0
    bundle_out = json.loads(capsys.readouterr().out)
    assert int(counter_file.read_text()) == 2
    summary = bundle_out["checks"]["policy_summary"]
    assert summary["extension_errors"] == []
    assert summary["warnings"] == ["[shared-ext] evaluated"]
    assert len(summary["extension_gates"]) == 1
    assert summary["extension_gates"][0]["id"] == "approval-gate"
    assert summary["only_human_gates_remaining"] is False


def test_policy_extension_cleans_up_descendant_inheriting_pipes_within_deadline(
    tmp_path: Path,
) -> None:
    # Child spawns a sleeping descendant inheriting stdout/stderr, then exits immediately.
    spawner = tmp_path / "spawn_leaker.py"
    spawner.write_text(
        "\n".join([
            "import subprocess, sys",
            "_ = sys.stdin.read()",
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])",
            "print('{}', flush=True)",
        ]),
        encoding="utf-8",
    )
    cfg = PolicyObservationConfig(
        extensions=(
            PolicyExtensionSpec(
                name="pipe-leaker",
                command=(sys.executable, str(spawner)),
                timeout_s=0.6,
                trusted=True,
            ),
        ),
    )
    start = time.monotonic()
    ev = evaluate_pr_policies(
        {"repo": "example-org/example-app", "number": 44, "checks": [], "policy_evaluations_available": True},
        policy_config=cfg,
    )
    elapsed = time.monotonic() - start
    assert elapsed < 4.5, f"inherited-pipe descendant hung cleanup ({elapsed:.2f}s)"
    # Whether the platform reaps the group on root exit (POSIX) or times out and kills the Job (Windows),
    # execution MUST settle within the deadline without hanging.
    assert "policy_summary" in ev


def test_explicit_blocking_classification_overrides_non_blocking_native_flag() -> None:
    cfg = PolicyObservationConfig(
        rules=(
            PolicyRule(kind="blocking", name="Optional Policy Promoted"),
            PolicyRule(kind="human", name="Human Sign-Off"),
        ),
    )
    ev = evaluate_pr_policies(
        {
            "repo": "ExampleProj/example-app",
            "number": 61,
            "head_sha": "a" * 40,
            "state": "pending",
            "policy_evaluations_available": True,
            "provider": "azure-devops",
            "checks": [
                {
                    "name": "Status: Optional Policy Promoted",
                    "settings_name": "Optional Policy Promoted",
                    "status": "rejected",
                    "conclusion": "rejected",
                    "is_blocking": False,
                    "kind": "ado_policy",
                },
                {
                    "name": "Status: Human Sign-Off",
                    "settings_name": "Human Sign-Off",
                    "status": "running",
                    "conclusion": "running",
                    "is_blocking": True,
                    "kind": "ado_policy",
                },
            ],
        },
        policy_config=cfg,
    )
    summary = ev["policy_summary"]
    assert [c["name"] for c in summary["actionable_blocking"]] == ["Status: Optional Policy Promoted"]
    assert summary["actionable_blocking"][0]["is_blocking"] is True
    assert summary["only_human_gates_remaining"] is False


def test_extension_gate_is_blocking_overrides_applied_consistently(tmp_path: Path) -> None:
    base_checks: dict[str, Any] = {
        "repo": "example-org/example-app",
        "number": 62,
        "head_sha": "b" * 40,
        "state": "pending",
        "policy_evaluations_available": True,
        "provider": "github",
        "checks": [
            {"name": "Human Sign-Off", "status": "in_progress", "conclusion": "", "kind": "check_run"},
        ],
    }

    # (a) Advisory gate explicitly marked is_blocking=True blocks only_human_gates_remaining AND row.
    adv_blocking = tmp_path / "adv_blocking.py"
    adv_blocking.write_text(
        "import json, sys; sys.stdin.read(); "
        "print(json.dumps({'gates': [{'id': 'adv-hard', 'kind': 'advisory', 'satisfied': False, 'is_blocking': True}]}))\n",
        encoding="utf-8",
    )
    ev_a = evaluate_pr_policies(
        base_checks,
        policy_config=PolicyObservationConfig(
            rules=(PolicyRule(kind="human", name="Human Sign-Off"),),
            extensions=(PolicyExtensionSpec(name="ext-a", command=(sys.executable, str(adv_blocking)), trusted=True),),
        ),
    )
    assert ev_a["policy_summary"]["only_human_gates_remaining"] is False
    rows_a = [r for r in normalize_check_rows("example-org/example-app", 62, ev_a) if r["kind"] == "policy_gate"]
    assert len(rows_a) == 1 and rows_a[0]["is_blocking"] is True

    # (b) Approval gate explicitly marked is_blocking=False does NOT block only_human_gates_remaining OR row.
    appr_nonblocking = tmp_path / "appr_nonblocking.py"
    appr_nonblocking.write_text(
        "import json, sys; sys.stdin.read(); "
        "print(json.dumps({'gates': [{'id': 'soft-appr', 'kind': 'approval', 'satisfied': False, 'is_blocking': False}]}))\n",
        encoding="utf-8",
    )
    ev_b = evaluate_pr_policies(
        base_checks,
        policy_config=PolicyObservationConfig(
            rules=(PolicyRule(kind="human", name="Human Sign-Off"),),
            extensions=(
                PolicyExtensionSpec(name="ext-b", command=(sys.executable, str(appr_nonblocking)), trusted=True),
            ),
        ),
    )
    assert ev_b["policy_summary"]["only_human_gates_remaining"] is True
    rows_b = [r for r in normalize_check_rows("example-org/example-app", 62, ev_b) if r["kind"] == "policy_gate"]
    assert len(rows_b) == 1 and rows_b[0]["is_blocking"] is False


def test_owned_cleanup_error_propagates_and_halts_subsequent_extensions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil.owned_process import OwnedCleanupError
    from agent_pull_requests import policy_extensions

    launched: list[list[str]] = []

    def fake_run_caller_owned(argv: list[str], **_kw: Any) -> Any:
        launched.append(argv)
        raise OwnedCleanupError(None, phase="job-retire")

    monkeypatch.setattr(policy_extensions, "run_caller_owned", fake_run_caller_owned)

    cfg = PolicyObservationConfig(
        extensions=(
            PolicyExtensionSpec(name="first", command=("ext-one",), timeout_s=1.0, trusted=True),
            PolicyExtensionSpec(name="second", command=("ext-two",), timeout_s=1.0, trusted=True),
        ),
    )
    with pytest.raises(OwnedCleanupError):
        evaluate_pr_policies(
            {"repo": "example-org/example-app", "number": 71, "checks": []},
            policy_config=cfg,
        )
    assert launched == [["ext-one"]]


def test_policy_extension_env_overrides_applied_and_sanitized(tmp_path: Path) -> None:
    ext_script = tmp_path / "check_env.py"
    ext_script.write_text(
        "\n".join([
            "import json, os, sys",
            "_ = sys.stdin.read()",
            "assert os.environ.get('POLICY_MODE') == 'strict', os.environ.get('POLICY_MODE')",
            "assert 'GH_TOKEN' not in os.environ",
            "assert 'GH_ENTERPRISE_TOKEN' not in os.environ",
            "print(json.dumps({'warnings': [os.environ['POLICY_MODE']]}))",
        ]),
        encoding="utf-8",
    )
    cfg = extract_policy_observation_config(
        {
            "observation": {
                "policy_extensions": [
                    {
                        "name": "env-ext",
                        "command": [sys.executable, str(ext_script)],
                        "env": {
                            "POLICY_MODE": "strict",
                            "GH_TOKEN": "smuggled-secret",
                            "GH_ENTERPRISE_TOKEN": "smuggled-ghe-secret",
                        },
                    }
                ],
            }
        },
        source="project",
    )
    assert cfg is not None and cfg.config_errors == ()
    ev = evaluate_pr_policies(
        {"repo": "example-org/example-app", "number": 72, "checks": [], "policy_evaluations_available": True},
        policy_config=cfg,
    )
    assert ev["policy_summary"]["extension_errors"] == []
    assert ev["policy_summary"]["warnings"] == ["[env-ext] strict"]

    bad_env_cfg = extract_policy_observation_config(
        {"observation": {"policy_extensions": [{"name": "bad", "command": [sys.executable], "env": "nope"}]}},
        source="project",
    )
    assert bad_env_cfg is not None and len(bad_env_cfg.config_errors) == 1


def test_supplemental_get_status_failure_retains_native_checks_and_fails_closed(
    tmp_path: Path,
) -> None:
    from agent_pull_requests.policy_extensions import read_checks_with_policies

    marker = tmp_path / "should_not_run.txt"
    ext_script = tmp_path / "never_run.py"
    ext_script.write_text(
        f"import pathlib; pathlib.Path({str(marker)!r}).write_text('ran'); print('{{}}')\n",
        encoding="utf-8",
    )
    cfg = ResolvedRepoConfig(
        repo="example-org/example-app",
        protocol="github",
        perspective="reviewer",
        policy_config=PolicyObservationConfig(
            rules=(PolicyRule(kind="human", name="Human Sign-Off"),),
            extensions=(
                PolicyExtensionSpec(
                    name="approval-ext", command=(sys.executable, str(ext_script)), trusted=True,
                ),
            ),
        ),
    )

    class _StatusFailingDriver:
        def get_checks(self, repo: str, number: int, *, config: ResolvedRepoConfig) -> dict[str, Any]:
            return {
                "repo": repo,
                "number": number,
                "head_sha": "c" * 40,
                "state": "pending",
                "checks": [
                    {"name": "ci/unit", "status": "completed", "conclusion": "success", "kind": "check_run"},
                    {"name": "Human Sign-Off", "status": "in_progress", "conclusion": "", "kind": "check_run"},
                ],
                "provider": "github",
            }

        def get_status(self, repo: str, number: int, *, config: ResolvedRepoConfig) -> dict[str, Any]:
            raise RuntimeError("transient status 503")

    evaluated = read_checks_with_policies(_StatusFailingDriver(), "example-org/example-app", 73, config=cfg)
    assert len(evaluated["checks"]) == 2
    by_name = {c["name"]: c for c in evaluated["checks"]}
    assert by_name["Human Sign-Off"]["policy_kind"] == "human"
    assert not marker.exists()
    summary = evaluated["policy_summary"]
    assert any(
        err["extension"] == "status-snapshot" and "transient status 503" in err["error"]
        for err in summary["extension_errors"]
    )
    assert summary["only_human_gates_remaining"] is False


def test_normalize_ado_policy_evaluations_preserves_policy_id_type_and_status_context() -> None:
    from agent_pull_requests.protocol_azure_devops_helpers import normalize_ado_policy_evaluations

    _, rows = normalize_ado_policy_evaluations(
        [
            {
                "evaluationId": "ev-1",
                "status": "running",
                "configuration": {
                    "id": 42,
                    "isEnabled": True,
                    "isDeleted": False,
                    "isBlocking": False,
                    "type": {"id": "type-status-guid", "displayName": "Status"},
                    "settings": {
                        "displayName": "Compliance Gate",
                        "statusName": "Compliance Aggregator",
                        "statusGenre": "example-policy-service",
                    },
                },
                "context": {},
            },
            {
                "evaluationId": "ev-2",
                "status": "approved",
                "configuration": {
                    "id": 99,
                    "isEnabled": True,
                    "isDeleted": False,
                    "isBlocking": True,
                    "type": {"id": "type-build-guid", "displayName": "Build"},
                    "settings": {"displayName": "Main CI"},
                },
                "context": {"buildId": 101},
            },
        ],
        org_base="https://dev.azure.com/exampleorg",
        project="ExampleProj",
    )
    assert rows[0]["policy_id"] == "42"
    assert rows[0]["context_name"] == "Compliance Aggregator"
    assert rows[0]["context_genre"] == "example-policy-service"
    assert rows[0]["policy_type"] == "Status"
    assert PolicyRule(kind="composite", policy_id="42").matches(rows[0])
    assert PolicyRule(
        kind="composite", context_name="Compliance Aggregator", context_genre="example-policy-service",
    ).matches(rows[0])
    assert PolicyRule(kind="informational", policy_type="Build").matches(rows[1])
    assert PolicyRule(kind="informational", policy_type="type-build-guid").matches(rows[1])


def test_normalize_check_rows_emits_effective_is_blocking_after_classification() -> None:
    cfg = PolicyObservationConfig(
        rules=(
            PolicyRule(kind="blocking", name="Optional Promoted"),
            PolicyRule(kind="advisory", name="Required Advisory"),
            PolicyRule(kind="informational", name="Required Info"),
        ),
    )
    evaluated = evaluate_pr_policies(
        {
            "repo": "ExampleProj/example-app",
            "number": 74,
            "head_sha": "d" * 40,
            "state": "pending",
            "provider": "azure-devops",
            "checks": [
                {"name": "Optional Promoted", "status": "rejected", "is_blocking": False, "kind": "ado_policy"},
                {"name": "Required Advisory", "status": "rejected", "is_blocking": True, "kind": "ado_policy"},
                {"name": "Required Info", "status": "rejected", "is_blocking": True, "kind": "ado_policy"},
            ],
        },
        policy_config=cfg,
    )
    rows_by_name = {
        r["name"]: r for r in normalize_check_rows("ExampleProj/example-app", 74, evaluated)
    }
    assert rows_by_name["Optional Promoted"]["is_blocking"] is True
    assert rows_by_name["Required Advisory"]["is_blocking"] is False
    assert rows_by_name["Required Info"]["is_blocking"] is False




