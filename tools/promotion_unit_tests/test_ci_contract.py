"""Pure workflow-data rejection cases for the compact unit-only CI profile."""

import builtins
import importlib.util
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml

SPEC = importlib.util.spec_from_file_location(
    "promotion_unit_trusted_ci", Path(__file__).resolve().parents[1] / "check-trusted-ci.py",
)
assert SPEC is not None and SPEC.loader is not None
GUARD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GUARD)
PROMOTION_UNIT_EXCLUSIONS = {
    "test_daemon_checker_is_in_the_existing_required_source_guard_step":
        "reads reviewed text without calling production code; unit evidence requires production call coverage",
}


def declarations() -> tuple[dict[str, Any], dict[str, Any]]:
    routing: dict[str, Any] = {
        "name": "Trusted CI periodic routing", "on": {"workflow_dispatch": ""},
        "permissions": {}, "jobs": {"periodic-route": {
            "runs-on": "ubuntu-latest", "permissions": {}, "steps": [{
                "name": "Identify the containerized integration destination",
                "run": 'echo "Integration runs in windows-coverage-rotation.yml; PR CI admits units only."',
            }],
        }},
    }
    ci: dict[str, Any] = {
        "name": "CI",
        "run-name": GUARD.UNIT_RUN_NAME,
        "on": {"pull_request": {
            "branches-ignore": ["main"],
            "types": ["opened", "reopened", "synchronize", "edited"],
        }},
        "env": {"PROMOTION_UNIT_PROFILE": "copilot-extensions.promotion-units/v1"},
        "jobs": {
            "checks": {"if": GUARD.SOURCE_JOB_CONDITION, "runs-on": "ubuntu-latest", "steps": [{
                "name": "Trusted self-hosted CI contract",
                "run": "python tools/check-trusted-ci.py",
            }, {
                "name": "Marketplace isolation inventory (report-only)",
                "if": GUARD.CODE_CONDITION + " && github.event_name != 'pull_request'",
                "run": "python tools/check-marketplace-isolation.py",
            }]},
            "unit-tests": {
                "if": GUARD.UNIT_JOB_CONDITION,
                "runs-on": "ubuntu-latest", "timeout-minutes": 10,
                "permissions": {"contents": "read", "actions": "read"},
                "outputs": {
                    "run": "${{ steps.impact.outputs.run }}",
                    "result": "${{ steps.units.outcome }}",
                    "mode": "${{ steps.units.outputs.mode }}",
                    "origin_run": "${{ steps.units.outputs.origin_run }}",
                    "origin_attempt": "${{ steps.units.outputs.origin_attempt }}",
                    "packet_sha256": "${{ steps.units.outputs.packet_sha256 }}",
                },
                "steps": [{
                    "id": "impact", "run": "ci_requires_units(event, base, head, read_diff)",
                }, {
                    "name": GUARD.MAIN_CONTROLLER_STEP, "if": GUARD.UNIT_CONDITION,
                    "run": GUARD.MAIN_CONTROLLER_COMMAND,
                }, {
                    "id": "units", "if": GUARD.UNIT_CONDITION,
                    "name": "Qualify exact-input PR units",
                    "env": {"GH_TOKEN": "${{ github.token }}"},
                    "run": GUARD.UNIT_COMMAND,
                }, {
                    "name": "Upload freshly executed PR unit evidence",
                    "uses": "actions/upload-artifact@v4",
                    "if": GUARD.UNIT_UPLOAD_CONDITION,
                    "with": {
                        "name": "${{ steps.units.outputs.artifact_name }}",
                        "path": "${{ runner.temp }}/promotion-unit-evidence/*",
                        "if-no-files-found": "error", "retention-days": 7,
                    },
                }],
            },
            "pr-gate": {
                "name": GUARD.UNIT_GATE_NAME,
                "if": GUARD.UNIT_GATE_CONDITION,
                "runs-on": "ubuntu-latest", "timeout-minutes": 15,
                "permissions": dict(GUARD.UNIT_GATE_PERMISSIONS),
                "needs": ["checks", "unit-tests"],
                "steps": [{
                    "name": "Require actual admitted unit evidence when selected",
                    "env": dict(GUARD.UNIT_GATE_ENV),
                    "run": GUARD.UNIT_GATE_SCRIPT,
                }],
            },
        },
    }
    ci["jobs"]["checks"]["steps"].extend([{
        "id": "source-ast-impact",
        "timeout-minutes": 2,
        "env": {
            "EVENT": "${{ github.event_name }}",
            "BASE": "${{ github.event.pull_request.base.sha }}",
            "HEAD": "${{ github.event.pull_request.head.sha }}",
        },
        "run": GUARD.SOURCE_AST_SCRIPT,
    }, *({"run": command, "if": GUARD.SOURCE_AST_CONDITION, "timeout-minutes": 6}
         for command in GUARD.SOURCE_AST_COMMANDS)])
    ci["jobs"]["checks"]["steps"].insert(1, {
        "id": "code-impact", "timeout-minutes": 2,
        "env": GUARD.CODE_IMPACT_ENV, "run": GUARD.CODE_IMPACT_SCRIPT,
    })
    ci["jobs"]["checks"]["steps"].extend({
        "run": command, "if": GUARD.CODE_CONDITION, "timeout-minutes": 6,
    } for command in (
        "python tools/typecheck.py --prepare",
        "python tools/typecheck.py --enforced",
    ))
    ci["jobs"]["checks"]["steps"].append({
        "run": "tools/check-pre-uv-tier",
        "if": GUARD.CODE_CONDITION,
        "timeout-minutes": 3,
    })
    ci["jobs"]["checks"]["steps"].append({
        "run": "python tools/check-changefile-presence.py --base base --head head",
        "if": GUARD.CHANGEFILE_CONDITION,
    })
    return routing, ci


