"""Validate the repository's self-hosted pull-request trust boundary."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "trusted-ci.yml"
REVIEW_WORKFLOW = "copilot-code-review.yml"
REVIEW_JOB = "copilot-setup-steps"
REVIEW_RUNNERS = ("ubuntu-latest", "copilot-extensions-review")
ACTIVATION_CONDITION = "vars.TRUSTED_SELF_HOSTED_CI == 'enabled'"
TRUSTED_JOB_CONDITION = (
    "needs.authorize.outputs.trusted == 'true' && "
    "vars.TRUSTED_SELF_HOSTED_CI == 'enabled'"
)
UNIT_CONDITION = "steps.impact.outputs.run == 'true'"
METADATA_PR_EDIT = (
    "github.event.action == 'edited' && "
    "github.event.pull_request.head.repo.full_name == github.repository && "
    "github.event.changes != null && github.event.changes.base == null && "
    "(github.event.changes.title != null || github.event.changes.body != null)"
)
METADATA_ONLY_PR_EDIT = f"github.run_attempt == 1 && {METADATA_PR_EDIT}"
NOT_METADATA_ONLY_PR_EDIT = f"!({METADATA_ONLY_PR_EDIT})"
SOURCE_JOB_CONDITION = (
    "github.event_name != 'pull_request' || "
    f"(github.event.pull_request.state != 'closed' && {NOT_METADATA_ONLY_PR_EDIT})"
)
UNIT_JOB_CONDITION = "github.event_name != 'push' && (" + SOURCE_JOB_CONDITION + ")"
UNIT_GATE_CONDITION = (
    "always() && !cancelled() && github.event_name == 'pull_request' && "
    "github.event.pull_request.state != 'closed' && github.event.pull_request.base.ref != 'main'"
)
UNIT_GATE_NAME = (
    "${{ github.event_name == 'pull_request' && "
    "'PR gate (required check)' || 'Non-PR CI summary' }}"
)
UNIT_RUN_NAME = (
    "${{ github.event_name == 'pull_request' && "
    f"({METADATA_ONLY_PR_EDIT} && "
    "format('CI metadata-only edit #{0}', github.event.pull_request.number) || "
    "format('CI PR #{0}', github.event.pull_request.number)) || '' }}"
)
UNIT_GATE_PERMISSIONS = {
    "contents": "read",
    "actions": "read",
    "pull-requests": "read",
}
UNIT_GATE_ENV = {
    "RESULTS": "${{ toJson(needs) }}",
    "METADATA_EDIT": "${{ " + METADATA_PR_EDIT + " }}",
    "GH_TOKEN": "${{ github.token }}",
    "REPO": "${{ github.repository }}",
    "PR_NUMBER": "${{ github.event.pull_request.number }}",
    "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
    "BASE_SHA": "${{ github.event.pull_request.base.sha }}",
    "BASE_REF": "${{ github.event.pull_request.base.ref }}",
}
UNIT_COMMAND = (
    'python tools/ci_pr_unit_reuse.py --source-sha "$GITHUB_SHA" '
    '--output-dir "$RUNNER_TEMP/promotion-unit-evidence" '
    '--main-controller "$RUNNER_TEMP/main-release-controller.yml"'
)
MAIN_CONTROLLER_STEP = "Read Main's active release controller"
MAIN_CONTROLLER_COMMAND = (
    # A separate shallow repository keeps the checked-out history unchanged.
    'git init -q "$RUNNER_TEMP/main-controller"\n'
    'git -C "$RUNNER_TEMP/main-controller" fetch -q --no-tags --depth=1 "$GITHUB_SERVER_URL/$GITHUB_REPOSITORY" main\n'
    'git -C "$RUNNER_TEMP/main-controller" show FETCH_HEAD:.github/workflows/validate-and-promote.yml'
    ' > "$RUNNER_TEMP/main-release-controller.yml"\n'
)
UNIT_UPLOAD_CONDITION = "steps.units.outputs.mode == 'executed'"
CODE_CONDITION = "steps.code-impact.outputs.run == 'true'"
CHANGEFILE_CONDITION = "github.event_name == 'pull_request' && github.event.pull_request.base.ref == 'dev'"
CODE_GUARD_CONDITIONS = (
    CODE_CONDITION,
    CODE_CONDITION + " && github.event_name == 'pull_request'",
    CODE_CONDITION + " && github.event_name != 'pull_request'",
    CODE_CONDITION + " && github.event_name == 'pull_request' && github.event.pull_request.base.ref == 'dev'",
)
SOURCE_AST_CONDITION = CODE_CONDITION + " && steps.source-ast-impact.outputs.run == 'true'"
SOURCE_AST_COMMANDS = ("python tools/run-source-ast-guards.py",)
SOURCE_AST_SCRIPT = """python - <<'PY'
import json
import os
import subprocess
from pathlib import Path
import sys
sys.path.insert(0, str(Path("tools").resolve()))
from promotion_unit_contract import ci_requires_source_ast_guards
needed = ci_requires_source_ast_guards(
    os.environ["EVENT"], os.environ["BASE"], os.environ["HEAD"],
    subprocess.check_output,
)
with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
    output.write("run=" + str(needed).lower() + "\\n")
