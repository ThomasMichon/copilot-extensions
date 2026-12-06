#!/usr/bin/env python3
"""Enforce GitHub Actions concurrency, scoping, macOS, and schedule hygiene.

Prevents runner-pool saturation under GitHub's 20-job / 5-macOS concurrency
limits. See ``docs/patterns/github-actions-workflows.md`` for the governing
pattern and rationale.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github" / "workflows"

MAX_UNSCOPED_PR_JOBS = 12
MAX_UNSCOPED_PR_MACOS_JOBS = 4

# Workflows that intentionally use non-cancelling or deferred concurrency rules.
# Keep this allowlist minimal; remove entries once migrated.
CONCURRENCY_ALLOWLIST: dict[str, str] = {
    "vault-generation-management.yml": "deferred to avoid conflicting with open PR #15484",
}

# Scheduled workflows allowed to run more often than every 6 hours.
FREQUENT_SCHEDULE_ALLOWLIST: dict[str, str] = {}

_CRON_STEP_RE = re.compile(r"^\*/([1-9][0-9]*)$")
_CRON_RANGE_STEP_RE = re.compile(r"^[0-9]+-[0-9]+/([1-9][0-9]*)$")


def _load_workflow(path: Path) -> tuple[dict[str, Any] | None, list[str]]:
    try:
        raw = yaml.load(
            path.read_text(encoding="utf-8"),
            Loader=getattr(yaml, "CBaseLoader", yaml.BaseLoader),
        )
    except (OSError, yaml.YAMLError) as exc:
        return None, [f"{path.name}: cannot parse YAML: {exc}"]
    if not isinstance(raw, dict):
        return None, [f"{path.name}: workflow must be a YAML mapping"]
    return raw, []


def _events(workflow: dict[str, Any]) -> dict[str, Any]:
    raw = workflow.get("on")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, list):
        return {str(item): {} for item in raw}
    if isinstance(raw, str):
        return {raw: {}}
    return {}


def _is_pr_branch_push(events: dict[str, Any]) -> bool:
    push = events.get("push")
    if not isinstance(push, dict):
        return False
    branches = push.get("branches")
    if not isinstance(branches, list):
        return False
    return any(str(branch).startswith("pr/") for branch in branches)


def _cancel_enabled(concurrency: Any) -> bool:
    if not isinstance(concurrency, dict):
        return False
    value = concurrency.get("cancel-in-progress")
    if value is None:
        return False
    text = str(value).strip().lower()
    if text in ("false", "0", ""):
        return False
    if text == "true":
        return True
    return "${{" in text


def _has_concurrency_with_cancel(workflow: dict[str, Any]) -> bool:
    top = workflow.get("concurrency")
    if isinstance(top, dict) and top.get("group"):
        return _cancel_enabled(top)
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        return False
    return all(
        isinstance(job, dict)
        and isinstance(job.get("concurrency"), dict)
        and bool(job["concurrency"].get("group"))
        and _cancel_enabled(job["concurrency"])
        for job in jobs.values()
    )


def _runs_on_is_macos(job: dict[str, Any]) -> bool:
    runs_on = job.get("runs-on")
    if isinstance(runs_on, str):
        return "macos" in runs_on.lower()
    if isinstance(runs_on, list):
        return any("macos" in str(item).lower() for item in runs_on)
    return False


def _job_is_change_gated(job: dict[str, Any]) -> bool:
    cond = job.get("if")
    if not isinstance(cond, str):
        return False
    return "needs." in cond and ".outputs." in cond


def _cron_runs_more_often_than_6h(expr: str) -> bool:
    parts = expr.strip().split()
    if len(parts) != 5:
        return False
    hour_field = parts[1]
    if hour_field == "*":
        return True
    match = _CRON_STEP_RE.match(hour_field) or _CRON_RANGE_STEP_RE.match(hour_field)
    if match:
        return int(match.group(1)) < 6
    if "," in hour_field:
        return len([item for item in hour_field.split(",") if item.strip()]) > 4
    return False


def check_workflow(path: Path) -> list[str]:
    workflow, errors = _load_workflow(path)
    if workflow is None:
        return errors

    events = _events(workflow)
    jobs_raw = workflow.get("jobs")
    jobs: dict[str, dict[str, Any]] = (
        {str(k): v for k, v in jobs_raw.items() if isinstance(v, dict)}
        if isinstance(jobs_raw, dict)
        else {}
    )

    is_pr = "pull_request" in events
    is_pr_push = _is_pr_branch_push(events)

    if (is_pr or is_pr_push) and path.name not in CONCURRENCY_ALLOWLIST:
        if not _has_concurrency_with_cancel(workflow):
            errors.append(
                f"{path.name}: pull_request / pr/** push workflows must declare "
                "concurrency with cancel-in-progress enabled"
            )

    if is_pr:
        unscoped_jobs = [name for name, job in jobs.items() if not _job_is_change_gated(job)]
        if len(jobs) > MAX_UNSCOPED_PR_JOBS and len(unscoped_jobs) > MAX_UNSCOPED_PR_JOBS:
            errors.append(
                f"{path.name}: {len(jobs)} PR jobs ({len(unscoped_jobs)} ungated) exceeds "
                f"limit {MAX_UNSCOPED_PR_JOBS}; add changed-files gating or consolidate OS jobs"
            )
        unscoped_macos = [
            name for name, job in jobs.items()
            if _runs_on_is_macos(job) and not _job_is_change_gated(job)
        ]
        if len(unscoped_macos) > MAX_UNSCOPED_PR_MACOS_JOBS:
            errors.append(
                f"{path.name}: {len(unscoped_macos)} ungated macOS PR jobs exceeds "
                f"limit {MAX_UNSCOPED_PR_MACOS_JOBS} (5-slot macOS concurrency ceiling)"
            )

    schedule = events.get("schedule")
    if isinstance(schedule, list) and path.name not in FREQUENT_SCHEDULE_ALLOWLIST:
        for entry in schedule:
            if not isinstance(entry, dict):
                continue
            cron = str(entry.get("cron", "")).strip()
            if _cron_runs_more_often_than_6h(cron):
                errors.append(
                    f"{path.name}: schedule '{cron}' runs more often than every 6 hours"
                )

    return errors


def validate_directory(workflows_dir: Path = WORKFLOWS_DIR) -> list[str]:
    errors: list[str] = []
    for path in sorted(workflows_dir.glob("*.y*ml")):
        if path.name.endswith(".lock.yml"):
            continue
        errors.extend(check_workflow(path))
    return errors


def main(argv: list[str] | None = None) -> int:
    target = Path(argv[0]) if argv else WORKFLOWS_DIR
    errors = validate_directory(target) if target.is_dir() else check_workflow(target)
    if errors:
        for err in errors:
            print(f"workflow-hygiene: {err}", file=sys.stderr)
        return 1
    print("workflow-hygiene: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