def validate(tmp_path: Path, routing: dict[str, Any], ci: dict[str, Any]) -> list[str]:
    path = tmp_path / "trusted-ci.yml"
    # JSON is a YAML subset; scalar and malformed-YAML controls remain below.
    path.write_text(json.dumps(routing), encoding="utf-8")
    (tmp_path / "ci.yml").write_text(json.dumps(ci), encoding="utf-8")
    return cast(list[str], GUARD.validate_workflow(path))


@pytest.mark.parametrize("fallback", [False, True], ids=["accelerated", "fallback"])
def test_workflow_loader_preserves_scalar_strings_and_rejects_malformed_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback: bool,
) -> None:
    if fallback:
        monkeypatch.delattr(yaml, "CBaseLoader", raising=False)
    path = tmp_path / "workflow.yml"
    path.write_text("on: true\ncount: 7\nstamp: 2026-01-01\n", encoding="utf-8")
    assert GUARD._load(path) == ({"on": "true", "count": "7", "stamp": "2026-01-01"}, [])
    path.write_text("{", encoding="utf-8")
    value, errors = GUARD._load(path)
    assert value is None and errors and "cannot load" in errors[0]


def test_positive_compact_profile_has_no_self_hosted_pr_test_route(tmp_path: Path) -> None:
    routing, ci = declarations()
    assert validate(tmp_path, routing, ci) == []


@pytest.mark.parametrize("change", [
    {"if": None}, {"if": "false"}, {"continue-on-error": True},
    {"timeout-minutes": 30}, {"run": "echo compiled"},
])
def test_pre_uv_compilation_requires_bounded_code_admission(
    tmp_path: Path, change: dict[str, Any],
) -> None:
    routing, ci = declarations()
    step = next(step for step in ci["jobs"]["checks"]["steps"]
                if step.get("run") == "tools/check-pre-uv-tier")
    step.update(change)
    assert "pre-uv compilation requires prior code admission and its bounded required step" in validate(
        tmp_path, routing, ci,
    )


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "before-admission"])
def test_pre_uv_compilation_cannot_disappear_duplicate_or_precede_admission(
    tmp_path: Path, mutation: str,
) -> None:
    routing, ci = declarations()
    steps = ci["jobs"]["checks"]["steps"]
    step = next(step for step in steps if step.get("run") == "tools/check-pre-uv-tier")
    steps.remove(step)
    if mutation == "duplicate":
        steps.extend([step, dict(step)])
    elif mutation == "before-admission":
        steps.insert(0, step)
    assert "pre-uv compilation requires prior code admission and its bounded required step" in validate(
        tmp_path, routing, ci,
    )


def _eval_ci_expr(
    expression: str,
    *,
    event: str,
    action: str = "",
    state: str = "open",
    base: str = "dev",
    attempt: int = 1,
    head_repo: str = "owner/project",
    repo: str = "owner/project",
    changes: dict[str, Any] | None = None,
    cancelled: bool = False,
) -> Any:
    translated = expression.removeprefix("${{").removesuffix("}}").strip()
    translated = (
        translated.replace("always()", "True")
        .replace("!cancelled()", "not cancelled")
        .replace("cancelled()", "cancelled")
        .replace("&&", " and ")
        .replace("||", " or ")
        .replace("!(", "not (")
        .replace(" null", " None")
    )
    changes_ns = (
        None
        if changes is None
        else SimpleNamespace(
            base=changes.get("base"),
            title=changes.get("title"),
            body=changes.get("body"),
        )
    )
    return eval(translated, {"__builtins__": {}}, {
        "cancelled": cancelled,
        "github": SimpleNamespace(
            event_name=event,
            run_attempt=attempt,
            repository=repo,
            event=SimpleNamespace(
                action=action,
                changes=changes_ns,
                pull_request=SimpleNamespace(
                    state=state,
                    base=SimpleNamespace(ref=base),
                    head=SimpleNamespace(repo=SimpleNamespace(full_name=head_repo)),
                ),
            ),
        ),
    })


@pytest.mark.parametrize("event,allocated", [
    ("push", False), ("pull_request", True), ("workflow_dispatch", True),
    ("future-event", True), ("", True),
])
def test_unit_job_preserves_nonclosed_event_allocation(tmp_path: Path, event: str, allocated: bool) -> None:
    routing, ci = declarations()
    assert validate(tmp_path, routing, ci) == []
    condition = ci["jobs"]["unit-tests"]["if"]
    assert _eval_ci_expr(condition, event=event) is allocated


@pytest.mark.parametrize("action,attempt,head_repo,changes,expected", [
    ("opened", 1, "owner/project", None, True),
    ("reopened", 1, "owner/project", None, True),
    ("synchronize", 1, "owner/project", None, True),
    ("edited", 1, "owner/project", {"base": {"ref": {"from": "main"}}}, True),
    ("edited", 1, "owner/project", {"base": {"ref": {"from": "main"}}, "body": {"from": "old"}}, True),
    ("edited", 1, "owner/project", {"title": {"from": "old"}}, False),
    ("edited", 1, "owner/project", {"body": {"from": ""}}, False),
    ("edited", 1, "owner/project", {"title": {"from": "old"}, "body": {"from": "old"}}, False),
    ("edited", 2, "owner/project", {"body": {"from": "old"}}, True),
    ("edited", 1, "fork/project", {"body": {"from": "old"}}, True),
    ("edited", 1, "owner/project", None, True),
    ("edited", 1, "owner/project", {}, True),
    ("edited", 1, "owner/project", {"unknown": {"from": "x"}}, True),
], ids=[
    "opened", "reopened", "synchronize", "base-retarget", "base-and-body",
    "title-only", "body-only", "title-and-body", "rerun-fallback", "fork-body-edit",
    "missing-changes", "empty-changes", "unknown-change",
])
def test_metadata_only_pr_edits_skip_executable_jobs_while_keeping_pr_gate(
    tmp_path: Path,
    action: str,
    attempt: int,
    head_repo: str,
    changes: dict[str, Any] | None,
    expected: bool,
) -> None:
    routing, ci = declarations()
    assert validate(tmp_path, routing, ci) == []
    assert _eval_ci_expr(
        ci["jobs"]["checks"]["if"], event="pull_request",
        action=action, attempt=attempt, head_repo=head_repo, changes=changes,
    ) is expected
    assert _eval_ci_expr(
        ci["jobs"]["unit-tests"]["if"], event="pull_request",
        action=action, attempt=attempt, head_repo=head_repo, changes=changes,
    ) is expected
    assert _eval_ci_expr(
        ci["jobs"]["pr-gate"]["if"], event="pull_request",
        action=action, attempt=attempt, head_repo=head_repo, changes=changes,
    ) is True
    assert _eval_ci_expr(
        ci["jobs"]["pr-gate"]["name"], event="pull_request",
        action=action, attempt=attempt, head_repo=head_repo, changes=changes,
    ) == "PR gate (required check)"


