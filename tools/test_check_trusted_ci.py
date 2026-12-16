"""Tests for the trusted self-hosted CI workflow guard."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Callable

import pytest

from copilot_review_setup_fixtures import BAD_SETUPS, write_setup
from copilot_review_control_fixtures import CASES, check_control_case, prepare_review_allowlist

MODULE_PATH = Path(__file__).with_name("check-trusted-ci.py")
SPEC = importlib.util.spec_from_file_location("check_trusted_ci", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def _workflow(tmp_path: Path, transform: Callable[[str], str]) -> Path:
    fixtures = Path(__file__).with_name("fixtures")
    text = (fixtures / "trusted-ci-legacy.yml").read_text(encoding="utf-8")
    path = tmp_path / "trusted-ci.yml"
    path.write_text(transform(text), encoding="utf-8")
    (tmp_path / "ci.yml").write_text(
        (fixtures / "ci-legacy-trusted-guard.yml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    return path


def test_repository_workflow_is_valid() -> None:
    assert MODULE.validate_workflow() == []
    assert MODULE.validate_dev_ratchet(MODULE.WORKFLOW.with_name("ci.yml")) == []


@pytest.mark.parametrize("old,new", [
    ("github.event.pull_request.head.sha || github.sha", "github.sha"),
    ('BASE="$(git merge-base "$BASE" "$HEAD")"', ":"),
])
def test_dev_ratchet_rejects_wrong_comparison(tmp_path: Path, old: str, new: str) -> None:
    path = tmp_path / "ci.yml"
    text = MODULE.WORKFLOW.with_name("ci.yml").read_text(encoding="utf-8")
    path.write_text(text.replace(old, new), encoding="utf-8")
    assert MODULE.validate_dev_ratchet(path) == [
        "the whole-file ratchet must compare the feature head to its PR merge base",
    ]


@pytest.mark.parametrize("mutation", ["missing", "reversed", "ignored", "gated"])
def test_required_mypy_steps_cannot_be_weakened(tmp_path: Path, mutation: str) -> None:
    workflows = MODULE.WORKFLOW.parent
    trusted = tmp_path / "trusted-ci.yml"
    trusted.write_bytes(MODULE.WORKFLOW.read_bytes())
    text = (workflows / "ci.yml").read_text(encoding="utf-8")
    command = "      run: python tools/typecheck.py --enforced"
    if mutation == "missing":
        text = text.replace(command, "      run: echo omitted")
    elif mutation == "reversed":
        text = text.replace("typecheck.py --prepare", "typecheck.py --placeholder")
        text = text.replace("typecheck.py --enforced", "typecheck.py --prepare")
        text = text.replace("typecheck.py --placeholder", "typecheck.py --enforced")
    elif mutation == "ignored":
        text = text.replace(command, "      continue-on-error: true\n" + command)
    else:
        text = text.replace(
            "    - name: Admitted Python type contracts\n"
            "      if: steps.code-impact.outputs.run == 'true'",
            "    - name: Admitted Python type contracts\n      if: false",
        )
    (tmp_path / "ci.yml").write_text(text, encoding="utf-8")
    assert (
        "MyPy must prepare then enforce the admitted portfolio with bounded required steps"
        in MODULE.validate_workflow(trusted)
    )


def test_default_labels_are_not_accepted(tmp_path: Path) -> None:
    path = _workflow(
        tmp_path,
        lambda text: text.replace(
            "runs-on: copilot-extensions-ci",
            "runs-on: [self-hosted, Linux, X64]",
        ),
    )
    assert "self-hosted job does not match the reviewed contract" in (
        MODULE.validate_workflow(path)
    )


def test_mutable_checkout_ref_is_rejected(tmp_path: Path) -> None:
    path = _workflow(
        tmp_path,
        lambda text: text.replace(
            "${{ github.event.pull_request.head.sha }}",
            "${{ github.event.pull_request.head.ref }}",
        ),
    )
    errors = MODULE.validate_workflow(path)
    assert "self-hosted job does not match the reviewed contract" in errors
    assert "mutable pull-request head refs are forbidden" in errors


def test_activation_latch_is_required(tmp_path: Path) -> None:
    path = _workflow(
        tmp_path,
        lambda text: text.replace(
            "vars.TRUSTED_SELF_HOSTED_CI == 'enabled'",
            "true",
        ),
    )
    errors = MODULE.validate_workflow(path)
    assert "authorization job does not match the reviewed contract" in errors
    assert "self-hosted job does not match the reviewed contract" in errors


def test_unconditional_authorization_is_rejected(tmp_path: Path) -> None:
    path = _workflow(
        tmp_path,
        lambda text: text.replace(
            'core.setOutput("trusted", authorTrusted && senderTrusted);',
            'core.setOutput("trusted", true);',
        ),
    )
    assert "authorization job does not match the reviewed contract" in (
        MODULE.validate_workflow(path)
    )


def test_extra_trusted_permission_is_rejected(tmp_path: Path) -> None:
    path = _workflow(
        tmp_path,
        lambda text: text.replace(
            "permissions.push === true;",
            "permissions.push === true || permissions.pull === true;",
        ),
    )
    assert "authorization job does not match the reviewed contract" in (
        MODULE.validate_workflow(path)
    )


def test_authorization_output_must_come_from_permission_step(tmp_path: Path) -> None:
    path = _workflow(
        tmp_path,
        lambda text: text.replace(
            "${{ steps.permission.outputs.trusted }}",
            "${{ github.actor != '' }}",
        ),
    )
    assert "authorization job does not match the reviewed contract" in (
        MODULE.validate_workflow(path)
    )


def test_trusted_condition_must_be_exact(tmp_path: Path) -> None:
    path = _workflow(
        tmp_path,
        lambda text: text.replace(
            "vars.TRUSTED_SELF_HOSTED_CI == 'enabled'",
            "vars.TRUSTED_SELF_HOSTED_CI == 'enabled' || github.actor == 'attacker'",
            1,
        ),
    )
    assert "authorization job does not match the reviewed contract" in (
        MODULE.validate_workflow(path)
    )


def test_additional_self_hosted_job_is_rejected(tmp_path: Path) -> None:
    path = _workflow(
        tmp_path,
        lambda text: text
        + """
  bypass:
    runs-on: copilot-extensions-ci
    steps:
      - run: echo bypass
