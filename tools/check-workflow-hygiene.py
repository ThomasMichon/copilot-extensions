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
MAX_PR_JOB_TIMEOUT_MINUTES = 60
MIN_SCHEDULE_GAP_MINUTES = 360  # 6 hours

# Workflows allowed to trigger on every pull_request without narrow path scoping.
BROAD_PR_TRIGGER_ALLOWLIST: frozenset[str] = frozenset({
    "ci.yml",
    "pr-signal.yml",
})

# Whole-tree top-level directories whose catch-all globs (e.g. plugins/**,
# plugins/**/*, plugins/*/**) are prohibited on specialized pull_request workflows.
BROAD_PR_PATH_PREFIXES: frozenset[str] = frozenset({
    "plugins",
    "libs",
    "services",
    "worktree-manager",
    "fleet-manager",
})

# Workflows that intentionally use non-cancelling or deferred concurrency rules.
# Keep this allowlist minimal; remove entries once migrated.
CONCURRENCY_ALLOWLIST: dict[str, str] = {}

# Path-filtered pr/** push workflows temporarily deferred while an open PR edits
# them. Prefer pull_request (branches: [dev]) so rebases do not fire on dev commits.
PR_BRANCH_PUSH_PATHS_ALLOWLIST: dict[str, str] = {}

# Scheduled workflows allowed to run more often than every 6 hours.
FREQUENT_SCHEDULE_ALLOWLIST: dict[str, str] = {
    "maintainer-approval.yml": (
        "Copilot-triggered review runs are held for Actions approval; the "
        "catch-up is the only automatic re-evaluation after a Copilot review"
    ),
}

_MATRIX_EXPR_RE = re.compile(r"\$\{\{\s*matrix\.([A-Za-z0-9_-]+)\s*\}\}")
_DYNAMIC_MATRIX_RE = re.compile(r"fromjson\s*\(", re.IGNORECASE)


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


def _is_pr_branch_push_with_paths(events: dict[str, Any]) -> bool:
    if not _is_pr_branch_push(events):
        return False
    push = events.get("push")
    return isinstance(push, dict) and bool(push.get("paths"))


def _has_dynamic_matrix(job: dict[str, Any]) -> bool:
    strategy = job.get("strategy")
    if not isinstance(strategy, dict):
        return False
    matrix = strategy.get("matrix")
    if isinstance(matrix, str):
        return bool(_DYNAMIC_MATRIX_RE.search(matrix))
    if isinstance(matrix, dict):
        return any(
            isinstance(value, str) and bool(_DYNAMIC_MATRIX_RE.search(value))
            for value in matrix.values()
        )
    return False


def _pull_request_paths(events: dict[str, Any]) -> list[str] | None:
    pr = events.get("pull_request")
    if not isinstance(pr, dict):
        return None
    paths = pr.get("paths")
    if not isinstance(paths, list):
        return None
    return [str(item).strip() for item in paths if str(item).strip()]


def _is_broad_pr_path(pattern: str) -> bool:
    """Return True when a pull_request paths entry matches the whole repo or a whole top-level tree."""
    text = pattern.strip().replace("\\", "/")
    if not text or text.startswith("!"):
        return False
    while text.startswith("./"):
        text = text[2:]
    text = text.strip("/")
    if not text:
        return True
    parts = [part for part in text.split("/") if part]
    if not parts:
        return True
    if all(part in ("*", "**") for part in parts):
        return True
    if parts[0] in BROAD_PR_PATH_PREFIXES and (
        len(parts) == 1 or all(part in ("*", "**") for part in parts[1:])
    ):
        return True
    return False


def _jobs_missing_uv_cache_flag(jobs: dict[str, dict[str, Any]]) -> list[str]:
    missing: list[str] = []
    for job_name, job in jobs.items():
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        for step in steps:
            if not isinstance(step, dict):
                continue
            uses = str(step.get("uses", "")).strip()
            if not uses.startswith("astral-sh/setup-uv"):
                continue
            with_cfg = step.get("with")
            if not isinstance(with_cfg, dict) or "enable-cache" not in with_cfg:
                missing.append(job_name)
                break
    return missing


def _jobs_exceeding_pr_timeout(jobs: dict[str, dict[str, Any]]) -> list[tuple[str, int]]:
    over: list[tuple[str, int]] = []
    for job_name, job in jobs.items():
        raw = job.get("timeout-minutes")
        if raw is None:
            continue
        text = str(raw).strip()
        if text.isdigit() and int(text) > MAX_PR_JOB_TIMEOUT_MINUTES:
            over.append((job_name, int(text)))
    return over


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
        base_cells: list[dict[str, Any]] = [
            dict(zip(axis_keys, combo)) for combo in itertools.product(*axis_values)
        ]
    else:
        base_cells = []

    excludes = matrix.get("exclude")
    if isinstance(excludes, list):
        filtered: list[dict[str, Any]] = []
        for cell in base_cells:
            if any(
                isinstance(ex, dict) and all(cell.get(k) == v for k, v in ex.items())
                for ex in excludes
            ):
                continue
            filtered.append(cell)
        base_cells = filtered

    added_cells: list[dict[str, Any]] = []
    includes = matrix.get("include")
    if isinstance(includes, list):
        for inc in includes:
            if not isinstance(inc, dict):
                continue
            if not axis_keys:
                added_cells.append(dict(inc))
                continue
            shared = [k for k in axis_keys if k in inc]
            if not shared:
                for cell in base_cells:
                    cell.update(inc)
                continue
            matched = False
            for cell in base_cells:
                if all(cell.get(k) == inc[k] for k in shared):
                    cell.update(inc)
                    matched = True
            if not matched:
                added_cells.append(dict(inc))

    return (base_cells + added_cells) or [{}]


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