@pytest.mark.parametrize("job,condition,error", [
    ("checks", "github.event_name != 'pull_request'",
     "ci.yml checks job must retain reviewed event admission and remain dependency-free"),
    ("checks", None,
     "ci.yml checks job must retain reviewed event admission and remain dependency-free"),
    ("unit-tests", "github.event_name != 'push'",
     "unit packet must have the reviewed independent hosted ten-minute job"),
    ("pr-gate", "always()",
     "unit aggregate must require successful guards and the actual selected outcome"),
], ids=["checks-broad", "checks-missing", "units-missing-closed", "aggregate-broad"])
def test_job_event_admission_cannot_be_removed_or_broadened(
    tmp_path: Path, job: str, condition: str | None, error: str,
) -> None:
    routing, ci = declarations()
    if condition is None:
        ci["jobs"][job].pop("if")
    else:
        ci["jobs"][job]["if"] = condition
    assert error in validate(tmp_path, routing, ci)


def test_push_only_allocation_exclusion_is_required(tmp_path: Path) -> None:
    routing, ci = declarations()
    del ci["jobs"]["unit-tests"]["if"]
    assert "unit packet must have the reviewed independent hosted ten-minute job" in validate(tmp_path, routing, ci)


@pytest.mark.parametrize("change", [
    {"if": "false"}, {"continue-on-error": True}, {"timeout-minutes": 30},
    {"env": {}}, {"run": "echo run=false"},
])
def test_source_ast_admission_cannot_skip_failures_or_lose_pinned_inputs(
    tmp_path: Path, change: dict[str, Any],
) -> None:
    routing, ci = declarations()
    next(step for step in ci["jobs"]["checks"]["steps"] if step.get("id") == "source-ast-impact").update(change)
    assert "source AST guards require conservative pinned-input admission" in validate(tmp_path, routing, ci)


@pytest.mark.parametrize("change", [
    {"if": "false"}, {"continue-on-error": True}, {"run": "echo passed"},
])
@pytest.mark.parametrize("index", [4, 5, 6])
def test_source_ast_scan_commands_and_outcomes_cannot_be_weakened(
    tmp_path: Path, change: dict[str, Any], index: int,
) -> None:
    routing, ci = declarations()
    steps = ci["jobs"]["checks"]["steps"]
    scan = steps.pop(4)
    steps.extend({"run": "echo unrelated guard"} for _ in range(index - 4))
    steps.insert(index, scan)
    assert validate(tmp_path, routing, ci) == []
    scan.update(change)
    assert "source AST guards must follow validated admission without weakening scans" in validate(tmp_path, routing, ci)


def test_source_ast_scans_cannot_precede_or_duplicate_admission(tmp_path: Path) -> None:
    routing, ci = declarations()
    steps = ci["jobs"]["checks"]["steps"]
    steps[3], steps[4] = steps[4], steps[3]
    assert "source AST guards must follow validated admission without weakening scans" in validate(tmp_path, routing, ci)
    steps[3], steps[4] = steps[4], steps[3]
    steps.append(dict(steps[3]))
    assert "source AST guards require conservative pinned-input admission" in validate(tmp_path, routing, ci)
    steps.pop()
    steps.append(dict(steps[4]))
    assert "source AST guards must follow validated admission without weakening scans" in validate(tmp_path, routing, ci)


@pytest.mark.parametrize("budget", [None, 5, 7])
def test_source_ast_runner_requires_the_bounded_join_step(tmp_path: Path, budget: int | None) -> None:
    routing, ci = declarations()
    scan = ci["jobs"]["checks"]["steps"][4]
    if budget is None:
        scan.pop("timeout-minutes")
    else:
        scan["timeout-minutes"] = budget
    assert "source AST guards must follow validated admission without weakening scans" in validate(tmp_path, routing, ci)


def execute_source_ast_selector(
    output: Path, event: str, read_diff: Callable[[list[str]], bytes], *, script: str | None = None,
) -> None:
    routing, ci = declarations()
    assert validate(output.parent, routing, ci) == []
    modules = {
        "os": SimpleNamespace(environ={
            "EVENT": event, "BASE": "a" * 40, "HEAD": "b" * 40,
            "GITHUB_OUTPUT": str(output),
        }),
        "subprocess": SimpleNamespace(check_output=read_diff),
        "sys": SimpleNamespace(path=SimpleNamespace(insert=lambda *args: None)),
    }

    def imports(name: str, *args: Any, **kwargs: Any) -> Any:
        return modules[name] if name in modules else builtins.__import__(name, *args, **kwargs)

    body = "\n".join((script or GUARD.SOURCE_AST_SCRIPT).splitlines()[1:-1])
    exec(compile(body, "<source-ast-impact>", "exec"), {
        "__builtins__": {**vars(builtins), "__import__": imports},
    })