""",
    )
    errors = MODULE.validate_workflow(path)
    assert "workflow must contain exactly authorize and agent-bridge jobs" in errors
    assert "trusted-ci.yml:bypass: unauthorized self-hosted runner route" in errors


def test_actions_must_be_commit_pinned(tmp_path: Path) -> None:
    path = _workflow(
        tmp_path,
        lambda text: text.replace(
            "actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065",
            "actions/setup-python@v5",
        ),
    )
    assert "all actions must be pinned to full commit SHAs" in (
        MODULE.validate_workflow(path)
    )


def test_event_cannot_change_to_pull_request(tmp_path: Path) -> None:
    path = _workflow(
        tmp_path,
        lambda text: text.replace("pull_request_target:", "pull_request:"),
    )
    assert "workflow trigger does not match the reviewed pull_request_target contract" in (
        MODULE.validate_workflow(path)
    )


def test_self_hosted_job_must_depend_on_authorization(tmp_path: Path) -> None:
    path = _workflow(
        tmp_path,
        lambda text: text.replace("needs: authorize", "needs: []"),
    )
    assert "self-hosted job does not match the reviewed contract" in (
        MODULE.validate_workflow(path)
    )


def test_secret_reference_is_rejected(tmp_path: Path) -> None:
    path = _workflow(
        tmp_path,
        lambda text: text.replace(
            "run: python tools/run-plugin-tests.py agent-bridge",
            "env:\n          TOKEN: ${{ secrets.EXAMPLE }}\n"
            "        run: python tools/run-plugin-tests.py agent-bridge",
        ),
    )
    assert "self-hosted workflow must not expose repository secrets or token" in (
        MODULE.validate_workflow(path)
    )


def test_sibling_workflow_self_hosted_routes_are_rejected(tmp_path: Path) -> None:
    trusted = _workflow(tmp_path, lambda text: text)
    sibling = tmp_path / "other.yml"
    cases = (
        "Copilot-Extensions-CI",
        "Linux",
        "X64",
        "ubuntu-private-runner",
        "${{ matrix.runner }}",
        "{group: default, labels: [copilot-extensions-ci]}",
    )
    for index, runs_on in enumerate(cases):
        sibling.write_text(
            f"""
