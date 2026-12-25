"""Production metadata partition and selected Main admission contracts."""

from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path
import re
import subprocess
from typing import Any

import pytest
import yaml

from test_post_ci_policy import baseline_fixture as _baseline_fixture

ROOT = Path(__file__).resolve().parents[1]
LOCKDOWN = "workflow-lockdown-guard.yml"
SIGNAL = "pr-signal.yml"
RESOLVER = ROOT / ".github" / "actions" / "pr-signal.cjs"
ACTIONS = (
    "opened", "reopened", "synchronize", "edited", "ready_for_review",
    "labeled", "unlabeled", "closed",
)
BASES = ("dev", "main", "feature/other")
baseline_fixture = _baseline_fixture


def workflow(text: str) -> dict[Any, Any]:
    value: dict[Any, Any] = yaml.safe_load(text)
    if True in value:
        value["on"] = value.pop(True)
    return value


@pytest.fixture(scope="module")
def metadata_workflows() -> dict[str, dict[Any, Any]]:
    return {
        name: workflow((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))
        for name in (LOCKDOWN, SIGNAL)
    }


@pytest.fixture(scope="module")
def metadata_snapshot() -> tuple[str, dict[str, dict[Any, Any]]]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("GIT_", "GH_"))}

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(ROOT), "-c", "core.fsmonitor=false", *args],
            env=env, check=True, capture_output=True, text=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout

    revision = os.environ.get("METADATA_PREFLIGHT_SHA") or git("rev-parse", "HEAD").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        pytest.fail("METADATA_PREFLIGHT_SHA must name one available immutable commit")
    workflows: dict[str, dict[Any, Any]] = {}
    for filename in (LOCKDOWN, SIGNAL, "base-branch-reminder.yml"):
        workflows[filename] = workflow(git("show", f"{revision}:.github/workflows/{filename}"))
    return revision, workflows


def admitted(workflow: dict[Any, Any], action: str, base: str) -> bool:
    if "pull_request" not in workflow["on"]:
        return False
    event = workflow["on"]["pull_request"]
    assert set(event) <= {"branches", "types"}
    return bool(action in event["types"]) and ("branches" not in event or base in event["branches"])