@pytest.mark.parametrize("change", [
    {"if": "false"}, {"continue-on-error": True}, {"run": "echo run=false"},
    {"timeout-minutes": 20}, {"env": {}},
])
def test_code_impact_cannot_omit_diff_evidence_or_ignore_errors(
    tmp_path: Path, change: dict[str, Any],
) -> None:
    routing, ci = declarations()
    next(step for step in ci["jobs"]["checks"]["steps"] if step.get("id") == "code-impact").update(change)
    assert "code guards require conservative pinned-input coverage admission" in validate(tmp_path, routing, ci)


@pytest.mark.parametrize("event,paths,expected", [
    ("pull_request", ["plugins/example/README.md"], False),
    ("pull_request", ["AGENTS.md", "worktree-manager/docs/usage.md"], False),
    ("push", ["plugins/example/skills/demo/SKILL.md"], False),
    ("pull_request", ["tools/deleted.py", "docs/moved.md"], True),
    ("pull_request", ["README.md", ".github/workflows/ci.yml"], True),
    ("pull_request", [], True), ("workflow_dispatch", [], True),
])
def test_actual_code_impact_script_reports_markdown_no_overlap(
    tmp_path: Path, event: str, paths: list[str], expected: bool,
) -> None:
    output = tmp_path / "outputs"
    execute_source_ast_selector(
        output, event, lambda _: ("\0".join(paths) + "\0").encode(),
        script=GUARD.CODE_IMPACT_SCRIPT,
    )
    assert output.read_text() == "run=" + str(expected).lower() + "\n"


def test_unavailable_code_impact_diff_does_not_emit_no_overlap(tmp_path: Path) -> None:
    output = tmp_path / "outputs"

    def unavailable(_: list[str]) -> bytes:
        raise RuntimeError("diff unavailable")

    with pytest.raises(RuntimeError, match="diff unavailable"):
        execute_source_ast_selector(
            output, "pull_request", unavailable, script=GUARD.CODE_IMPACT_SCRIPT,
        )
    assert not output.exists()


@pytest.mark.parametrize("command", [
    "python tools/check-agent-bridge-contracts.py --base " + "a" * 40,
    "python tools/check-install-contract.py",
    "python tools/check-gh-aw-action-pins.py",
    "python tools/check-gh-aw-compiler-version.py",
])
def test_code_guards_cannot_run_without_prior_coverage_impact(tmp_path: Path, command: str) -> None:
    routing, ci = declarations()
    steps = ci["jobs"]["checks"]["steps"]
    scan = {"run": command, "if": GUARD.CODE_CONDITION}
    steps.append(scan)
    assert validate(tmp_path, routing, ci) == []
    scan.pop("if")
    assert "code guards must follow validated executable coverage admission" in validate(tmp_path, routing, ci)
    scan["if"] = GUARD.CODE_CONDITION
    steps.remove(scan)
    steps.insert(0, scan)
    assert "code guards must follow validated executable coverage admission" in validate(tmp_path, routing, ci)


@pytest.mark.parametrize("condition", [
    GUARD.CODE_CONDITION, "false",
    GUARD.CODE_CONDITION + " && " + GUARD.CHANGEFILE_CONDITION,
])
def test_markdown_plugin_release_lint_is_not_conditioned_on_test_coverage(
    tmp_path: Path, condition: str,
) -> None:
    routing, ci = declarations()
    step = ci["jobs"]["checks"]["steps"][-1]
    assert validate(tmp_path, routing, ci) == []
    step["if"] = condition
    assert "release changefile lint must remain independent of executable coverage" in validate(tmp_path, routing, ci)


def test_markdown_plugin_release_lint_cannot_disappear(tmp_path: Path) -> None:
    routing, ci = declarations()
    ci["jobs"]["checks"]["steps"].pop()
    assert "release changefile lint must remain independent of executable coverage" in validate(tmp_path, routing, ci)


@pytest.mark.parametrize("consumer,error", [
    ("Marketplace isolation inventory (report-only)",
     "report-only inventory must remain on non-PR CI without becoming a strict PR gate"),
    ("ast", "source AST guards must follow validated admission without weakening scans"),
])
def test_every_code_impact_consumer_requires_prior_selector(
    tmp_path: Path, consumer: str, error: str,
) -> None:
    routing, ci = declarations()
    steps = ci["jobs"]["checks"]["steps"]
    assert validate(tmp_path, routing, ci) == []
    selector = next(step for step in steps if step.get("id") == "code-impact")
    scan = next(
        step for step in steps
        if step.get("name") == consumer
        or (consumer == "ast" and step.get("run") in GUARD.SOURCE_AST_COMMANDS)
    )
    steps.remove(selector)
    steps.insert(steps.index(scan) + 1, selector)
    assert error in validate(tmp_path, routing, ci)


@pytest.mark.parametrize("event,paths,expected", [
    ("pull_request", ["docs/example.md"], False),
    ("pull_request", ["TESTING.md", "efforts/active/example/README.md"], False),
    ("pull_request", ["docs/example.py"], True),
    ("pull_request", ["plugins/example/src/mod.py", "docs/moved.md"], True),
    ("pull_request", [".github/workflows/ci.yml"], True),
    ("pull_request", [], True),
    ("push", ["docs/example.md"], True),
    ("workflow_dispatch", [], True),
    ("future-event", [], True),
])
def test_actual_source_ast_selector_preserves_non_narrative_and_non_pr_execution(
    tmp_path: Path, event: str, paths: list[str], expected: bool,
) -> None:
    output = tmp_path / "outputs"
    calls: list[list[str]] = []

    def read_diff(argv: list[str]) -> bytes:
        calls.append(argv)
        return ("\0".join(paths) + "\0").encode()

    execute_source_ast_selector(output, event, read_diff)
    assert output.read_text() == "run=" + str(expected).lower() + "\n"
    assert calls == ([
        ["git", "diff", "--no-renames", "--name-only", "-z", "--merge-base", "a" * 40, "b" * 40],
    ] if event == "pull_request" else [])


