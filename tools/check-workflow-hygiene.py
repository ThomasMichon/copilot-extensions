#!/usr/bin/env python3
"""Enforce GitHub Actions concurrency, scoping, macOS, and schedule hygiene.

Prevents runner-pool saturation under GitHub's 20-job / 5-macOS concurrency
limits. See ``docs/patterns/github-actions-workflows.md`` for the governing
pattern and rationale.
"""

from __future__ import annotations

import itertools
import re
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github" / "workflows"

MAX_UNSCOPED_PR_JOBS = 12
MAX_UNSCOPED_PR_MACOS_JOBS = 4
MIN_SCHEDULE_GAP_MINUTES = 360  # 6 hours

# Workflows that intentionally use non-cancelling or deferred concurrency rules.
# Keep this allowlist minimal; remove entries once migrated.
CONCURRENCY_ALLOWLIST: dict[str, str] = {
    "vault-generation-management.yml": "deferred to avoid conflicting with open PR #15484",
}

# Scheduled workflows allowed to run more often than every 6 hours.
FREQUENT_SCHEDULE_ALLOWLIST: dict[str, str] = {}

_MATRIX_EXPR_RE = re.compile(r"\$\{\{\s*matrix\.([A-Za-z0-9_-]+)\s*\}\}")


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


def _expand_static_matrix(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand static strategy.matrix (axes + include/exclude) into concrete cells."""
    strategy = job.get("strategy")
    if not isinstance(strategy, dict):
        return [{}]
    matrix = strategy.get("matrix")
    if not isinstance(matrix, dict):
        return [{}]

    axis_keys = [
        k for k in matrix if k not in ("include", "exclude") and isinstance(matrix[k], list)
    ]
    if axis_keys:
        axis_values = [matrix[k] for k in axis_keys]
        cells: list[dict[str, Any]] = [
            dict(zip(axis_keys, combo)) for combo in itertools.product(*axis_values)
        ]
    else:
        cells = []

    excludes = matrix.get("exclude")
    if isinstance(excludes, list):
        filtered: list[dict[str, Any]] = []
        for cell in cells:
            if any(
                isinstance(ex, dict) and all(cell.get(k) == v for k, v in ex.items())
                for ex in excludes
            ):
                continue
            filtered.append(cell)
        cells = filtered

    includes = matrix.get("include")
    if isinstance(includes, list):
        for inc in includes:
            if not isinstance(inc, dict):
                continue
            if not axis_keys:
                cells.append(dict(inc))
                continue
            matched = False
            for cell in cells:
                shared = [k for k in axis_keys if k in inc]
                if shared and all(cell.get(k) == inc[k] for k in shared):
                    cell.update(inc)
                    matched = True
            if not matched:
                cells.append(dict(inc))

    return cells or [{}]


def _resolve_runs_on(runs_on: Any, cell: dict[str, Any]) -> list[str]:
    def _sub(text: str) -> str:
        return _MATRIX_EXPR_RE.sub(
            lambda m: str(cell.get(m.group(1), m.group(0))),
            text,
        )

    if isinstance(runs_on, str):
        return [_sub(runs_on)]
    if isinstance(runs_on, list):
        return [_sub(str(item)) for item in runs_on]
    return []


def _expanded_runners(job: dict[str, Any]) -> list[list[str]]:
    runs_on = job.get("runs-on")
    return [_resolve_runs_on(runs_on, cell) for cell in _expand_static_matrix(job)]


def _is_macos_labels(labels: list[str]) -> bool:
    return any("macos" in label.lower() for label in labels)


def _job_is_change_gated(job: dict[str, Any]) -> bool:
    cond = job.get("if")
    if not isinstance(cond, str):
        return False
    return "needs." in cond and ".outputs." in cond


def _expand_cron_field(field: str, low: int, high: int) -> set[int] | None:
    values: set[int] = set()
    for part in field.split(","):
        token = part.strip()
        if not token:
            return None
        step = 1
        if "/" in token:
            base, step_raw = token.split("/", 1)
            if not step_raw.isdigit() or int(step_raw) <= 0:
                return None
            step = int(step_raw)
        else:
            base = token
        if base == "*":
            start, end = low, high
        elif "-" in base:
            a, b = base.split("-", 1)
            if not (a.isdigit() and b.isdigit()):
                return None
            start, end = int(a), int(b)
        elif base.isdigit():
            start = int(base)
            end = high if "/" in token else start
        else:
            return None
        if start < low or end > high or start > end:
            return None
        values.update(range(start, end + 1, step))
    return values or None


def _cron_runs_more_often_than_6h(expr: str) -> bool:
    parts = expr.strip().split()
    if len(parts) != 5:
        return False
    minutes = _expand_cron_field(parts[0], 0, 59)
    hours = _expand_cron_field(parts[1], 0, 23)
    if minutes is None or hours is None:
        return False
    times = sorted(h * 60 + m for h in hours for m in minutes)
    if len(times) > 4:
        return True
    if len(times) <= 1:
        return False
    gaps = [times[i + 1] - times[i] for i in range(len(times) - 1)]
    gaps.append((1440 - times[-1]) + times[0])
    return min(gaps) < MIN_SCHEDULE_GAP_MINUTES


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
        total_expanded = 0
        unscoped_expanded = 0
        unscoped_macos_expanded = 0
        for job in jobs.values():
            runners = _expanded_runners(job)
            count = len(runners)
            total_expanded += count
            if not _job_is_change_gated(job):
                unscoped_expanded += count
                unscoped_macos_expanded += sum(
                    1 for labels in runners if _is_macos_labels(labels)
                )
        if total_expanded > MAX_UNSCOPED_PR_JOBS and unscoped_expanded > MAX_UNSCOPED_PR_JOBS:
            errors.append(
                f"{path.name}: {total_expanded} expanded PR jobs ({unscoped_expanded} ungated) "
                f"exceeds limit {MAX_UNSCOPED_PR_JOBS}; add changed-files gating or consolidate OS jobs"
            )
        if unscoped_macos_expanded > MAX_UNSCOPED_PR_MACOS_JOBS:
            errors.append(
                f"{path.name}: {unscoped_macos_expanded} ungated macOS PR jobs exceeds "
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