# PR 1 receives `action` while targeting `base`; PR 2 is an open dev peer that
# shares PR 1's head, or for a push stays on the head PR 1 departed from.
RESOLVE_SCENARIOS = """
const signal = require(process.argv[1]);
const OLD = "a".repeat(40), NEW = "b".repeat(40);
const scenarios = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
(async () => {
  const results = {};
  for (const [action, base] of scenarios) {
    const pulls = [
      { number: 1, state: action === "closed" ? "closed" : "open", base: { ref: base, sha: OLD },
        head: { sha: NEW }, user: { login: "outsider" }, draft: false },
      { number: 2, state: "open", base: { ref: "dev", sha: OLD },
        head: { sha: action === "synchronize" ? OLD : NEW }, user: { login: "peer" }, draft: false },
    ];
    const github = {
      rest: { pulls: {
        list() {},
        async get({ pull_number }) { return { data: pulls.find(pr => pr.number === pull_number) }; },
      } },
      async paginate(_, { state, base: wanted }) {
        return pulls.filter(pr => pr.state === state && pr.base.ref === wanted);
      },
    };
    const context = { eventName: "workflow_run", repo: { owner: "owner", repo: "project" },
      payload: { workflow_run: { path: signal.SIGNAL_PATH, head_sha: NEW,
        name: "Pull request signal " + (action === "synchronize" ? OLD : ""),
        display_title: "Pull request signal " + (action === "synchronize" ? OLD : ""),
        pull_requests: [{ number: 1 }] } } };
    const { pulls: selected } = await signal.resolvePulls({ github, context, base: "dev" });
    results[`${action}:${base}`] = selected.map(pr => pr.number);
  }
  process.stdout.write(JSON.stringify(results));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


@pytest.fixture(scope="module")
def resolved_pulls() -> dict[str, list[int]]:
    completed = subprocess.run(
        ["node", "-e", RESOLVE_SCENARIOS, str(RESOLVER)],
        input=json.dumps([[action, base] for action in ACTIONS for base in BASES]),
        check=True, capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    result: dict[str, list[int]] = json.loads(completed.stdout)
    return result


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("base", BASES)
def test_source_partition_keeps_current_and_departed_head_obligations(
    metadata_workflows: dict[str, dict[Any, Any]], resolved_pulls: dict[str, list[int]],
    action: str, base: str,
) -> None:
    # Every PR event wakes the trusted consumers once, whatever its base ...
    assert admitted(metadata_workflows[SIGNAL], action, base)
    # ... which re-evaluate the moving PR only while it is an open dev PR, and
    # always the dev peer sharing its head or left on its departed head.
    expected = ([1] if base == "dev" and action != "closed" else []) + [2]
    assert resolved_pulls[f"{action}:{base}"] == expected


def test_source_keeps_job_permissions_and_promotion_consumer(
    metadata_snapshot: tuple[str, dict[str, dict[Any, Any]]],
    metadata_workflows: dict[str, dict[Any, Any]],
) -> None:
    _, snapshot = metadata_snapshot
    original = deepcopy(snapshot[LOCKDOWN])
    current = deepcopy(metadata_workflows[LOCKDOWN])
    selector = current["on"]["workflow_dispatch"]["inputs"].pop("pull_request_number")
    assert selector == {
        "description": "Re-evaluate only this open dev PR's required checks (not a promotion)",
        "required": False, "type": "string",
    }
    original_selector = original["on"]["workflow_dispatch"]["inputs"].pop("pull_request_number", None)
    if original_selector is not None:
        assert original_selector == selector
    # Signal coalescing is the only later top-level addition; its exact group
    # contract is pinned by test_trusted_pr_policy.
    coalescing = current.pop("concurrency")
    assert coalescing["cancel-in-progress"] is False
    assert "github.event.workflow_run.display_title" in coalescing["group"]
    original.pop("concurrency", None)
    assert {key: value for key, value in current.items() if key != "jobs"} == {
        key: value for key, value in original.items() if key != "jobs"
    }
    guard = current["jobs"]["workflow-lockdown-guard"]
    assert guard["permissions"] == {
        "contents": "read", "pull-requests": "read", "checks": "write", "statuses": "write",
    }
    assert guard["if"] == (
        "needs.resolve.outputs.head_groups != '[]' && "
        "(github.event_name != 'workflow_run' || github.event.workflow_run.event != 'pull_request_review')"
    )
    assert guard["concurrency"] == {
        "group": "workflow-lockdown-guard-${{ github.repository }}-${{ matrix.group.head }}",
        "cancel-in-progress": False,
    }
    assert "source-attribution" not in current["jobs"]
    assert any(
        step.get("name") == "Require public-safe source metadata"
        for step in guard["steps"]
    )
    refresh = current["jobs"]["refresh-source-attribution"]
    expected = deepcopy(original["jobs"]["refresh-source-attribution"])
    expected["steps"][-1]["env"] = {"SOURCE_PULL_REQUEST": "${{ inputs.pull_request_number }}"}
    expected["steps"][-1]["with"]["script"] = (
        'if (process.env.SOURCE_PULL_REQUEST &&\n'
        '    (context.payload.inputs?.promotion_sha || context.payload.inputs?.promotion_run)) {\n'
        '  throw new Error("Scoped source repair cannot be combined with promotion inputs.");\n'
        '}\n'
        'await require("./.github/actions/required-pr-attribution.cjs").backfill({\n'
        '  github, context, core, pullRequest: process.env.SOURCE_PULL_REQUEST || undefined,\n'
        '});\n'
    )
    assert refresh == expected
    signal_current = deepcopy(metadata_workflows[SIGNAL])
    signal_original = deepcopy(snapshot[SIGNAL])
    signal_conc = signal_current.pop("concurrency")
    assert signal_conc == {
        "group": "pr-signal-${{ github.event.pull_request.number || github.ref }}-${{ github.event.before || 'head' }}",
        "cancel-in-progress": True,
    }
    signal_original.pop("concurrency", None)
    signal_original["run-name"] = (
        "Pull request signal ${{ github.event.before || "
        "(github.event_name == 'pull_request_review' && github.event.action) || "
        "(github.event_name == 'pull_request' && "
        "(github.event.action == 'labeled' || github.event.action == 'unlabeled') && 'label') || "
        "(github.event_name == 'pull_request' && github.event.action == 'edited' && "
        "github.event.changes != null && github.event.changes.base == null && "
        "(github.event.changes.title != null || github.event.changes.body != null) && 'metadata') "
        "|| '' }}"
    )
    assert signal_current == signal_original
    assert metadata_workflows[SIGNAL]["permissions"] == {}


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("base", BASES)
def test_source_workflow_admission_counts(
    metadata_workflows: dict[str, dict[Any, Any]], action: str, base: str,
) -> None:
    # Only the token-less signal is admitted; the guard never runs on PR events.
    assert [
        name for name in (LOCKDOWN, SIGNAL) if admitted(metadata_workflows[name], action, base)
    ] == [SIGNAL]


@pytest.mark.parametrize("shape,expected", [
    ("workflows", True), ("helper-mixed", False),
    ("outsider", False), ("unchanged", False),
])
def test_actual_selected_main_gate_on_real_git_candidate(
    metadata_snapshot: tuple[str, dict[str, dict[Any, Any]]],
    metadata_workflows: dict[str, dict[Any, Any]],
    baseline_fixture: tuple[Any, ...], shape: str, expected: bool,
) -> None:
    revision, workflows = metadata_snapshot
    run, git, repository, _, _, _, temporary = baseline_fixture
    directory = repository / ".github" / "workflows"
    directory.mkdir(parents=True)
    for name in (LOCKDOWN, SIGNAL):
        (directory / name).write_text("name: Prior metadata fixture\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "original metadata workflows")
    base = git("rev-parse", "HEAD")
    if shape != "unchanged":
        for name, declaration in metadata_workflows.items():
            (directory / name).write_text(
                yaml.safe_dump(declaration, sort_keys=False), encoding="utf-8",
            )
        if shape == "helper-mixed":
            helper = repository / ".github" / "actions" / "unapproved.cjs"
            helper.parent.mkdir()
            helper.write_text("throw new Error('candidate code must not execute');\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", shape)
    head = git("rev-parse", "HEAD")
    code = workflows["base-branch-reminder.yml"]["jobs"]["main-gate"]["steps"][-1]["run"]
    # Match Actions' step files, avoiding multiline Bash transport through Windows argv.
    script = temporary / "metadata-main-gate.sh"
    script.write_bytes(code.encode("utf-8"))
    result = run(
        f'cd "{repository.as_posix()}"\nsource "{script.as_posix()}"',
        HEAD_REF="pr/metadata-preflight", PR_AUTHOR="outsider" if shape == "outsider" else "owner",
        REPO_OWNER="owner", BASE_SHA=base, HEAD_SHA=head,
        PR_COMMITS="0" if shape == "unchanged" else "1",
        HEAD_REPOSITORY="example/project", TARGET_REPOSITORY="example/project",
    )
    assert (result.returncode == 0) is expected, revision + result.stdout + result.stderr
    diagnostic = {
        "workflows": "Workflow-file-only bootstrap PR",
        "helper-mixed": "file(s) outside .github/workflows/",
        "outsider": "not the promotion pipeline's own PR",
        "unchanged": "No changed files detected",
    }
    assert diagnostic[shape] in result.stdout, result.stdout + result.stderr