@pytest.mark.parametrize("event,paths,expected", [
    ("pull_request", ["tools/promotion_unit_tests/test_example.py"], False),
    ("pull_request", ["tools/promotion-unit-manifest.json"], True),
    ("pull_request", ["tools/promotion_unit_tests/test_example.py", "TESTING.md"], False),
    ("pull_request", ["tools/promotion_unit_tests/nested/test_example.py"], True),
    ("pull_request", ["tools/promotion_unit_tests_other/test_example.py"], True),
    ("pull_request", ["plugins/example/tests/test_example.py"], True),
    ("pull_request", ["libs/example/src/example.py"], True),
    ("pull_request", ["tools/headless-guard.allow"], True),
    ("pull_request", ["tools/daemon-spawn.allow"], True),
    ("pull_request", ["tools/check-headless-launch.py"], True),
    ("pull_request", ["tools/promotion_unit_contract.py"], True),
    ("pull_request", [".github/workflows/ci.yml"], True),
    ("pull_request", [
        "plugins/example/src/moved.py", "tools/promotion_unit_tests/test_moved.py",
    ], True),
    ("push", ["tools/promotion_unit_tests/test_example.py"], True),
    ("workflow_dispatch", ["tools/promotion_unit_tests/test_example.py"], True),
], ids=[
    "packet-python", "retired-manifest", "packet-and-narrative", "nested-unknown",
    "lookalike-unknown", "plugin-test", "library-source", "headless-policy",
    "daemon-policy", "scanner-source", "selector-source", "workflow-source",
    "source-to-packet-rename", "push-full", "manual-full",
])
def test_source_ast_selector_omits_only_closed_packet_inputs(
    tmp_path: Path, event: str, paths: list[str], expected: bool,
) -> None:
    from promotion_unit_contract import ci_requires_units

    output = tmp_path / "outputs"
    raw = ("\0".join(paths) + "\0").encode()
    execute_source_ast_selector(output, event, lambda _argv: raw)
    assert output.read_text() == "run=" + str(expected).lower() + "\n"
    assert ci_requires_units(event, "a" * 40, "b" * 40, lambda _argv: raw) is (
        event != "push"
    )


@pytest.mark.parametrize("path", [
    "tools/daemon-coverage.json",
    "tools/check-daemon-coverage.py",
    "worktree-manager/bin/manager-runtime.ps1",
    "fleet-manager/src/fleet_manager/gateway_server.py",
    "services/pr/src/agent_pull_requests_service/hosting.py",
    "libs/agent-procutil/src/agent_procutil/_daemon_instance_linux.py",
    "tools/clean-room/scenarios/example/fixtures/worker.py",
    "plugins/agent-worktrees/bin/agent-worktrees-update-entry.ps1",
])
def test_daemon_policy_and_every_shipped_owner_reach_canonical_ci_guard(tmp_path: Path, path: str) -> None:
    from promotion_unit_contract import ci_requires_code_checks, ci_requires_source_ast_guards

    raw = (path + "\0").encode()
    read_diff = lambda _argv: raw
    assert ci_requires_code_checks("pull_request", "a" * 40, "b" * 40, read_diff)
    assert ci_requires_source_ast_guards("pull_request", "a" * 40, "b" * 40, read_diff)
    output = tmp_path / "guard-output"
    execute_source_ast_selector(output, "pull_request", read_diff)
    assert output.read_text() == "run=true\n"


def test_daemon_checker_is_in_the_existing_required_source_guard_step() -> None:
    root = Path(__file__).resolve().parents[2]
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    scans = [
        step for step in workflow["jobs"]["checks"]["steps"]
        if step.get("run") == "python tools/run-source-ast-guards.py"
    ]
    assert len(scans) == 1
    assert scans[0]["if"] == GUARD.SOURCE_AST_CONDITION
    assert "continue-on-error" not in scans[0]
    runner = (root / "tools/run-source-ast-guards.py").read_text(encoding="utf-8")
    assert '"check-daemon-coverage.py",' in runner


@pytest.mark.parametrize("failure", ["unavailable", "encoding", "path"])
def test_source_ast_selector_errors_never_emit_skipped_success(tmp_path: Path, failure: str) -> None:
    output = tmp_path / "outputs"

    def read_diff(argv: list[str]) -> bytes:
        if failure == "unavailable":
            raise RuntimeError("pinned diff unavailable")
        return b"\xff\0" if failure == "encoding" else b"../outside\0"

    with pytest.raises((RuntimeError, UnicodeDecodeError, ValueError)):
        execute_source_ast_selector(output, "pull_request", read_diff)
    assert not output.exists()


def test_legacy_pr_integration_cannot_return_through_the_retired_workflow(tmp_path: Path) -> None:
    routing, ci = declarations()
    routing["on"] = {"pull_request_target": {"types": ["opened"]}}
    assert "unit-only CI must retire the self-hosted PR integration route" in validate(tmp_path, routing, ci)


@pytest.mark.parametrize("command", [
    "python -m pytest -q tools/test_mixed.py",
    "node --test tests/mixed.test.mjs",
    "python tools/run-plugin-tests.py example",
    "python tools/run-standalone-tests.py example",
])
def test_generic_test_runners_cannot_hide_inside_an_operational_guard(tmp_path: Path, command: str) -> None:
    routing, ci = declarations()
    ci["jobs"]["checks"]["steps"].append({"run": command})
    assert "unit-only CI must not invoke a generic or integration test runner" in validate(tmp_path, routing, ci)