_MONTH_NAMES: dict[str, str] = {
    "jan": "1", "feb": "2", "mar": "3", "apr": "4",
    "may": "5", "jun": "6", "jul": "7", "aug": "8",
    "sep": "9", "oct": "10", "nov": "11", "dec": "12",
}
_DOW_NAMES: dict[str, str] = {
    "sun": "0", "mon": "1", "tue": "2", "wed": "3",
    "thu": "4", "fri": "5", "sat": "6",
}


def _expand_cron_field(
    field: str, low: int, high: int, names: dict[str, str] | None = None,
) -> set[int] | None:
    normalized = field
    if names:
        normalized = re.sub(
            r"[A-Za-z]+",
            lambda m: names.get(m.group(0).lower(), m.group(0)),
            field,
        )
    values: set[int] = set()
    for part in normalized.split(","):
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
    import datetime

    parts = expr.strip().split()
    if len(parts) != 5:
        return True  # fail closed on malformed cron expressions
    minutes = _expand_cron_field(parts[0], 0, 59)
    hours = _expand_cron_field(parts[1], 0, 23)
    dom = _expand_cron_field(parts[2], 1, 31)
    months = _expand_cron_field(parts[3], 1, 12, _MONTH_NAMES)
    raw_dow = _expand_cron_field(parts[4], 0, 7, _DOW_NAMES)
    if None in (minutes, hours, dom, months, raw_dow):
        return True  # fail closed on unparseable cron expressions
    assert minutes is not None and hours is not None and dom is not None and months is not None and raw_dow is not None
    dow = {0 if d == 7 else d for d in raw_dow}  # 0=Sun .. 6=Sat
    dom_restricted = parts[2].strip() != "*"
    dow_restricted = parts[4].strip() != "*"

    times_in_day = sorted(h * 60 + m for h in hours for m in minutes)
    if len(times_in_day) > 4:
        return True
    # Check intra-day gaps first (applies on any eligible firing date).
    for i in range(len(times_in_day) - 1):
        if times_in_day[i + 1] - times_in_day[i] < MIN_SCHEDULE_GAP_MINUTES:
            return True

    # Simulate a full 366-day leap year + first 7 days of the following year to
    # measure exact inter-day gaps across restricted weekdays / dates / months.
    start = datetime.date(2024, 1, 1)
    prev_firing: int | None = None
    for offset in range(373):
        day = start + datetime.timedelta(days=offset)
        if day.month not in months:
            continue
        cron_dow = (day.weekday() + 1) % 7  # Python Mon=0..Sun=6 -> cron Sun=0..Sat=6
        dom_match = day.day in dom
        dow_match = cron_dow in dow
        if dom_restricted and dow_restricted:
            if not (dom_match or dow_match):
                continue
        elif not (dom_match and dow_match):
            continue
        day_base = offset * 1440
        first_today = day_base + times_in_day[0]
        if prev_firing is not None and (first_today - prev_firing) < MIN_SCHEDULE_GAP_MINUTES:
            return True
        prev_firing = day_base + times_in_day[-1]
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

    if _is_pr_branch_push_with_paths(events) and path.name not in PR_BRANCH_PUSH_PATHS_ALLOWLIST:
        errors.append(
            f"{path.name}: path-filtered push on pr/** triggers false positives on PR rebases "
            "(before..after includes merged dev commits); use pull_request (branches: [dev]) instead"
        )

    if is_pr and path.name not in BROAD_PR_TRIGGER_ALLOWLIST:
        pr_paths = _pull_request_paths(events)
        if not pr_paths:
            errors.append(
                f"{path.name}: pull_request workflow must declare narrow paths: scoping "
                "(only core required/signal workflows may run on every PR)"
            )
        else:
            broad = [p for p in pr_paths if _is_broad_pr_path(p)]
            if broad:
                errors.append(
                    f"{path.name}: pull_request paths contains broad catch-all glob(s) "
                    f"{broad}; scope paths tightly to this workflow's own subsystem and use "
                    "schedule/workflow_dispatch for full-roster runs"
                )

    if is_pr or is_pr_push:
        for job_name in _jobs_missing_uv_cache_flag(jobs):
            errors.append(
                f"{path.name}: job '{job_name}' uses astral-sh/setup-uv without explicit "
                "with.enable-cache (set enable-cache: true, or explicit false for cold-cache tests)"
            )
        for job_name, timeout in _jobs_exceeding_pr_timeout(jobs):
            errors.append(
                f"{path.name}: job '{job_name}' sets literal timeout-minutes: {timeout} "
                f"exceeding PR limit {MAX_PR_JOB_TIMEOUT_MINUTES}; lower the timeout or bound "
                "pull_request runs via expression"
            )
        total_expanded = 0
        unscoped_expanded = 0
        unscoped_macos_expanded = 0
        for job_name, job in jobs.items():
            runners = _expanded_runners(job)
            count = len(runners)
            total_expanded += count
            if not _job_is_change_gated(job):
                unscoped_expanded += count
                unscoped_macos_expanded += sum(
                    1 for labels in runners if _is_macos_labels(labels)
                )
                if _has_dynamic_matrix(job):
                    errors.append(
                        f"{path.name}: job '{job_name}' uses an ungated dynamic fromJson(...) "
                        "matrix on PR trigger; add an explicit needs.<job>.outputs.* guard"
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
        if path.name.endswith((".lock.yml", ".lock.yaml")):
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
