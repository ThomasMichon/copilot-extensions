"""Exercise the consolidated trusted workflow without network access."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "workflow-lockdown-guard.yml"


@pytest.fixture
def workflow() -> Any:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def execute_script(
    script: str, *, files: Iterable[dict[str, str]] = (), author: str = "outsider",
    collaborator: bool = True, roster: str = "owner", request_error: bool = False,
) -> dict[str, Any]:
    payload = json.dumps({
        "script": script, "files": list(files), "author": author,
        "collaborator": collaborator, "roster": roster, "request_error": request_error,
    })
    harness = """
const input = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const result = { failures: [], warnings: [], outputs: {} };
const core = {
  info() {},
  warning(message) { result.warnings.push(message); },
  setFailed(message) { result.failures.push(message); process.exitCode = 1; },
  setOutput(key, value) { result.outputs[key] = value; },
};
const github = {
  paginate: async method => method === github.rest.pulls.listFiles ? input.files : [],
  rest: {
    issues: { listEventsForTimeline() {} },
    pulls: {
      listFiles() {}, listReviews() {},
      async get() {
        return { data: { state: "open", draft: false, base: { ref: "dev" }, head: { sha: "a".repeat(40) } } };
      },
      async listRequestedReviewers() { return { data: { users: [] } }; },
      async requestReviewers() {
        if (input.request_error) {
          throw Object.assign(new Error("rate limited"), {
            response: { headers: { "retry-after": "60" } },
          });
        }
        result.requested = true;
      },
    },
    repos: {
      async checkCollaborator() {
        if (!input.collaborator) throw Object.assign(new Error("not found"), {status: 404});
      },
      async getContent() {
        return { data: { content: Buffer.from("* @" + input.roster).toString("base64") } };
      },
    },
  },
};
github.constructor = function() { return github; };
global.setTimeout = resolve => { resolve(); return 0; };
// The guard runs from workflow_run, so the PR identity arrives as step env
// resolved from the API, never from an event payload.
const context = { repo: { owner: "owner", repo: "project" }, payload: {} };
Object.assign(process.env, {
  ALLOWED_LOGIN: "owner", PR_AUTHOR: input.author, PR_NUMBER: "1", PR_HEAD: "a".repeat(40),
});
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
new AsyncFunction("github", "core", "context", input.script)(github, core, context)
  .then(() => process.stdout.write(JSON.stringify(result)))
  .catch(error => { console.error(error); process.exitCode = 1; });