@pytest.mark.parametrize("change", [
    {"if": "false"}, {"timeout-minutes": 30}, {"continue-on-error": True},
    {"if": "github.event_name == 'pull_request'"},
    {"if": "github.event_name != 'pull_request'"},
])
def test_unit_selection_budget_and_outcome_cannot_be_weakened(tmp_path: Path, change: dict[str, Any]) -> None:
    routing, ci = declarations()
    ci["jobs"]["unit-tests"].update(change)
    assert "unit packet must have the reviewed independent hosted ten-minute job" in validate(tmp_path, routing, ci)


def test_extra_jobs_and_conditioned_unit_execution_are_refused(tmp_path: Path) -> None:
    routing, ci = declarations()
    ci["jobs"]["full"] = {"runs-on": "ubuntu-latest", "steps": []}
    next(step for step in ci["jobs"]["unit-tests"]["steps"] if step.get("id") == "units")["if"] = "false"
    errors = validate(tmp_path, routing, ci)
    assert "unit-only CI must contain only guards, combined units and aggregate" in errors
    assert "unit-only CI must execute the exact admitted packet once" in errors


def test_ungated_policy_guard_remains_mandatory(tmp_path: Path) -> None:
    routing, ci = declarations()
    ci["jobs"]["checks"]["steps"][0]["continue-on-error"] = True
    assert "ci.yml must invoke the ungated trusted CI guard" in validate(tmp_path, routing, ci)


@pytest.mark.parametrize("change", [
    {"if": "false"}, {"if": "github.event_name == 'pull_request'"},
    {"run": "python tools/check-marketplace-isolation.py --strict"},
    {"continue-on-error": True},
])
def test_report_only_inventory_remains_available_without_repeating_in_pr_ci(
    tmp_path: Path, change: dict[str, Any],
) -> None:
    routing, ci = declarations()
    next(step for step in ci["jobs"]["checks"]["steps"] if step.get("name") == "Marketplace isolation inventory (report-only)").update(change)
    assert "report-only inventory must remain on non-PR CI without becoming a strict PR gate" in validate(tmp_path, routing, ci)


@pytest.mark.parametrize("change", [
    {"needs": "checks"},
    {"outputs": {"run": "false", "result": "success"}},
])
def test_combined_units_cannot_serialize_behind_guards_or_fabricate_outcomes(
    tmp_path: Path, change: dict[str, Any],
) -> None:
    routing, ci = declarations()
    ci["jobs"]["unit-tests"].update(change)
    assert "unit packet must have the reviewed independent hosted ten-minute job" in validate(tmp_path, routing, ci)


@pytest.mark.parametrize("change", [
    {"if": "false"}, {"continue-on-error": True}, {"run": "print('skip')"},
])
def test_combined_impact_admission_cannot_be_skipped_or_ignored(
    tmp_path: Path, change: dict[str, Any],
) -> None:
    routing, ci = declarations()
    ci["jobs"]["unit-tests"]["steps"][0].update(change)
    assert "combined units must resolve impact before conditional execution" in validate(tmp_path, routing, ci)


def test_combined_units_require_impact_before_execution(tmp_path: Path) -> None:
    routing, ci = declarations()
    ci["jobs"]["unit-tests"]["steps"].reverse()
    assert "unit-only CI must execute the exact admitted packet once" in validate(tmp_path, routing, ci)


@pytest.mark.parametrize("change", [
    {"needs": ["unit-tests"]},
    {"continue-on-error": True},
    {"steps": [{"run": "echo success"}]},
])
def test_required_aggregate_cannot_omit_guards_or_accept_unverified_success(
    tmp_path: Path, change: dict[str, Any],
) -> None:
    routing, ci = declarations()
    ci["jobs"]["pr-gate"].update(change)
    assert "unit aggregate must require successful guards and the actual selected outcome" in validate(tmp_path, routing, ci)


@pytest.mark.parametrize("name", ["PR gate (required check)", "Non-PR CI summary"])
def test_required_context_cannot_be_published_for_nonpr_events_or_removed_from_prs(
    tmp_path: Path, name: str,
) -> None:
    routing, ci = declarations()
    ci["jobs"]["pr-gate"]["name"] = name
    assert "only PR events may publish the required PR check context" in validate(tmp_path, routing, ci)