print(json.dumps({"run_source_ast_guards": needed}))
PY"""
CODE_IMPACT_SCRIPT = SOURCE_AST_SCRIPT.replace(
    "ci_requires_source_ast_guards", "ci_requires_code_checks",
).replace("run_source_ast_guards", "run_code_checks")
CODE_IMPACT_ENV = {
    "EVENT": "${{ github.event_name }}",
    "BASE": "${{ github.event.pull_request.base.sha || github.event.before }}",
    "HEAD": "${{ github.event.pull_request.head.sha || github.sha }}",
}
RATCHET_SCRIPT = '''if [ "${{ github.event_name }}" = "pull_request" ]; then
  BASE="$(git merge-base "$BASE" "$HEAD")"
fi
python tools/typecheck.py --new-code --base "$BASE" --head "$HEAD" --prepare
python tools/typecheck.py --new-code --base "$BASE" --head "$HEAD"'''
CODE_GUARD_COMMANDS = (
    "python tools/typecheck.py --prepare",
    "python tools/typecheck.py --enforced",
    "python tools/check-version-consistency.py",
    "python tools/check-no-agent-machines-packages.py",
    "python tools/check-install-contract.py",
    "python tools/check-runtime-resolution.py --strict",
    "python libs/payload-invocation/generate.py --all --check",
    "python tools/sync-installation-context.py --check",
    "python tools/sync-bootstrap-killswitch.py --check",
    "python tools/sync-peer-launch.py --check",
    "python tools/check-vendored-libs-sync.py",
    "python tools/check-picker-inbox-discipline.py",
    "python tools/check-hook-process-hygiene.py",
    "python tools/check-hook-architecture.py",
    "python tools/check-feed-neutrality.py",
    "python tools/check-gh-aw-action-pins.py",
    "python tools/check-gh-aw-compiler-version.py",
    "ruff check --select F,E9 --output-format=github .",
)
UNIT_GATE_SCRIPT = """python - <<'PY'
import json
import os
import re
import subprocess
import time

rows = json.loads(os.environ["RESULTS"])
if set(rows) != {"checks", "unit-tests"}:
    raise RuntimeError("source guard or unit-impact execution failed")
metadata_edit = os.environ["METADATA_EDIT"]
if metadata_edit not in ("true", "false"):
    raise RuntimeError("metadata edit flag is invalid")