name: Other
on: pull_request
jobs:
  bypass{index}:
    runs-on: {runs_on}
    steps:
      - run: echo bypass
""",
            encoding="utf-8",
        )
        errors = MODULE.validate_workflow(trusted)
        assert any(
            "unauthorized self-hosted runner route" in error
            or "dynamic runner route is forbidden" in error
            for error in errors
        )


def test_sibling_reusable_workflow_route_is_rejected(tmp_path: Path) -> None:
    trusted = _workflow(tmp_path, lambda text: text)
    (tmp_path / "other.yml").write_text(
        """
name: Other
on: pull_request
jobs:
  bypass:
    uses: example/repository/.github/workflows/reusable.yml@main
""",
        encoding="utf-8",
    )
    assert "other.yml:bypass: reusable workflow route is forbidden" in (
        MODULE.validate_workflow(trusted)
    )


def test_sibling_workflow_recognized_github_hosted_labels_are_accepted(
    tmp_path: Path,
) -> None:
    # `ubuntu-slim` is a real, standard GitHub-hosted single-CPU runner label
    # (docs.github.com/en/actions/reference/runners/github-hosted-runners) --
    # `gh-aw`-compiled workflows' own generated infra jobs
    # (`activation`/`conclusion`/`pre_activation`/`safe_outputs`) default to
    # it. Regression: this allowlist once predated that label and rejected it
    # as an "unauthorized self-hosted runner route", a false positive.
    trusted = _workflow(tmp_path, lambda text: text)
    sibling = tmp_path / "other.yml"
    for index, runs_on in enumerate(("ubuntu-latest", "ubuntu-slim", "windows-11-arm")):
        sibling.write_text(
            f"""
name: Other
on: pull_request
jobs:
  ok{index}:
    runs-on: {runs_on}
    steps:
      - run: echo ok