def execute_gate(
    tmp_path: Path,
    results: dict[str, Any],
    *,
    attempt: str = "1",
    env: dict[str, str] | None = None,
    api_handler: Callable[[str], Any] | None = None,
) -> None:
    routing, ci = declarations()
    assert validate(tmp_path, routing, ci) == []
    clock = [0.0]

    def monotonic() -> float:
        return clock[0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    def check_output(argv: list[str], *, text: bool = False) -> str:
        assert argv[:2] == ["gh", "api"] and text is True and api_handler is not None
        return json.dumps(api_handler(argv[2]))

    environ = {
        "RESULTS": json.dumps(results), "METADATA_EDIT": "false",
        "GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": attempt,
        **(env or {}),
    }
    modules = {
        "os": SimpleNamespace(environ=environ),
        "subprocess": SimpleNamespace(check_output=check_output),
        "time": SimpleNamespace(monotonic=monotonic, sleep=sleep),
    }

    def imports(name: str, *args: Any, **kwargs: Any) -> Any:
        return modules[name] if name in modules else builtins.__import__(name, *args, **kwargs)

    body = "\n".join(GUARD.UNIT_GATE_SCRIPT.splitlines()[1:-1])
    exec(compile(body, "<unit-ci-gate>", "exec"), {
        "__builtins__": {**vars(builtins), "__import__": imports},
    })


@pytest.mark.parametrize("selected,outcome", [("true", "success"), ("false", "skipped")])
def test_actual_aggregate_accepts_only_selected_success_or_explicit_skip(
    tmp_path: Path, selected: str, outcome: str,
) -> None:
    outputs = {"run": selected, "result": outcome}
    if selected == "true":
        outputs.update(mode="executed", origin_run="100", origin_attempt="1", packet_sha256="a" * 64)
    execute_gate(tmp_path, {
        "checks": {"result": "success"},
        "unit-tests": {"result": "success", "outputs": outputs},
    })


def test_actual_aggregate_accepts_verified_prior_run_without_claiming_fresh_execution(tmp_path: Path) -> None:
    execute_gate(tmp_path, {
        "checks": {"result": "success"},
        "unit-tests": {"result": "success", "outputs": {
            "run": "true", "result": "success", "mode": "reused",
            "origin_run": "20", "origin_attempt": "2", "packet_sha256": "a" * 64,
        }},
    })


def test_actual_aggregate_preserves_successful_unit_jobs_in_failed_job_only_reruns(tmp_path: Path) -> None:
    execute_gate(tmp_path, {
        "checks": {"result": "success"},
        "unit-tests": {"result": "success", "outputs": {
            "run": "true", "result": "success", "mode": "executed",
            "origin_run": "100", "origin_attempt": "1", "packet_sha256": "a" * 64,
        }},
    }, attempt="2")


@pytest.mark.parametrize("change", [
    {"mode": ""}, {"mode": "skipped"}, {"mode": "reused", "origin_run": "100"},
    {"mode": "reused", "origin_run": "101"}, {"mode": "executed", "origin_run": "20"},
    {"origin_attempt": "2"}, {"packet_sha256": ""}, {"packet_sha256": True},
    {"origin_attempt": "01"}, {"origin_run": "-1"}, {"origin_run": True},
    {"result": "skipped"},
])
def test_actual_aggregate_refuses_unverified_or_mislabelled_reuse(
    tmp_path: Path, change: dict[str, Any],
) -> None:
    outputs = {
        "run": "true", "result": "success", "mode": "executed",
        "origin_run": "100", "origin_attempt": "1", "packet_sha256": "a" * 64,
        **change,
    }
    with pytest.raises(RuntimeError):
        execute_gate(tmp_path, {
            "checks": {"result": "success"},
            "unit-tests": {"result": "success", "outputs": outputs},
        })


@pytest.mark.parametrize("change", [
    {"if": "steps.impact.outputs.run == 'true'"},
    {"continue-on-error": True}, {"uses": "actions/upload-artifact@v3"},
    {"with": {"name": "invented", "path": "/unverified"}},
])
def test_verified_reuse_cannot_be_reuploaded_as_fresh_execution(
    tmp_path: Path, change: dict[str, Any],
) -> None:
    routing, ci = declarations()
    next(step for step in ci["jobs"]["unit-tests"]["steps"] if step.get("uses")).update(change)
    assert "only freshly executed units may publish exact-input reuse evidence" in validate(tmp_path, routing, ci)


@pytest.mark.parametrize("change", [
    {"run": "git show main:.github/workflows/validate-and-promote.yml"}, {"if": "false"},
    {"continue-on-error": True}, "after-units", "missing",
])
def test_units_read_main_controller_before_qualifying_helpers(
    tmp_path: Path, change: dict[str, Any] | str,
) -> None:
    routing, ci = declarations()
    steps = ci["jobs"]["unit-tests"]["steps"]
    controller = next(step for step in steps if step.get("name") == GUARD.MAIN_CONTROLLER_STEP)
    if change == "missing":
        steps.remove(controller)
    elif change == "after-units":
        steps.remove(controller)
        steps.insert(steps.index(next(step for step in steps if step.get("id") == "units")) + 1, controller)
    else:
        assert isinstance(change, dict)
        controller.update(change)
    assert "units must read Main's active release controller before qualifying its helpers" in validate(
        tmp_path, routing, ci,
    )


@pytest.mark.parametrize("outputs", [
    {}, {"run": "true"}, {"run": True, "result": "success"},
    {"run": "false", "result": "success"}, {"run": "true", "result": "skipped"},
    {"run": "true", "result": "failure"}, {"run": "true", "result": "cancelled"},
])
def test_actual_aggregate_rejects_missing_invalid_or_mismatched_unit_outcomes(
    tmp_path: Path, outputs: dict[str, Any],
) -> None:
    with pytest.raises(RuntimeError):
        execute_gate(tmp_path, {
            "checks": {"result": "success"},
            "unit-tests": {"result": "success", "outputs": outputs},
        })


@pytest.mark.parametrize("job", ["checks", "unit-tests"])
@pytest.mark.parametrize("outcome", ["failure", "cancelled", "skipped"])
def test_actual_aggregate_rejects_unsuccessful_upstream_jobs(
    tmp_path: Path, job: str, outcome: str,
) -> None:
    results: dict[str, Any] = {
        "checks": {"result": "success"},
        "unit-tests": {"result": "success", "outputs": {"run": "true", "result": "success"}},
    }
    results[job]["result"] = outcome
    with pytest.raises(RuntimeError, match="source guard or unit-impact"):
        execute_gate(tmp_path, results)


def _metadata_env() -> dict[str, str]:
    return {
        "METADATA_EDIT": "true", "REPO": "owner/project", "PR_NUMBER": "42",
        "HEAD_SHA": "a" * 40, "BASE_SHA": "c" * 40, "BASE_REF": "dev", "GITHUB_RUN_ID": "200",
    }


def _pr_run(
    run_id: int, status: str, conclusion: str | None,
    created: str = "2026-12-16T07:00:00Z", base_sha: str = "c" * 40,
    attempt: int = 1, title: str = "CI PR #42",
) -> dict[str, Any]:
    return {
        "id": run_id, "run_attempt": attempt, "display_title": title,
        "status": status, "conclusion": conclusion, "created_at": created,
        "head_sha": "a" * 40,
        "pull_requests": [{"number": 42, "base": {"ref": "dev", "sha": base_sha}, "head": {"sha": "a" * 40}}],
    }


def _job_set(checks: str, units: str, gate: str) -> dict[str, Any]:
    return {"total_count": 3, "jobs": [
        {"name": "guards + lint", "status": "completed", "conclusion": checks},
        {"name": "Eligible units with coverage", "status": "completed", "conclusion": units},
        {"name": "PR gate (required check)", "status": "completed", "conclusion": gate},
    ]}


@pytest.mark.parametrize("attempt", ["1", "2"], ids=["initial-edit", "failed-job-retry"])
def test_metadata_gate_waits_past_480s_caches_metadata_runs_and_paginates(
    tmp_path: Path, attempt: str,
) -> None:
    poll, job_reads = [0], {"198": 0, "199": 0}

    def api(path: str) -> Any:
        if path == "repos/owner/project/pulls/42":
            return {
                "state": "open", "head": {"sha": "a" * 40, "repo": {"full_name": "owner/project"}},
                "base": {"ref": "dev", "sha": "c" * 40},
            }
        if "workflows/ci.yml/runs" in path:
            if path.endswith("&page=1"):
                poll[0] += 1
                return {"total_count": 3, "workflow_runs": [
                    _pr_run(199, "completed", "cancelled", "2026-12-16T07:03:00Z", title="CI metadata-only edit #42"),
                    _pr_run(198, "completed", "success", "2026-12-16T07:02:00Z", title="legacy edit"),
                ]}
            done = poll[0] >= 35  # 34 sleeps * 15s = 510s > 480s
            return {"total_count": 3, "workflow_runs": [
                _pr_run(150, "completed" if done else "in_progress", "success" if done else None, "2026-12-16T07:01:00Z"),
            ]}
        if path.startswith("repos/owner/project/actions/runs/199/jobs"):
            job_reads["199"] += 1
            return {"total_count": 0, "jobs": []}
        if path.startswith("repos/owner/project/actions/runs/198/jobs"):
            job_reads["198"] += 1
            return _job_set("skipped", "skipped", "success")
        return _job_set("success", "success", "success")

    with pytest.raises(SystemExit) as exited:
        execute_gate(
            tmp_path, {"checks": {"result": "skipped"}, "unit-tests": {"result": "skipped"}},
            attempt=attempt, env=_metadata_env(), api_handler=api,
        )
    assert exited.value.code == 0 and poll[0] == 35 and job_reads == {"198": 1, "199": 0}


def test_full_metadata_ci_retry_checks_executable_results_without_reuse(tmp_path: Path) -> None:
    execute_gate(tmp_path, {
        "checks": {"result": "success"},
        "unit-tests": {"result": "success", "outputs": {"run": "false", "result": "skipped"}},
    }, attempt="2", env=_metadata_env())


def test_metadata_retry_cannot_reuse_evidence_if_only_one_job_was_skipped(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="source guard or unit-impact execution failed"):
        execute_gate(tmp_path, {
            "checks": {"result": "failure"},
            "unit-tests": {"result": "skipped"},
        }, attempt="2", env=_metadata_env())


@pytest.mark.parametrize("scenario", [
    "prior-failed", "zero-job-cancelled-exec", "reuse-chain-only", "head-moved",
    "base-changed", "base-sha-moved", "producer-old-base-sha", "page2-failed", "no-runs",
])
def test_metadata_gate_fails_closed_without_verified_passing_executable_run(
    tmp_path: Path, scenario: str,
) -> None:
    def api(path: str) -> Any:
        if path == "repos/owner/project/pulls/42":
            return {
                "state": "open",
                "head": {"sha": "b" * 40 if scenario == "head-moved" else "a" * 40, "repo": {"full_name": "owner/project"}},
                "base": {"ref": "other" if scenario == "base-changed" else "dev", "sha": "d" * 40 if scenario == "base-sha-moved" else "c" * 40},
            }
        if "workflows/ci.yml/runs" in path:
            if scenario == "no-runs":
                return {"total_count": 0, "workflow_runs": []}
            if scenario == "zero-job-cancelled-exec":
                return {"total_count": 2, "workflow_runs": [
                    _pr_run(160, "completed", "cancelled", "2026-12-16T07:02:00Z"),
                    _pr_run(150, "completed", "success", "2026-12-16T07:01:00Z"),
                ]}
            if scenario == "reuse-chain-only":
                return {"total_count": 1, "workflow_runs": [_pr_run(199, "completed", "success", title="CI metadata-only edit #42")]}
            if scenario == "producer-old-base-sha":
                return {"total_count": 1, "workflow_runs": [_pr_run(150, "completed", "success", base_sha="d" * 40)]}
            if scenario == "page2-failed":
                return {"total_count": 2, "workflow_runs": [_pr_run(199, "completed", "success", title="CI metadata-only edit #42") if path.endswith("&page=1") else _pr_run(150, "completed", "failure")]}
            return {"total_count": 1, "workflow_runs": [_pr_run(150, "completed", "failure")]}
        if path.startswith("repos/owner/project/actions/runs/160/jobs"):
            return {"total_count": 0, "jobs": []}
        return _job_set("success", "success", "success") if scenario == "producer-old-base-sha" else _job_set("failure", "success", "failure")

    with pytest.raises(RuntimeError):
        execute_gate(
            tmp_path, {"checks": {"result": "skipped"}, "unit-tests": {"result": "skipped"}},
            env=_metadata_env(), api_handler=api,
        )