"""
    completed = subprocess.run(
        ["node", "-e", harness], input=payload, check=False, capture_output=True,
        text=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    result: dict[str, Any] = json.loads(completed.stdout)
    assert completed.returncode == int(bool(result["failures"])), completed.stderr
    return result


def step(job: dict[str, Any], name: str) -> dict[str, Any]:
    matched: dict[str, Any] = next(s for s in job["steps"] if s.get("name") == name)
    return matched


def assert_coalesces_only_identical_signals(
    workflow: dict[Any, Any], catchup: bool = False, ignore_review: bool = False,
    ignore_non_approval: bool = False,
) -> None:
    # Queued runs coalesce only when the signal's head, PR numbers and run-name
    # hint (its whole selection) match, or (for maintainer-approval) when both
    # are CI/scheduled staleHeads catch-ups; ignored signals keep their own
    # run-ID group so they cannot displace pending PR signals, and running
    # jobs and other triggers never coalesce.
    group = " ".join(workflow["concurrency"]["group"].split())
    assert workflow["concurrency"]["cancel-in-progress"] is False
    catchup_prefix = (
        "(github.event_name == 'schedule' || (github.event_name == 'workflow_run' && "
        "github.event.workflow_run.path == '.github/workflows/ci.yml') || "
        "(github.event_name == 'repository_dispatch' && "
        "format('{0}', github.event.client_payload.pull_request_number) == '')) && "
        "format('{0}-catchup', github.workflow) || "
        "github.event_name == 'repository_dispatch' && "
        "format('{0}-review-dispatch-{1}', github.workflow, "
        "github.event.client_payload.pull_request_number) || "
        if catchup else ""
    )
    review_prefix = (
        "github.event_name == 'workflow_run' && "
        "github.event.workflow_run.event == 'pull_request_review' && "
        "github.event.workflow_run.display_title == 'Pull request signal edited' && "
        "format('{0}-ignored-review-{1}', github.workflow, github.run_id) || "
        if ignore_review else ""
    )
    non_approval_prefix = (
        "github.event_name == 'workflow_run' && "
        "github.event.workflow_run.path == '.github/workflows/pr-signal.yml' && "
        "(github.event.workflow_run.display_title == 'Pull request signal label' || "
        "github.event.workflow_run.display_title == 'Pull request signal metadata' || "
        "(github.event.workflow_run.event == 'pull_request_review' && "
        "github.event.workflow_run.display_title == 'Pull request signal edited')) && "
        "format('{0}-ignored-{1}', github.workflow, github.run_id) || "
        if ignore_non_approval else ""
    )
    assert group == (
        "${{ " + catchup_prefix + review_prefix + non_approval_prefix
        + "github.event_name == 'workflow_run' && format('{0}-signal-{1}-{2}-{3}', "
        "github.workflow, github.event.workflow_run.head_sha, "
        "join(github.event.workflow_run.pull_requests.*.number, ','), "
        "github.event.workflow_run.display_title) || format('{0}-run-{1}', "
        "github.workflow, github.run_id) }}"
    )


def test_maintainer_approval_coalesces_signals_and_catches_up_on_a_schedule() -> None:
    approval = yaml.safe_load(
        (WORKFLOW.parent / "maintainer-approval.yml").read_text(encoding="utf-8")
    )
    assert_coalesces_only_identical_signals(approval, catchup=True, ignore_non_approval=True)
    triggers = approval["on"] if "on" in approval else approval[True]
    assert triggers["workflow_run"] == {
        "workflows": ["Pull request signal", "CI"], "types": ["completed"],
    }
    assert triggers["repository_dispatch"] == {
        "types": ["maintainer-approval-review-submitted"],
    }
    assert triggers["schedule"] == [{"cron": "*/5 * * * *"}]
    assert approval["jobs"]["evaluate"]["concurrency"] == {
        "group": "maintainer-approval-${{ github.repository }}-${{ matrix.head }}",
        "cancel-in-progress": False,
    }
    resolve_conc = approval["jobs"]["resolve"]["concurrency"]
    assert resolve_conc["cancel-in-progress"] is False
    assert "format('maintainer-approval-{0}-{1}', github.repository, github.event.workflow_run.head_sha)" in resolve_conc["group"]
    assert "format('maintainer-approval-resolve-{0}', github.run_id)" in resolve_conc["group"]


def test_signal_coalescing_keys_cover_every_selection_input() -> None:
    # Coalescing is only safe while two signals with one key select the same
    # pull requests. Every signal field the shared selection reads must be in
    # the key; `path` is validated to be the single signal workflow.
    source = (ROOT / ".github" / "actions" / "pr-signal.cjs").read_text(encoding="utf-8")
    selection = source[source.index("function selection("):source.index("function summarize(")]
    fields = set(re.findall(r"\brun\.([a-z_]+)", selection)) - {"path"}
    assert fields == {"head_sha", "pull_requests", "display_title"}
    for name in ("workflow-lockdown-guard.yml", "maintainer-approval.yml"):
        flow = yaml.safe_load((WORKFLOW.parent / name).read_text(encoding="utf-8"))
        group = flow["concurrency"]["group"]
        for field in fields:
            assert f"github.event.workflow_run.{field}" in group, (name, field)


GUARD_STEP = "Check protected-path changes are submitted by the repo owner"
STATUS_STEP = "Determine collaborator status"
REQUEST_STEP = "Request Copilot review as a licensed Maintainer account"


def test_one_trusted_entry_point_preserves_both_checks(workflow: dict[Any, Any]) -> None:
    triggers: dict[str, Any] = workflow["on"] if "on" in workflow else workflow[True]
    assert set(triggers) == {"workflow_run", "push", "workflow_dispatch"}
    assert workflow["name"] == "Workflow lockdown guard"
    assert triggers["workflow_run"] == {
        "workflows": ["Pull request signal"], "types": ["completed"],
    }
    assert not (WORKFLOW.parent / "copilot-review-gate.yml").exists()
    assert_coalesces_only_identical_signals(workflow, ignore_review=True)
    assert workflow["permissions"] == {"contents": "read", "pull-requests": "read"}
    jobs = workflow["jobs"]
    resolve = jobs["resolve"]
    assert resolve["name"] == "resolve-pull-requests"
    assert "github.event_name == 'workflow_run'" in resolve["if"]
    assert "Pull request signal edited" in resolve["if"]
    assert "Pull request signal submitted" not in resolve["if"]
    guard = jobs["workflow-lockdown-guard"]
    assert guard["name"] == "evaluate-pr-guards (#${{ join(matrix.group.numbers, ', #') }})"
    assert guard["needs"] == "resolve"
    assert guard["if"] == (
        "needs.resolve.outputs.head_groups != '[]' && "
        "(github.event_name != 'workflow_run' || github.event.workflow_run.event != 'pull_request_review')"
    )
    assert guard["concurrency"] == {
        "group": "workflow-lockdown-guard-${{ github.repository }}-${{ matrix.group.head }}",
        "cancel-in-progress": False,
    }
    step_ids = [item.get("id") for item in guard["steps"]]
    assert step_ids.index("check") < step_ids.index("setup_python")
    setup_python = next(item for item in guard["steps"] if item.get("id") == "setup_python")
    assert setup_python["if"] == "always() && steps.checkout.outcome == 'success'"
    assert "source-attribution" not in jobs
    review = jobs["request-review"]
    assert review["name"] == "request-review-if-collaborator (#${{ matrix.pr.number }})"
    assert review["needs"] == "resolve"
    assert review["if"] == (
        "github.event_name == 'workflow_run' && needs.resolve.outputs.review_pulls != '[]'"
    )
    assert review["strategy"]["matrix"]["pr"] == "${{ fromJSON(needs.resolve.outputs.review_pulls) }}"
    assert review["concurrency"]["cancel-in-progress"] is False
    assert "matrix.pr.number" in review["concurrency"]["group"]
    assert review["permissions"] == {
        "contents": "read", "issues": "read", "pull-requests": "read",
    }
    # Every checkout is the trusted workflow revision; PR content is never checked out.
    for job in jobs.values():
        for item in job["steps"]:
            if "checkout" in item.get("uses", ""):
                assert "workflow_sha" in item["with"]["ref"]
                assert item["with"]["persist-credentials"] is False
    assert all("checkout" not in item.get("uses", "") for item in review["steps"])
    request = step(review, REQUEST_STEP)
    assert request["if"] == "steps.status.outputs.is_collaborator == 'true'"
    assert request["with"]["github-token"] == "${{ secrets.MAINTAINER_REVIEW_PAT }}"


@pytest.mark.parametrize("file", [
    {"filename": ".github/workflows/ci.yml"},
    {"filename": ".github/actions/check/action.yml"},
    {"filename": ".github/CODEOWNERS"},
    {"filename": "moved.yml", "previous_filename": ".github/workflows/ci.yml"},
])
def test_outsider_cannot_modify_or_rename_protected_content(
    workflow: dict[str, Any], file: dict[str, str],
) -> None:
    script = step(workflow["jobs"]["workflow-lockdown-guard"], GUARD_STEP)["with"]["script"]
    assert execute_script(script, files=[file])["failures"]
    assert not execute_script(script, files=[file], author="owner")["failures"]


def test_ordinary_contribution_and_file_cap_preserve_admission(workflow: dict[str, Any]) -> None:
    script = step(workflow["jobs"]["workflow-lockdown-guard"], GUARD_STEP)["with"]["script"]
    assert not execute_script(script, files=[{"filename": "src/feature.py"}])["failures"]
    files = [{"filename": f"src/{i}.py"} for i in range(3000)]
    assert execute_script(script, files=files, author="owner")["failures"]


@pytest.mark.parametrize("author,collaborator,expected", [
    ("owner", True, "true"), ("contributor", True, "true"),
    ("outsider", False, "false"),
])
def test_automatic_review_reaches_collaborators_but_never_outsiders(
    workflow: dict[str, Any], author: str, collaborator: bool, expected: str,
) -> None:
    script = step(workflow["jobs"]["request-review"], STATUS_STEP)["with"]["script"]
    result = execute_script(script, author=author, collaborator=collaborator)
    assert result["outputs"]["is_collaborator"] == expected


def test_review_request_failure_reports_backoff_and_fails_the_step(workflow: dict[str, Any]) -> None:
    script = step(workflow["jobs"]["request-review"], REQUEST_STEP)["with"]["script"]
    result = execute_script(script, request_error=True)
    assert result["failures"] == ["Could not request Copilot review: rate limited"]
    assert len(result["warnings"]) == 1
    assert "retry-after=60" in result["warnings"][0]
    assert "requested" not in result


def test_review_request_success_uses_the_same_embedded_script(workflow: dict[str, Any]) -> None:
    script = step(workflow["jobs"]["request-review"], REQUEST_STEP)["with"]["script"]
    result = execute_script(script)
    assert not result["failures"]
    assert result["requested"] is True


@pytest.mark.parametrize(
    "event_name,signal_event,title,pr_number,resolve_runs,review_runs,lockdown_runs,attribution_runs",
    [
        ("workflow_run", "pull_request", "Pull request signal ", "", True, True, True, True),
        ("workflow_run", "pull_request_review", "Pull request signal submitted", "", True, True, False, False),
        ("workflow_run", "pull_request_review", "Pull request signal edited", "", False, False, False, False),
        ("workflow_run", "pull_request_review", "Pull request signal dismissed", "", True, True, False, False),
        ("workflow_run", "pull_request_review", "Pull request signal ", "", True, True, False, False),
        ("workflow_run", "", "Pull request signal ", "", True, True, True, True),
        ("workflow_run", "future_event", "Pull request signal ", "", True, True, True, True),
        ("workflow_dispatch", "", "", "42", True, False, True, False),
        ("workflow_dispatch", "", "", "", False, False, False, False),
        ("push", "", "", "", False, False, False, False),
    ],
)
def test_lockdown_skips_review_status_publishers_while_preserving_review_requests(
    workflow: dict[str, Any],
    event_name: str,
    signal_event: str,
    title: str,
    pr_number: str,
    resolve_runs: bool,
    review_runs: bool,
    lockdown_runs: bool,
    attribution_runs: bool,
) -> None:
    def eval_if(raw: str) -> bool:
        condition = " ".join(raw.split())
        expr = (
            condition.replace("github.event_name", repr(event_name))
            .replace("github.event.workflow_run.event", repr(signal_event))
            .replace("github.event.workflow_run.display_title", repr(title))
            .replace("inputs.pull_request_number", repr(pr_number))
            .replace("needs.resolve.outputs.pulls", repr("[1]"))
            .replace("needs.resolve.outputs.head_groups", repr("[1]"))
            .replace("needs.resolve.outputs.review_pulls", repr("[1]"))
            .replace("steps.checkout.outcome", repr("success"))
            .replace("steps.setup_python.outcome", repr("success"))
            .replace("steps.install_parser.outcome", repr("success"))
            .replace("always()", "True")
            .replace("!(", "not (")
            .replace("&&", "and")
            .replace("||", "or")
        )
        return bool(eval(expr, {"__builtins__": {}}))

    actual_resolve = eval_if(workflow["jobs"]["resolve"]["if"])
    assert actual_resolve is resolve_runs
    for job_name, expected in (
        ("request-review", review_runs),
        ("workflow-lockdown-guard", lockdown_runs),
    ):
        assert workflow["jobs"][job_name]["needs"] == "resolve"
        assert "always()" not in workflow["jobs"][job_name]["if"]
        actual = actual_resolve and eval_if(workflow["jobs"][job_name]["if"])
        assert actual is expected, (job_name, event_name, signal_event, title)
    guard_job = workflow["jobs"]["workflow-lockdown-guard"]
    attr_step = step(guard_job, "Require public-safe source metadata")
    actual_attr = (
        actual_resolve
        and eval_if(guard_job["if"])
        and eval_if(attr_step["if"])
    )
    assert actual_attr is attribution_runs, ("source-attribution", event_name, signal_event, title)
    approval = yaml.safe_load(
        (WORKFLOW.parent / "maintainer-approval.yml").read_text(encoding="utf-8")
    )
    assert "Pull request signal label" in approval["jobs"]["resolve"]["if"]
    assert "Pull request signal metadata" in approval["jobs"]["resolve"]["if"]
    assert "Pull request signal edited" in approval["jobs"]["resolve"]["if"]
    signal = yaml.safe_load(
        (WORKFLOW.parent / "pr-signal.yml").read_text(encoding="utf-8")
    )
    assert "github.event_name == 'pull_request_review' && github.event.action" in signal["run-name"]


@pytest.mark.parametrize("event_name,signal_event,title,run_id,expected_group", [
    ("workflow_run", "pull_request", "Pull request signal ", 100, "Workflow lockdown guard-signal-aaa-42-Pull request signal "),
    ("workflow_run", "pull_request_review", "Pull request signal submitted", 101, "Workflow lockdown guard-signal-aaa-42-Pull request signal submitted"),
    ("workflow_run", "pull_request_review", "Pull request signal edited", 102, "Workflow lockdown guard-ignored-review-102"),
    ("workflow_run", "pull_request_review", "Pull request signal dismissed", 103, "Workflow lockdown guard-signal-aaa-42-Pull request signal dismissed"),
    ("workflow_run", "future_event", "Pull request signal ", 104, "Workflow lockdown guard-signal-aaa-42-Pull request signal "),
    ("workflow_dispatch", "", "", 105, "Workflow lockdown guard-run-105"),
    ("push", "", "", 106, "Workflow lockdown guard-run-106"),
])
def test_lockdown_isolates_ignored_review_signals_from_pr_signal_queue(
    workflow: dict[str, Any],
    event_name: str,
    signal_event: str,
    title: str,
    run_id: int,
    expected_group: str,
) -> None:
    group = " ".join(workflow["concurrency"]["group"].split())
    inner = group.removeprefix("${{").removesuffix("}}").strip()
    expr = (
        inner.replace("github.event_name", repr(event_name))
        .replace("github.event.workflow_run.event", repr(signal_event))
        .replace("github.workflow", repr("Workflow lockdown guard"))
        .replace("github.run_id", repr(str(run_id)))
        .replace("github.event.workflow_run.head_sha", repr("aaa"))
        .replace("join(github.event.workflow_run.pull_requests.*.number, ',')", repr("42"))
        .replace("github.event.workflow_run.display_title", repr(title))
        .replace("format(", "fmt(")
        .replace("&&", "and")
        .replace("||", "or")
    )
    assert eval(expr, {"__builtins__": {}}, {"fmt": lambda s, *a: s.format(*a)}) == expected_group


@pytest.mark.parametrize(
    "event_name,wf_path,signal_event,title,dispatch_pr,expected_wf_group,expected_resolve,expected_job_group,expected_inline",
    [
        (
            "workflow_run", ".github/workflows/pr-signal.yml", "pull_request", "Pull request signal ", "",
            "Maintainer approval-signal-aaa-42-Pull request signal ", True,
            "maintainer-approval-owner/repo-aaa", "aaa",
        ),
        (
            "workflow_run", ".github/workflows/pr-signal.yml", "pull_request",
            "Pull request signal " + "b" * 40, "",
            "Maintainer approval-signal-aaa-42-Pull request signal " + "b" * 40, True,
            "maintainer-approval-resolve-100", "",
        ),
        (
            "workflow_run", ".github/workflows/pr-signal.yml", "pull_request", "Pull request signal label", "",
            "Maintainer approval-ignored-100", False,
            "maintainer-approval-resolve-100", "",
        ),
        (
            "workflow_run", ".github/workflows/pr-signal.yml", "pull_request", "Pull request signal metadata", "",
            "Maintainer approval-ignored-100", False,
            "maintainer-approval-resolve-100", "",
        ),
        (
            "workflow_run", ".github/workflows/pr-signal.yml", "pull_request_review", "Pull request signal submitted", "",
            "Maintainer approval-signal-aaa-42-Pull request signal submitted", True,
            "maintainer-approval-owner/repo-aaa", "aaa",
        ),
        (
            "workflow_run", ".github/workflows/pr-signal.yml", "pull_request_review", "Pull request signal dismissed", "",
            "Maintainer approval-signal-aaa-42-Pull request signal dismissed", True,
            "maintainer-approval-owner/repo-aaa", "aaa",
        ),
        (
            "workflow_run", ".github/workflows/pr-signal.yml", "pull_request_review", "Pull request signal edited", "",
            "Maintainer approval-ignored-100", False,
            "maintainer-approval-resolve-100", "",
        ),
        (
            "workflow_run", ".github/workflows/ci.yml", "pull_request", "CI PR #42", "",
            "Maintainer approval-catchup", True,
            "maintainer-approval-resolve-100", "",
        ),
        (
            "schedule", "", "", "", "",
            "Maintainer approval-catchup", True,
            "maintainer-approval-resolve-100", "",
        ),
        (
            "repository_dispatch", "", "", "", None,
            "Maintainer approval-catchup", True,
            "maintainer-approval-resolve-100", "",
        ),
        (
            "repository_dispatch", "", "", "", "",
            "Maintainer approval-catchup", True,
            "maintainer-approval-resolve-100", "",
        ),
        (
            "repository_dispatch", "", "", "", 42,
            "Maintainer approval-review-dispatch-42", True,
            "maintainer-approval-resolve-100", "",
        ),
        (
            "repository_dispatch", "", "", "", "42",
            "Maintainer approval-review-dispatch-42", True,
            "maintainer-approval-resolve-100", "",
        ),
        (
            "repository_dispatch", "", "", "", 0,
            "Maintainer approval-review-dispatch-0", True,
            "maintainer-approval-resolve-100", "",
        ),
    ],
)
def test_maintainer_approval_isolates_non_approval_signals_and_inlines_single_head(
    event_name: str,
    wf_path: str,
    signal_event: str,
    title: str,
    dispatch_pr: int | str | None,
    expected_wf_group: str,
    expected_resolve: bool,
    expected_job_group: str,
    expected_inline: str,
) -> None:
    approval = yaml.safe_load(
        (WORKFLOW.parent / "maintainer-approval.yml").read_text(encoding="utf-8")
    )

    def fmt(template: str, *args: object) -> str:
        return template.format(*("" if arg is None else arg for arg in args))

    def eval_expr(raw: str) -> Any:
        inner = " ".join(raw.split()).removeprefix("${{").removesuffix("}}").strip()
        expr = (
            inner.replace("github.event_name", repr(event_name))
            .replace("github.event.workflow_run.path", repr(wf_path))
            .replace("github.event.workflow_run.event", repr(signal_event))
            .replace("github.workflow", repr("Maintainer approval"))
            .replace("github.repository", repr("owner/repo"))
            .replace("github.run_id", repr("100"))
            .replace("github.event.workflow_run.head_sha", repr("aaa"))
            .replace("join(github.event.workflow_run.pull_requests.*.number, ',')", repr("42"))
            .replace("github.event.workflow_run.display_title", repr(title))
            .replace("github.event.client_payload.pull_request_number", repr(dispatch_pr))
            .replace("format(", "fmt(")
            .replace("!(", "not (")
            .replace("&&", "and")
            .replace("||", "or")
        )
        return eval(expr, {"__builtins__": {}}, {"fmt": fmt})

    assert eval_expr(approval["concurrency"]["group"]) == expected_wf_group
    assert bool(eval_expr(approval["jobs"]["resolve"]["if"])) is expected_resolve
    assert eval_expr(approval["jobs"]["resolve"]["concurrency"]["group"]) == expected_job_group
    resolve_step = step(approval["jobs"]["resolve"], "Resolve open dev pull request heads from the API")
    assert eval_expr(resolve_step["env"]["INLINE_HEAD"]) == expected_inline