""",
            encoding="utf-8",
        )
        errors = MODULE.validate_workflow(trusted)
        assert not any(
            "unauthorized self-hosted runner route" in error for error in errors
        ), f"{runs_on!r} should be recognized as GitHub-hosted, got: {errors}"


def test_compact_token_and_indexed_secret_references_are_rejected(
    tmp_path: Path,
) -> None:
    token_path = _workflow(
        tmp_path,
        lambda text: text
        + "\n# ${{github.token}}\n# ${{ github['token'] }}\n"
        "# ${{ secrets['EXAMPLE'] }}\n",
    )
    assert "self-hosted workflow must not expose repository secrets or token" in (
        MODULE.validate_workflow(token_path)
    )


def test_ci_must_invoke_contract_guard(tmp_path: Path) -> None:
    trusted = _workflow(tmp_path, lambda text: text)
    (tmp_path / "ci.yml").write_text(
        "name: CI\non: pull_request\njobs: {}\n",
        encoding="utf-8",
    )
    assert "ci.yml must invoke the ungated trusted CI guard and tests" in (
        MODULE.validate_workflow(trusted)
    )


def test_extra_top_level_execution_controls_are_rejected(tmp_path: Path) -> None:
    path = _workflow(
        tmp_path,
        lambda text: text.replace(
            "concurrency:",
            "env:\n  X: ${{ toJSON(secrets) }}\ndefaults:\n"
            "  run:\n    shell: bash\nconcurrency:",
        ),
    )
    errors = MODULE.validate_workflow(path)
    assert "workflow top-level keys do not match the reviewed contract" in errors
    assert "self-hosted workflow must not expose repository secrets or token" in errors


def test_ci_guard_step_cannot_be_conditioned_or_commented_out(
    tmp_path: Path,
) -> None:
    trusted = _workflow(tmp_path, lambda text: text)
    ci_path = tmp_path / "ci.yml"
    original = ci_path.read_text(encoding="utf-8")
    ci_path.write_text(
        original.replace(
            "      - name: Trusted self-hosted CI contract",
            "      - name: Trusted self-hosted CI contract\n        if: false",
        ),
        encoding="utf-8",
    )
    assert "ci.yml must invoke the ungated trusted CI guard and tests" in (
        MODULE.validate_workflow(trusted)
    )

    ci_path.write_text(
        original.replace(
            "      - name: Trusted self-hosted CI contract\n"
            "        run: >-\n"
            "          python tools/check-trusted-ci.py &&\n"
            "          python -m pytest -q tools/test_check_trusted_ci.py",
            "      # python tools/check-trusted-ci.py && "
            "python -m pytest -q tools/test_check_trusted_ci.py",
        ),
        encoding="utf-8",
    )
    assert "ci.yml must invoke the ungated trusted CI guard and tests" in (
        MODULE.validate_workflow(trusted)
    )


def test_ci_must_keep_pull_request_trigger(tmp_path: Path) -> None:
    trusted = _workflow(tmp_path, lambda text: text)
    ci_path = tmp_path / "ci.yml"
    ci_path.write_text(
        ci_path.read_text(encoding="utf-8").replace(
            "  pull_request:\n"
            "    branches-ignore: [main]\n"
            "    # Retargeting main -> dev emits edited, not synchronize.\n"
            "    types: [opened, reopened, synchronize, edited]\n", "",
        ),
        encoding="utf-8",
    )
    assert "ci.yml must exclude only main-base pull requests and include retarget edits" in (
        MODULE.validate_workflow(trusted)
    )


@pytest.mark.parametrize("trigger", [
    "",
    "    paths: [docs/**]\n",
    "    paths-ignore: [docs/**]\n",
    "    types: [opened]\n",
    "    branches: [dev]\n",
    "    branches-ignore: [dev]\n",
    "    branches-ignore: [main, dev]\n",
    "    branches-ignore: [main]\n    paths: [tools/**]\n",
    "    branches-ignore: [main]\n",
    "    branches-ignore: [main]\n    types: [opened, reopened, synchronize]\n",
    "    branches-ignore: [main]\n    types: [edited]\n",
])
def test_ci_pull_request_trigger_excludes_only_main(tmp_path: Path, trigger: str) -> None:
    trusted = _workflow(tmp_path, lambda text: text)
    ci_path = tmp_path / "ci.yml"
    ci_path.write_text(
        ci_path.read_text(encoding="utf-8").replace(
            "  pull_request:\n"
            "    branches-ignore: [main]\n"
            "    # Retargeting main -> dev emits edited, not synchronize.\n"
            "    types: [opened, reopened, synchronize, edited]\n",
            "  pull_request:\n" + trigger,
        ),
        encoding="utf-8",
    )
    assert "ci.yml must exclude only main-base pull requests and include retarget edits" in (
        MODULE.validate_workflow(trusted)
    )


def test_ci_checks_job_cannot_be_gated_or_dependent(tmp_path: Path) -> None:
    for injection in ("    if: false\n", "    needs: full\n"):
        trusted = _workflow(tmp_path, lambda text: text)
        ci_path = tmp_path / "ci.yml"
        ci_path.write_text(
            ci_path.read_text(encoding="utf-8").replace(
                "  checks:\n",
                "  checks:\n" + injection,
            ),
            encoding="utf-8",
        )
        assert "ci.yml checks job must retain reviewed event admission and remain dependency-free" in (
            MODULE.validate_workflow(trusted)
        )


@pytest.mark.parametrize("minutes", [5, 11])
def test_ci_unit_envelope_cannot_truncate_or_expand_reviewed_bound(
    tmp_path: Path, minutes: int,
) -> None:
    trusted = _workflow(tmp_path, lambda text: text)
    ci_path = tmp_path / "ci.yml"
    text = MODULE.WORKFLOW.with_name("ci.yml").read_text(encoding="utf-8")
    prefix, units = text.split("  unit-tests:\n", 1)
    ci_path.write_text(
        prefix + "  unit-tests:\n" + units.replace(
            "    timeout-minutes: 10\n", f"    timeout-minutes: {minutes}\n", 1,
        ),
        encoding="utf-8",
    )
    assert "unit packet must have the reviewed independent hosted ten-minute job" in (
        MODULE.validate_workflow(trusted)
    )


@pytest.mark.parametrize("event,state,base,cancelled,action,attempt,head_repo,changes,expected", [
    ("pull_request", "open", "dev", False, "synchronize", 1, "o/r", None, (True, True, True)),
    ("pull_request", "closed", "dev", False, "edited", 1, "o/r", None, (False, False, False)),
    ("pull_request", "open", "dev", False, "edited", 1, "o/r", {"title": {"from": "old"}}, (False, False, True)),
    ("pull_request", "open", "dev", False, "edited", 1, "o/r", {"body": {"from": ""}}, (False, False, True)),
    ("pull_request", "open", "dev", False, "edited", 2, "o/r", {"body": {"from": ""}}, (True, True, True)),
    ("pull_request", "open", "dev", False, "edited", 1, "fork/r", {"body": {"from": ""}}, (True, True, True)),
    ("pull_request", "open", "dev", False, "edited", 1, "o/r", {"base": {"ref": {"from": "main"}}}, (True, True, True)),
    ("pull_request", "open", "dev", False, "edited", 1, "o/r", None, (True, True, True)),
    ("pull_request", "open", "dev", False, "edited", 1, "o/r", {}, (True, True, True)),
    ("pull_request", "", "dev", False, "opened", 1, "o/r", None, (True, True, True)),
    ("pull_request", "open", "dev", True, "synchronize", 1, "o/r", None, (True, True, False)),
    ("pull_request", "open", "main", False, "synchronize", 1, "o/r", None, (True, True, False)),
    ("push", "", "", False, "", 1, "o/r", None, (True, False, False)),
    ("workflow_dispatch", "", "", False, "", 1, "o/r", None, (True, True, False)),
])
def test_actual_job_admission_excludes_closed_pr_edits_only(
    event: str,
    state: str,
    base: str,
    cancelled: bool,
    action: str,
    attempt: int,
    head_repo: str,
    changes: dict[str, object] | None,
    expected: tuple[bool, bool, bool],
) -> None:
    root = Path(__file__).resolve().parents[1]
    workflow, errors = MODULE._load(root / ".github/workflows/ci.yml")
    assert not errors
    assert workflow["on"]["pull_request"]["types"] == [
        "opened", "reopened", "synchronize", "edited",
    ]
    replacements = {
        "github.event_name": repr(event),
        "github.run_attempt == 1": repr(attempt == 1),
        "github.event.action": repr(action),
        "github.event.pull_request.state": repr(state),
        "github.event.pull_request.base.ref": repr(base),
        "github.event.pull_request.head.repo.full_name == github.repository": repr(head_repo == "o/r"),
        "github.event.changes.base == null": repr(changes is None or changes.get("base") is None),
        "github.event.changes.title != null": repr(changes is not None and changes.get("title") is not None),
        "github.event.changes.body != null": repr(changes is not None and changes.get("body") is not None),
        "github.event.changes != null": repr(changes is not None),
        "always()": "True", "!cancelled()": repr(not cancelled),
    }
    actual = []
    for name in ("checks", "unit-tests", "pr-gate"):
        condition = workflow["jobs"][name].get("if", "True")
        for expression, value in replacements.items():
            condition = condition.replace(expression, value)
        translated = condition.replace("&&", " and ").replace("||", " or ").replace("!(", "not (")
        actual.append(eval(translated, {"__builtins__": {}}))
    assert tuple(actual) == expected


def test_ci_guard_step_cannot_continue_on_error(tmp_path: Path) -> None:
    trusted = _workflow(tmp_path, lambda text: text)
    ci_path = tmp_path / "ci.yml"
    ci_path.write_text(
        ci_path.read_text(encoding="utf-8").replace(
            "      - name: Trusted self-hosted CI contract",
            "      - name: Trusted self-hosted CI contract\n"
            "        continue-on-error: true",
        ),
        encoding="utf-8",
    )
    assert "ci.yml must invoke the ungated trusted CI guard and tests" in (
        MODULE.validate_workflow(trusted)
    )


@pytest.mark.parametrize("runner", ["ubuntu-latest", "copilot-extensions-review"])
def test_dedicated_review_setup_is_accepted(tmp_path: Path, runner: str) -> None:
    trusted = _workflow(tmp_path, lambda text: text)
    write_setup(tmp_path, runner=runner)
    assert MODULE.validate_workflow(trusted) == []


def test_repository_preserves_hosted_review_capacity() -> None:
    path = MODULE_PATH.parents[1] / ".github/workflows/copilot-code-review.yml"
    workflow, errors = MODULE._load(path)
    assert workflow is not None and errors == []
    assert workflow["jobs"]["copilot-setup-steps"]["runs-on"] == "ubuntu-latest"
    assert MODULE._validate_review_setup(workflow) == []


@pytest.mark.parametrize("change", BAD_SETUPS)
def test_review_setup_contract_rejects_mutations(
    tmp_path: Path, change: tuple[tuple[str, ...], object],
) -> None:
    trusted = _workflow(tmp_path, lambda text: text)
    write_setup(tmp_path, runner="copilot-extensions-review", change=change)
    assert "copilot-code-review.yml: setup does not match the reviewed contract" in (
        MODULE.validate_workflow(trusted)
    )


@pytest.mark.parametrize("filename", ["other.yml", "copilot-code-review.yaml", "Copilot-code-review.yml"])
def test_review_runner_cannot_move_to_another_workflow(tmp_path: Path, filename: str) -> None:
    trusted = _workflow(tmp_path, lambda text: text)
    setup = write_setup(tmp_path, runner="copilot-extensions-review")
    setup.rename(tmp_path / filename)
    assert any("unauthorized self-hosted runner route" in error
               for error in MODULE.validate_workflow(trusted))


def test_review_job_identity_is_required(tmp_path: Path) -> None:
    trusted = _workflow(tmp_path, lambda text: text)
    setup = write_setup(tmp_path, runner="copilot-extensions-review")
    setup.write_text(setup.read_text().replace("copilot-setup-steps:", "review:"), encoding="utf-8")
    assert "copilot-code-review.yml: setup does not match the reviewed contract" in (
        MODULE.validate_workflow(trusted)
    )


def test_old_repository_without_review_setup_remains_valid(tmp_path: Path) -> None:
    trusted = _workflow(tmp_path, lambda text: text)
    assert not (tmp_path / "copilot-code-review.yml").exists()
    assert MODULE.validate_workflow(trusted) == []


@pytest.mark.parametrize("prepared", [False, True], ids=["old-policy", "prepared-overlay"])
@pytest.mark.parametrize("case", CASES)
def test_prepared_review_preservation_admission(case: str, prepared: bool) -> None:
    check_control_case(MODULE.ROOT, case, prepared=prepared)


def test_review_control_overlay_is_idempotent_after_activation() -> None:
    text = (MODULE.ROOT / ".github/workflows/base-branch-reminder.yml").read_text(encoding="utf-8")
    prepared = prepare_review_allowlist(text)
    assert prepare_review_allowlist(prepared) == prepared
