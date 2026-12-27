"""Trusted metadata wiring, event repair, and automation origin contracts."""
import importlib.util
import json
from pathlib import Path
from typing import Any

import yaml

# Collect the partition and admission cases through the existing metadata entrypoint.
from test_metadata_consolidation_preflight import (
    baseline_fixture as baseline_fixture,
    metadata_snapshot as metadata_snapshot,
    metadata_workflows as metadata_workflows,
    resolved_pulls as resolved_pulls,
    test_actual_selected_main_gate_on_real_git_candidate as test_actual_selected_main_gate_on_real_git_candidate,
    test_dry_run_binds_disposable_git_heads_and_shares_guard_steps as test_dry_run_binds_disposable_git_heads_and_shares_guard_steps,
    test_source_keeps_job_permissions_and_promotion_consumer as test_source_keeps_job_permissions_and_promotion_consumer,
    test_source_partition_keeps_current_and_departed_head_obligations as test_source_partition_keeps_current_and_departed_head_obligations,
    test_source_workflow_admission_counts as test_source_workflow_admission_counts,
)

ROOT = Path(__file__).resolve().parents[1]


def load(name: str) -> Any:
    text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
    if name.endswith(".md"):
        text = text.removeprefix("---\n").split("\n---\n", 1)[0]
    return yaml.load(text, Loader=yaml.BaseLoader)


def test_metadata_events_and_trusted_checkout_do_not_execute_pr_content() -> None:
    workflow = load("workflow-lockdown-guard.yml")
    assert "pull_request_target" not in workflow["on"]
    assert workflow["on"]["workflow_run"] == {
        "workflows": ["Pull request signal"], "types": ["completed"],
    }
    assert "source-attribution" not in workflow["jobs"]
    guard = workflow["jobs"]["workflow-lockdown-guard"]
    assert guard["name"] == "evaluate-pr-guards (#${{ join(matrix.group.numbers, ', #') }})"
    assert guard["needs"] == ["resolve", "resolve-guards"]
    assert guard["if"] == (
        "!cancelled() && (needs.resolve-guards.outputs.head_groups || needs.resolve.outputs.head_groups || '[]') != '[]' && "
        "(github.event_name != 'workflow_run' || github.event.workflow_run.event != 'pull_request_review')"
    )
    assert guard["strategy"]["matrix"]["group"] == (
        "${{ fromJSON(needs.resolve-guards.outputs.head_groups || needs.resolve.outputs.head_groups || '[]') }}"
    )
    assert guard["concurrency"] == {
        "group": "workflow-lockdown-guard-${{ github.repository }}-${{ matrix.group.head }}",
        "cancel-in-progress": "false", "queue": "max",
    }
    assert workflow["jobs"]["resolve"]["outputs"]["head_groups"] == "${{ steps.resolve.outputs.head_groups }}"
    assert workflow["jobs"]["resolve"]["outputs"]["review_pulls"] == "${{ steps.resolve.outputs.review_pulls }}"
    checkout = next(step for step in guard["steps"] if step.get("id") == "checkout")
    assert checkout["uses"] == "actions/checkout@11d5960a326750d5838078e36cf38b85af677262"
    assert checkout["with"] == {
        "ref": "${{ github.workflow_sha }}", "persist-credentials": "false", "fetch-depth": "0",
    }
    install = next(
        step for step in guard["steps"]
        if step.get("name") == "Install locked metadata parser without lifecycle scripts"
    )
    assert install.get("working-directory", ".") == "."
    assert "always()" in install["if"]
    assert "github.event_name == 'workflow_run'" in install["if"]
    assert "github.event.workflow_run.event != 'pull_request_review'" in install["if"]
    assert install["run"] == (
        "python worktree-manager/scripts/picker-snapshot/install.py --directory .github/actions "
        "--health-module commonmark --health-module parse5"
    )
    reconcile = next(
        step for step in guard["steps"]
        if step.get("name") == "Require public-safe source metadata"
    )
    assert "always()" in reconcile["if"]
    assert "steps.install_parser.outcome == 'success'" in reconcile["if"]
    assert reconcile["env"] == {
        "PR_NUMBERS": "${{ toJSON(fromJSON(steps.resolve.outputs.guard_group || '{}').numbers) }}",
        "BOUND_HEAD": "${{ fromJSON(steps.resolve.outputs.guard_group || '{}').head }}",
    }
    assert "boundHead: process.env.BOUND_HEAD" in reconcile["with"]["script"]
    assert "required-pr-attribution.cjs" in reconcile["with"]["script"]
    assert ".backfill(" in reconcile["with"]["script"]
    assert reconcile["with"]["retries"] == "0"
    assert any(
        "protectedPrefixes" in step.get("with", {}).get("script", "")
        for step in guard["steps"]
    )