jobs_skipped = all(row["result"] == "skipped" for row in rows.values())
# A failed-job-only retry can retain both skips from the initial edit.
if metadata_edit == "true" and (os.environ["GITHUB_RUN_ATTEMPT"] == "1" or jobs_skipped):
    if not jobs_skipped:
        raise RuntimeError("metadata-only PR edit did not skip executable jobs")
    repo = os.environ["REPO"]
    pr_number = int(os.environ["PR_NUMBER"])
    head_sha = os.environ["HEAD_SHA"]
    base_sha = os.environ["BASE_SHA"]
    base_ref = os.environ["BASE_REF"]
    current = int(os.environ["GITHUB_RUN_ID"])
    if (
        not re.fullmatch(r"[\\w.-]+/[\\w.-]+", repo)
        or not re.fullmatch(r"[0-9a-f]{40}", head_sha)
        or not re.fullmatch(r"[0-9a-f]{40}", base_sha)
    ):
        raise RuntimeError("invalid repository or commit identity")

    def api(path):
        return json.loads(subprocess.check_output(["gh", "api", path], text=True))

    deadline = time.monotonic() + 780
    metadata_title = f"CI metadata-only edit #{pr_number}"
    metadata_runs = set()
    while True:
        pr = api(f"repos/{repo}/pulls/{pr_number}")
        if (
            pr.get("state") != "open"
            or pr.get("head", {}).get("sha") != head_sha
            or pr.get("head", {}).get("repo", {}).get("full_name") != repo
            or pr.get("base", {}).get("ref") != base_ref
            or pr.get("base", {}).get("sha") != base_sha
        ):
            raise RuntimeError("pull request state, head, or base no longer matches this metadata edit")
        runs = []
        total_runs = 0
        for page in range(1, 11):
            listing = api(
                f"repos/{repo}/actions/workflows/ci.yml/runs"
                f"?event=pull_request&head_sha={head_sha}&per_page=100&page={page}"
            )
            batch = listing.get("workflow_runs")
            if not isinstance(batch, list):
                raise RuntimeError("workflow run inventory unavailable")
            total_runs = int(listing.get("total_count", len(batch)))
            runs.extend(batch)
            if len(runs) >= total_runs or not batch:
                break
        if len(runs) < total_runs:
            raise RuntimeError("workflow run inventory truncated")
        candidates = sorted(
            (
                run for run in runs
                if isinstance(run, dict) and run.get("id") != current
                and run.get("head_sha") == head_sha
                and any(
                    isinstance(item, dict)
                    and item.get("number") == pr_number
                    and item.get("base", {}).get("ref") == base_ref
                    and item.get("base", {}).get("sha") == base_sha
                    and item.get("head", {}).get("sha") == head_sha
                    for item in (run.get("pull_requests") or [])
                )
            ),
            key=lambda run: (str(run.get("created_at", "")), int(run.get("id", 0))),
            reverse=True,
        )
        active = False
        newest_real = None
        for run in candidates:
            if run.get("run_attempt") == 1 and run.get("display_title") == metadata_title:
                continue
            run_key = (run.get("id"), run.get("run_attempt"))
            if run.get("status") == "completed" and run_key in metadata_runs:
                continue
            job_listing = api(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")
            jobs = job_listing.get("jobs")
            if not isinstance(jobs, list) or job_listing.get("total_count", 0) > len(jobs):
                raise RuntimeError("workflow job inventory unavailable or truncated")
            by_name = {job.get("name"): job for job in jobs if isinstance(job, dict)}
            checks_job = by_name.get("guards + lint")
            units_job = by_name.get("Eligible units with coverage")
            if (
                checks_job is not None and units_job is not None
                and checks_job.get("status") == "completed" and checks_job.get("conclusion") == "skipped"
                and units_job.get("status") == "completed" and units_job.get("conclusion") == "skipped"
            ):
                if run.get("status") == "completed":
                    metadata_runs.add(run_key)
                continue
            if run.get("status") != "completed":
                active = True
                break
            if newest_real is None:
                newest_real = (run, by_name)
                gate_job = by_name.get("PR gate (required check)")
                if (
                    run.get("conclusion") == "success"
                    and all(
                        job is not None and job.get("status") == "completed"
                        and job.get("conclusion") == "success"
                        for job in (checks_job, units_job, gate_job)
                    )
                ):
                    break
        if active:
            if time.monotonic() >= deadline:
                raise RuntimeError("timed out waiting for in-flight PR CI run")
            time.sleep(15)
            continue
        if newest_real is None:
            raise RuntimeError(
                "no completed executable PR CI run matches this head and base; "
                "rerun all jobs in this workflow to execute full CI"
            )
        run, by_name = newest_real
        gate_job = by_name.get("PR gate (required check)")
        checks_job = by_name.get("guards + lint")
        units_job = by_name.get("Eligible units with coverage")
        if (
            run.get("conclusion") != "success"
            or any(
                job is None or job.get("status") != "completed" or job.get("conclusion") != "success"
                for job in (checks_job, units_job, gate_job)
            )
        ):
            raise RuntimeError(f"latest executable PR CI run {run['id']} did not pass required jobs")
        print(f"Metadata-only PR edit verified against executable CI run {run['id']} for {head_sha[:12]}.")
        raise SystemExit(0)
if any(row["result"] != "success" for row in rows.values()):
    raise RuntimeError("source guard or unit-impact execution failed")
outputs = rows["unit-tests"]["outputs"]
selected = outputs.get("run")
if selected not in ("true", "false"):
    raise RuntimeError("unit selection is missing or invalid")
mode = outputs.get("mode", "")
origin = outputs.get("origin_run", "")
attempt = outputs.get("origin_attempt", "")
digest = outputs.get("packet_sha256", "")
if selected == "false":
    if outputs.get("result") != "skipped" or any((mode, origin, attempt, digest)):
        raise RuntimeError("unselected units fabricated execution or reuse evidence")
else:
    if (
        outputs.get("result") != "success" or mode not in ("executed", "reused")
        or not all(isinstance(value, str) for value in (digest, origin, attempt))
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
        or not re.fullmatch(r"[1-9][0-9]*", origin)
        or not re.fullmatch(r"[1-9][0-9]*", attempt)
    ):
        raise RuntimeError("selected units lack verified execution or exact-input reuse")
    current = int(os.environ["GITHUB_RUN_ID"])
    if mode == "executed" and (
        int(origin) != current or int(attempt) > int(os.environ["GITHUB_RUN_ATTEMPT"])
    ):
        raise RuntimeError("unit evidence belongs to another run or a future attempt")
    if mode == "reused" and int(origin) >= current:
        raise RuntimeError("reused unit evidence is not from a prior execution")
print("Required unit-only PR gate satisfied.")
PY"""
PERMISSION_SCRIPT = """
const sameRepository =
context.payload.pull_request.head.repo.full_name ===
context.payload.repository.full_name;
if (!sameRepository) {
core.setOutput("trusted", false);
return;
}
async function hasWriteAccess(username) {
let data;
try {
({ data } = await github.rest.repos.getCollaboratorPermissionLevel({
owner: context.repo.owner,
repo: context.repo.repo,
username,
}));
} catch (error) {
if (error.status === 404) {
return false;
}
throw error;
}
const permissions = data.user?.permissions ?? {};
return permissions.admin === true ||
permissions.maintain === true ||
permissions.push === true;
}
try {
const authorTrusted = await hasWriteAccess(
context.payload.pull_request.user.login,
);
const senderTrusted = await hasWriteAccess(
context.payload.sender.login,
);
core.setOutput("trusted", authorTrusted && senderTrusted);
} catch (error) {
core.setOutput("trusted", false);
core.setFailed(
`Unable to resolve current repository permission: ${error.status ?? "unknown"}`,
);
}
"""
GITHUB_SCRIPT_SHA = "f28e40c7f34bde8b3046d885e986cb6290c5673b"
SETUP_PYTHON_SHA = "a26af69be951a213d495a4c3e4e4022e16d87065"
SETUP_UV_SHA = "c771a70e6277c0a99b617c7a806ffedaca235ff9"
# `ubuntu-slim`: a real, standard GitHub-hosted single-CPU runner label,
# documented in GitHub's own "GitHub-hosted runners reference" table
# (docs.github.com/en/actions/reference/runners/github-hosted-runners) right
# alongside `ubuntu-latest` -- NOT a self-hosted or custom-runner-group name.
# Added when `gh-aw`-compiled workflows' generated infra jobs
# (`activation`/`conclusion`/`pre_activation`/`safe_outputs`) defaulted to it
# and this allowlist (which predates this repo's `gh-aw` adoption) rejected
# them as an "unauthorized self-hosted runner route" -- a false positive this
# guard's own allowlist just hadn't caught up to yet, not a real
# self-hosted-routing risk.
GITHUB_HOSTED_LABELS = {
    "ubuntu-latest",
    "ubuntu-slim",
    "ubuntu-24.04",
    "ubuntu-22.04",
    "windows-latest",
    "windows-2025",
    "windows-2022",
    "windows-11-arm",
    "macos-latest",
    "macos-15",
    "macos-14",
    "macos-13",
}
CHECKOUT_RUN = r"""
find "$GITHUB_WORKSPACE" -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
git init "$GITHUB_WORKSPACE"
git -C "$GITHUB_WORKSPACE" remote add origin \
"https://github.com/${{ github.repository }}.git"
git -C "$GITHUB_WORKSPACE" fetch --depth=1 origin "$PR_SHA"
git -C "$GITHUB_WORKSPACE" checkout --detach FETCH_HEAD
"""


def _normalized(value: object) -> str:
    return " ".join(str(value).split())


def _mapping(value: object) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def _canonical(value: object) -> object:
    if isinstance(value, dict):
        return {key: _canonical(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_canonical(item) for item in value]
    if isinstance(value, str):
        return _normalized(value)
    return value


def _load(path: Path) -> tuple[dict[str, Any] | None, list[str]]:
    try:
        value = yaml.load(
            path.read_text(encoding="utf-8"),
            Loader=getattr(yaml, "CBaseLoader", yaml.BaseLoader),
        )
    except (OSError, yaml.YAMLError) as exc:
        return None, [f"cannot load {path}: {exc}"]
    if not isinstance(value, dict):
        return None, [f"{path} must contain a workflow mapping"]
    return value, []


def _runs_on_labels(value: object) -> set[str] | None:
    if isinstance(value, str):
        if "${{" in value:
            return None
        return {value.casefold()}
    if isinstance(value, list):
        labels = {str(item).casefold() for item in value}
        return None if any("${{" in label for label in labels) else labels
    if isinstance(value, dict):
        return None
    return None


def _is_github_hosted(labels: set[str]) -> bool:
    return len(labels) == 1 and next(iter(labels)) in GITHUB_HOSTED_LABELS


def _validate_review_setup(workflow: dict[str, Any]) -> list[str]:
    jobs = _mapping(workflow.get("jobs")) or {}
    job = _mapping(jobs.get(REVIEW_JOB)) or {}
    runner = job.get("runs-on")
    expected = {
        "name": "Copilot Code Review setup",
        "on": {"workflow_dispatch": ""},
        "permissions": {},
        "jobs": {
            REVIEW_JOB: {
                "runs-on": runner,
                "permissions": {},
                "steps": [{
                    "name": "Complete minimal review setup",
                    "timeout-minutes": "5",
                    "run": 'echo "Copilot Code Review setup complete."',
                }],
            },
        },
    }
    if runner not in REVIEW_RUNNERS or workflow != expected:
        return [f"{REVIEW_WORKFLOW}: setup does not match the reviewed contract"]
    return []


def _validate_no_other_runner_routes(trusted_path: Path) -> list[str]:
    errors: list[str] = []
    for path in sorted(trusted_path.parent.glob("*.y*ml")):
        workflow, load_errors = _load(path)
        errors.extend(load_errors)
        if workflow is None:
            continue
        review_setup = path.name == REVIEW_WORKFLOW
        review_errors = _validate_review_setup(workflow) if review_setup else []
        errors.extend(review_errors)
        jobs = _mapping(workflow.get("jobs"))
        if jobs is None:
            errors.append(f"{path.name}: jobs must be a mapping")
            continue
        for name, raw_job in jobs.items():
            job = _mapping(raw_job)
            if job is None:
                errors.append(f"{path.name}:{name}: job must be a mapping")
                continue
            allowed = (
                path == trusted_path and name == "agent-bridge"
            ) or (review_setup and not review_errors and name == REVIEW_JOB)
            if "uses" in job and not allowed:
                errors.append(f"{path.name}:{name}: reusable workflow route is forbidden")
            labels = _runs_on_labels(job.get("runs-on"))
            if labels is None:
                errors.append(f"{path.name}:{name}: dynamic runner route is forbidden")
                continue
            if not allowed and not _is_github_hosted(labels):
                errors.append(
                    f"{path.name}:{name}: unauthorized self-hosted runner route"
                )
    return errors


def validate_workflow(path: Path = WORKFLOW) -> list[str]:
    workflow, errors = _load(path)
    if workflow is None:
        return errors
    ci_workflow, ci_errors = _load(path.parent / "ci.yml")
    errors.extend(ci_errors)
    ci_env = _mapping(ci_workflow.get("env")) if ci_workflow else None
    if ci_env and ci_env.get("PROMOTION_UNIT_PROFILE") == "copilot-extensions.promotion-units/v1":
        retired = {
            "name": "Trusted CI periodic routing",
            "on": {"workflow_dispatch": ""},
            "permissions": {},
            "jobs": {
                "periodic-route": {
                    "runs-on": "ubuntu-latest",
                    "permissions": {},
                    "steps": [{
                        "name": "Identify the containerized integration destination",
                        "run": 'echo "Integration runs in windows-coverage-rotation.yml; PR CI admits units only."',
                    }],
                },
            },
        }
        if workflow != retired:
            errors.append("unit-only CI must retire the self-hosted PR integration route")
        errors.extend(_validate_no_other_runner_routes(path))
        errors.extend(_validate_ci(path))
        return errors
    if set(workflow) != {"name", "on", "concurrency", "permissions", "jobs"}:
        errors.append("workflow top-level keys do not match the reviewed contract")
    if workflow.get("name") != "Trusted self-hosted CI":
        errors.append("workflow name does not match the reviewed contract")
    expected_concurrency = {
        "group": "trusted-ci-${{ github.event.pull_request.number }}",
        "cancel-in-progress": "true",
    }
    if _canonical(workflow.get("concurrency")) != _canonical(expected_concurrency):
        errors.append("workflow concurrency does not match the reviewed contract")

    events = _mapping(workflow.get("on"))
    expected_events = {
        "pull_request_target": {
            "types": ["opened", "reopened", "synchronize", "ready_for_review"],
            "paths": [
                ".github/workflows/trusted-ci.yml",
                "libs/**",
                "plugins/agent-bridge/**",
                "tools/**",
            ],
        }
    }
    if _canonical(events) != _canonical(expected_events):
        errors.append("workflow trigger does not match the reviewed pull_request_target contract")

    permissions = _mapping(workflow.get("permissions"))
    if permissions != {"contents": "read", "pull-requests": "read"}:
        errors.append("top-level permissions must be contents/read + pull-requests/read")

    jobs = _mapping(workflow.get("jobs"))
    if jobs is None:
        return errors + ["jobs must be a mapping"]
    if set(jobs) != {"authorize", "agent-bridge"}:
        errors.append("workflow must contain exactly authorize and agent-bridge jobs")

    authorize = _mapping(jobs.get("authorize"))
    if authorize is None:
        errors.append("authorization job is missing")
    else:
        expected_authorize = {
            "name": "authorize current collaborator",
            "if": ACTIVATION_CONDITION,
            "runs-on": "ubuntu-latest",
            "outputs": {"trusted": "${{ steps.permission.outputs.trusted }}"},
            "steps": [
                {
                    "id": "permission",
                    "name": "Check current repository permission",
                    "uses": f"actions/github-script@{GITHUB_SCRIPT_SHA}",
                    "with": {"script": PERMISSION_SCRIPT},
                }
            ],
        }
        if _canonical(authorize) != _canonical(expected_authorize):
            errors.append("authorization job does not match the reviewed contract")

    trusted_job = _mapping(jobs.get("agent-bridge"))
    if trusted_job is None:
        errors.append("self-hosted job is missing")
    else:
        expected_trusted_job = {
            "name": "agent-bridge trusted suite",
            "needs": "authorize",
            "if": TRUSTED_JOB_CONDITION,
            "runs-on": "copilot-extensions-ci",
            "timeout-minutes": "15",
            "permissions": {},
            "steps": [
                {
                    "name": "Check out immutable pull-request revision without credentials",
                    "env": {"PR_SHA": "${{ github.event.pull_request.head.sha }}"},
                    "run": CHECKOUT_RUN,
                },
                {
                    "uses": f"actions/setup-python@{SETUP_PYTHON_SHA}",
                    "with": {"python-version": "3.12"},
                },
                {"uses": f"astral-sh/setup-uv@{SETUP_UV_SHA}"},
                {
                    "name": "Run agent-bridge suite",
                    "run": "python tools/run-plugin-tests.py agent-bridge",
                },
            ],
        }
        if _canonical(trusted_job) != _canonical(expected_trusted_job):
            errors.append("self-hosted job does not match the reviewed contract")

    text = path.read_text(encoding="utf-8")
    compact_text = re.sub(r"\s+", "", text).casefold()
    if (
        "secrets" in compact_text
        or "github.token" in compact_text
        or "github['token']" in compact_text
        or 'github["token"]' in compact_text
    ):
        errors.append("self-hosted workflow must not expose repository secrets or token")
    if "github.event.pull_request.head.ref" in compact_text or "github.head_ref" in compact_text:
        errors.append("mutable pull-request head refs are forbidden")
    for match in re.finditer(r"(?m)^\s*-?\s*uses:\s*[^@\s]+@([^\s#]+)", text):
        if not re.fullmatch(r"[0-9a-f]{40}", match.group(1)):
            errors.append("all actions must be pinned to full commit SHAs")
    errors.extend(_validate_no_other_runner_routes(path))
    errors.extend(_validate_ci(path))
    return errors


def _validate_ci(path: Path) -> list[str]:
    errors: list[str] = []
    ci_path = path.parent / "ci.yml"
    ci_workflow, ci_errors = _load(ci_path)
    errors.extend(ci_errors)
    if ci_workflow is not None:
        ci_events = _mapping(ci_workflow.get("on"))
        if (
            ci_events is None
            or ci_events.get("pull_request") != {
                "branches-ignore": ["main"],
                "types": ["opened", "reopened", "synchronize", "edited"],
            }
        ):
            errors.append("ci.yml must exclude only main-base pull requests and include retarget edits")
        ci_jobs = _mapping(ci_workflow.get("jobs"))
        ci_env = _mapping(ci_workflow.get("env"))
        unit_profile = (
            ci_env is not None
            and ci_env.get("PROMOTION_UNIT_PROFILE") == "copilot-extensions.promotion-units/v1"
        )
        expected_guard = "python tools/check-trusted-ci.py"
        if not unit_profile:
            expected_guard += " && python -m pytest -q tools/test_check_trusted_ci.py"
        guard_found = False
        if ci_jobs is not None:
            checks = _mapping(ci_jobs.get("checks"))
            if checks is None:
                errors.append("ci.yml checks job is missing")
            elif (
                checks.get("if") != (SOURCE_JOB_CONDITION if unit_profile else None)
                or any(key in checks for key in ("needs", "continue-on-error"))
            ):
                errors.append("ci.yml checks job must retain reviewed event admission and remain dependency-free")
            elif isinstance(checks.get("steps"), list):
                for raw_step in checks["steps"]:
                    step = _mapping(raw_step)
                    if step is None:
                        continue
                    if (
                        step.get("name") == "Trusted self-hosted CI contract"
                        and _normalized(step.get("run"))
                        == expected_guard
                        and "if" not in step
                        and "continue-on-error" not in step
                    ):
                        guard_found = True
        if not guard_found:
            errors.append(
                "ci.yml must invoke the ungated trusted CI guard"
                + ("" if unit_profile else " and tests")
            )
        if unit_profile and ci_jobs is not None:
            if ci_workflow.get("run-name") != UNIT_RUN_NAME:
                errors.append("unit-only CI must distinguish metadata-only and executable PR run names")
            if set(ci_jobs) != {"checks", "unit-tests", "pr-gate"}:
                errors.append("unit-only CI must contain only guards, combined units and aggregate")
            check_steps = (_mapping(ci_jobs.get("checks")) or {}).get("steps", [])
            code_impact = [
                step for step in check_steps if isinstance(step, dict)
                and step.get("id") == "code-impact"
            ]
            if len(code_impact) != 1 or (
                str(code_impact[0].get("run", "")).strip() != CODE_IMPACT_SCRIPT
                or code_impact[0].get("timeout-minutes") != "2"
                or code_impact[0].get("env") != CODE_IMPACT_ENV
                or any(key in code_impact[0] for key in ("if", "continue-on-error"))
            ):
                errors.append("code guards require conservative pinned-input coverage admission")
            pre_uv_steps = [
                step for step in check_steps if isinstance(step, dict)
                and str(step.get("run", "")).strip() == "tools/check-pre-uv-tier"
            ]
            if len(pre_uv_steps) != 1 or (
                len(pre_uv_steps) == 1 and (
                    pre_uv_steps[0].get("if") != CODE_CONDITION
                    or pre_uv_steps[0].get("timeout-minutes") != "3"
                    or "continue-on-error" in pre_uv_steps[0]
                    or len(code_impact) != 1
                    or check_steps.index(pre_uv_steps[0]) <= check_steps.index(code_impact[0])
                )
            ):
                errors.append("pre-uv compilation requires prior code admission and its bounded required step")
            typecheck_steps = [
                [
                    step for step in check_steps if isinstance(step, dict)
                    and str(step.get("run", "")).strip() == command
                ]
                for command in (
                    "python tools/typecheck.py --prepare",
                    "python tools/typecheck.py --enforced",
                )
            ]
            if any(len(steps) != 1 for steps in typecheck_steps) or (
                all(len(steps) == 1 for steps in typecheck_steps)
                and (
                    check_steps.index(typecheck_steps[0][0]) >= check_steps.index(typecheck_steps[1][0])
                    or any(
                        step.get("timeout-minutes") != "6"
                        or step.get("if") != CODE_CONDITION
                        or "continue-on-error" in step
                        for steps in typecheck_steps for step in steps
                    )
                )
            ):
                errors.append("MyPy must prepare then enforce the admitted portfolio with bounded required steps")
            changefile_steps = [
                step for step in check_steps if isinstance(step, dict)
                and str(step.get("run", "")).startswith("python tools/check-changefile-presence.py")
            ]
            if len(changefile_steps) != 1:
                errors.append("release changefile lint must remain independent of executable coverage")
            for step in check_steps:
                if not isinstance(step, dict):
                    continue
                command = str(step.get("run", "")).strip()
                code_guard = command in CODE_GUARD_COMMANDS or command.startswith((
                    "python tools/check-module-size.py",
                    "python tools/prepare_bridge_contract_evidence.py",
                    "python tools/check-agent-bridge-contracts.py",
                ))
                if code_guard and (
                    step.get("if") not in CODE_GUARD_CONDITIONS
                    or len(code_impact) != 1
                    or check_steps.index(code_impact[0]) >= check_steps.index(step)
                    or "continue-on-error" in step
                ):
                    errors.append("code guards must follow validated executable coverage admission")
                if command.startswith("python tools/check-changefile-presence.py") and (
                    step.get("if") != CHANGEFILE_CONDITION
                    or "continue-on-error" in step
                ):
                    errors.append("release changefile lint must remain independent of executable coverage")
            ast_impact = [
                step for step in check_steps if isinstance(step, dict)
                and step.get("id") == "source-ast-impact"
            ]
            if len(ast_impact) != 1 or (
                str(ast_impact[0].get("run", "")).strip() != SOURCE_AST_SCRIPT
                or ast_impact[0].get("timeout-minutes") != "2"
                or ast_impact[0].get("env") != {
                    "EVENT": "${{ github.event_name }}",
                    "BASE": "${{ github.event.pull_request.base.sha }}",
                    "HEAD": "${{ github.event.pull_request.head.sha }}",
                }
                or any(key in ast_impact[0] for key in ("if", "continue-on-error"))
            ):
                errors.append("source AST guards require conservative pinned-input admission")
            for command in SOURCE_AST_COMMANDS:
                scans = [
                    step for step in check_steps if isinstance(step, dict)
                    and step.get("run") == command
                ]
                if len(scans) != 1 or len(ast_impact) != 1 or (
                    scans[0].get("if") != SOURCE_AST_CONDITION
                    or scans[0].get("timeout-minutes") != "6"
                    or "continue-on-error" in scans[0]
                    or check_steps.index(ast_impact[0]) >= check_steps.index(scans[0])
                    or len(code_impact) != 1
                    or check_steps.index(code_impact[0]) >= check_steps.index(scans[0])
                ):
                    errors.append("source AST guards must follow validated admission without weakening scans")
            inventory = [
                step for step in (_mapping(ci_jobs.get("checks")) or {}).get("steps", [])
                if isinstance(step, dict)
                and step.get("name") == "Marketplace isolation inventory (report-only)"
            ]
            if len(inventory) != 1 or (
                inventory[0].get("run") != "python tools/check-marketplace-isolation.py"
                or inventory[0].get("if") != CODE_CONDITION + " && github.event_name != 'pull_request'"
                or "continue-on-error" in inventory[0]
                or len(code_impact) != 1
                or check_steps.index(code_impact[0]) >= check_steps.index(inventory[0])
            ):
                errors.append("report-only inventory must remain on non-PR CI without becoming a strict PR gate")
            units = _mapping(ci_jobs.get("unit-tests"))
            if (
                units is None or "needs" in units
                or units.get("if") != UNIT_JOB_CONDITION
                or units.get("runs-on") != "ubuntu-latest"
                or units.get("timeout-minutes") != "10"
                or units.get("permissions") != {"contents": "read", "actions": "read"}
                or "continue-on-error" in units
                or units.get("outputs") != {
                    "run": "${{ steps.impact.outputs.run }}",
                    "result": "${{ steps.units.outcome }}",
                    "mode": "${{ steps.units.outputs.mode }}",
                    "origin_run": "${{ steps.units.outputs.origin_run }}",
                    "origin_attempt": "${{ steps.units.outputs.origin_attempt }}",
                    "packet_sha256": "${{ steps.units.outputs.packet_sha256 }}",
                }
            ):
                errors.append("unit packet must have the reviewed independent hosted ten-minute job")
            unit_steps = units.get("steps", []) if units else []
            impact = [
                step for step in unit_steps if isinstance(step, dict)
                and step.get("id") == "impact"
                and not any(key in step for key in ("if", "continue-on-error"))
                and isinstance(step.get("run"), str)
                and "ci_requires_units(" in step.get("run", "")
            ]
            if len(impact) != 1:
                errors.append("combined units must resolve impact before conditional execution")
            runner = [
                step for step in unit_steps if isinstance(step, dict)
                and step.get("id") == "units"
                and step.get("name") == "Qualify exact-input PR units"
                and step.get("run") == UNIT_COMMAND
                and step.get("env") == {"GH_TOKEN": "${{ github.token }}"}
                and step.get("if") == UNIT_CONDITION
                and "continue-on-error" not in step
            ]
            if (
                len(runner) != 1 or len(impact) != 1
                or unit_steps.index(impact[0]) >= unit_steps.index(runner[0])
            ):
                errors.append("unit-only CI must execute the exact admitted packet once")
            controller = [
                step for step in unit_steps if isinstance(step, dict)
                and step.get("name") == MAIN_CONTROLLER_STEP
                and step.get("run") == MAIN_CONTROLLER_COMMAND
                and step.get("if") == UNIT_CONDITION
                and not any(key in step for key in ("continue-on-error", "env"))
            ]
            if (
                len(controller) != 1 or len(runner) != 1
                or unit_steps.index(controller[0]) >= unit_steps.index(runner[0])
            ):
                errors.append("units must read Main's active release controller before qualifying its helpers")
            uploads = [
                step for step in unit_steps if isinstance(step, dict)
                and step.get("name") == "Upload freshly executed PR unit evidence"
            ]
            if len(uploads) != 1 or len(runner) != 1 or (
                uploads[0].get("uses") != "actions/upload-artifact@v4"
                or uploads[0].get("if") != UNIT_UPLOAD_CONDITION
                or uploads[0].get("with") != {
                    "name": "${{ steps.units.outputs.artifact_name }}",
                    "path": "${{ runner.temp }}/promotion-unit-evidence/*",
                    "if-no-files-found": "error", "retention-days": "7",
                }
                or any(key in uploads[0] for key in ("continue-on-error", "env"))
                or unit_steps.index(runner[0]) >= unit_steps.index(uploads[0])
            ):
                errors.append("only freshly executed units may publish exact-input reuse evidence")
            gate = _mapping(ci_jobs.get("pr-gate")) or {}
            if gate.get("name") != UNIT_GATE_NAME:
                errors.append("only PR events may publish the required PR check context")
            gate_steps = gate.get("steps")
            gate_step = (
                _mapping(gate_steps[0])
                if isinstance(gate_steps, list) and len(gate_steps) == 1 else None
            )
            if (
                set(gate.get("needs", [])) != {"checks", "unit-tests"}
                or gate.get("if") != UNIT_GATE_CONDITION
                or gate.get("permissions") != UNIT_GATE_PERMISSIONS
                or gate.get("timeout-minutes") != "15"
                or gate_step is None or set(gate_step) != {"name", "env", "run"}
                or gate_step.get("name") != "Require actual admitted unit evidence when selected"
                or gate_step.get("env") != UNIT_GATE_ENV
                or str(gate_step.get("run", "")).strip() != UNIT_GATE_SCRIPT
                or "continue-on-error" in gate
            ):
                errors.append("unit aggregate must require successful guards and the actual selected outcome")
            for job in ci_jobs.values():
                if not isinstance(job, dict):
                    continue
                for step in job.get("steps", []):
                    command = step.get("run", "") if isinstance(step, dict) else ""
                    if re.search(r"(?:-m\s+pytest|node\s+--test|run-plugin-tests|run-standalone-tests)", command):
                        errors.append("unit-only CI must not invoke a generic or integration test runner")
    return errors


def validate_dev_ratchet(path: Path) -> list[str]:
    """Check PR wiring in the development workflow, not the composed release workflow."""
    workflow, errors = _load(path)
    if workflow is None:
        return errors
    jobs = _mapping(workflow.get("jobs")) or {}
    steps = (_mapping(jobs.get("checks")) or {}).get("steps")
    ratchets = [
        step for step in steps if isinstance(step, dict)
        and step.get("name") == "Whole-file strict new-code ratchet"
    ] if isinstance(steps, list) else []
    if len(ratchets) != 1 or (
        ratchets[0].get("env") != {key: CODE_IMPACT_ENV[key] for key in ("BASE", "HEAD")}
        or str(ratchets[0].get("run", "")).strip() != RATCHET_SCRIPT
    ):
        errors.append("the whole-file ratchet must compare the feature head to its PR merge base")
    return errors


def main() -> int:
    errors = validate_workflow() + validate_dev_ratchet(WORKFLOW.with_name("ci.yml"))
    for error in errors:
        print(f"ERROR: {error}")
    if errors:
        return 1
    print("Trusted CI workflow contract is valid.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