def test_existing_heads_refresh_from_default_branch_or_verified_promotion() -> None:
    workflow = load("workflow-lockdown-guard.yml")
    refresh = workflow["jobs"]["refresh-source-attribution"]
    assert workflow["on"]["push"]["branches"] == ["main"]
    assert "github.event.repository.default_branch" in refresh["if"]
    assert "refs/tags/" not in refresh["if"]
    assert refresh["permissions"] == {
        "contents": "read", "pull-requests": "read", "checks": "write", "statuses": "write",
    }
    guard, checkout, install, backfill = refresh["steps"]
    assert guard["if"] == "github.event_name == 'workflow_dispatch' && (inputs.promotion_sha != '' || inputs.promotion_run != '')"
    assert '"$RUN_REF" = "$DEFAULT_REF"' in guard["run"]
    assert '"$RUN_SHA" = "$WORKFLOW_SHA"' in guard["run"]
    assert "/compare/$EXPECTED_SHA...$WORKFLOW_SHA" in guard["run"]
    assert checkout["with"]["ref"] == "${{ inputs.promotion_sha || github.workflow_sha }}"
    assert checkout["uses"] == "actions/checkout@11d5960a326750d5838078e36cf38b85af677262"
    assert checkout["with"]["persist-credentials"] == "false"
    assert install.get("working-directory", ".") == "."
    assert install["run"] == (
        "python worktree-manager/scripts/picker-snapshot/install.py --directory .github/actions "
        "--health-module commonmark --health-module parse5"
    )
    assert ".backfill(" in backfill["with"]["script"]
    assert workflow["on"]["workflow_dispatch"]["inputs"]["pull_request_number"] == {
        "description": "Re-evaluate only this open dev PR's required checks (not a promotion)",
        "required": "false", "type": "string",
    }
    assert backfill["env"] == {"SOURCE_PULL_REQUEST": "${{ inputs.pull_request_number }}"}
    assert "pullRequest: process.env.SOURCE_PULL_REQUEST || undefined" in backfill["with"]["script"]
    assert backfill["with"]["retries"] == "0"
    # Review nudges follow the PR signal only; refreshes never bill a review.
    assert "workflow_run" in workflow["jobs"]["request-review"]["if"]


def test_departed_heads_are_signalled_without_a_privileged_departures_workflow() -> None:
    signal = load("pr-signal.yml")
    # A push's previous head rides along so consumers re-evaluate PRs left on it.
    assert "github.event.before" in signal["run-name"]
    assert "branches" not in signal["on"]["pull_request"]
    assert {"synchronize", "edited", "closed"} <= set(signal["on"]["pull_request"]["types"])
    assert signal["permissions"] == {}
    assert not (ROOT / ".github" / "workflows" / "source-attribution-departures.yml").exists()
    workflow = load("workflow-lockdown-guard.yml")
    assert "refresh-departed-source-attribution" not in workflow["jobs"]
    assert "matrix.group.numbers" in workflow["jobs"]["workflow-lockdown-guard"]["name"]


def test_contract_tests_are_wired_and_dev_cleanup_has_a_workflow_origin() -> None:
    workflow = load("ci.yml")
    assert set(workflow["on"]) == {"pull_request", "push", "workflow_dispatch"}
    assert workflow["on"]["push"]["branches"] == ["main", "dev"]
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["env"]["PROMOTION_UNIT_PROFILE"] == "copilot-extensions.promotion-units/v1"
    steps = workflow["jobs"]["checks"]["steps"]
    assert steps[0]["uses"] == "actions/checkout@v4"
    assert steps[0]["with"] == {
        "fetch-depth": "0", "ref": "${{ github.event.pull_request.head.sha || github.sha }}",
    }
    spec = importlib.util.spec_from_file_location(
        "metadata_trusted_ci_contract", ROOT / "tools" / "check-trusted-ci.py",
    )
    assert spec is not None and spec.loader is not None
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    assert guard.validate_workflow() == []
    purge = (ROOT / ".github" / "workflows" / "purge-consumed-changefiles.yml").read_text(encoding="utf-8")
    assert "agent-worktrees:source workflow=purge-consumed-changefiles run=$GITHUB_RUN_ID" in purge
    assert '"$origin"' in purge
    agentic = load("ci-failure-fix-attempt.md")
    assert agentic["safe-outputs"]["create-pull-request"]["base-branch"] == "dev"


def test_metadata_parser_is_exactly_pinned_with_integrity() -> None:
    directory = ROOT / ".github" / "actions"
    manifest = json.loads((directory / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((directory / "package-lock.json").read_text(encoding="utf-8"))
    assert manifest["dependencies"]["commonmark"] == "0.31.2"
    parser = lock["packages"]["node_modules/commonmark"]
    assert parser["version"] == manifest["dependencies"]["commonmark"]
    assert parser["integrity"].startswith("sha512-")
    assert manifest["dependencies"]["parse5"] == "7.2.1"
    assert lock["packages"]["node_modules/parse5"]["version"] == "7.2.1"
    for name, package in lock["packages"].items():
        if name:
            assert package["resolved"].startswith("https://registry.npmjs.org/")
            assert package["integrity"].startswith("sha512-")
