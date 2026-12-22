"""GitHub observed-check rollup with bounded, actionable failure diagnostics."""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import pairwise
from urllib.parse import urlparse

from ..pr_checks import MAX_FAILURES as MAX_FAILURES, MAX_TEXT_CHARS as MAX_TEXT_CHARS
from ..pr_checks import CheckFailure, ChecksReport, diagnostic_text as _text
from .github_check_pages import check_run_evidence_from_pages
from .observation_credentials import ObservationCredentialError

FAILED_CONCLUSIONS = frozenset({
    "failure", "timed_out", "action_required", "cancelled", "startup_failure", "stale",
})
_CONCLUSIONS = FAILED_CONCLUSIONS | {"success", "neutral", "skipped"}
_RUN_STATES = frozenset({"queued", "in_progress", "completed", "waiting", "requested", "pending"})
_ACTIONS_APP_ID = 15368
_ACTIONS_RUN_URL = re.compile(r"/actions/runs/([1-9][0-9]*)(?:/job/[1-9][0-9]*)?(?:[/?#]|$)")
_LINEAGE_MAX_REPOS = 64
_LINEAGE_MAX_ENTRIES = 512
_LINEAGE_BACKOFF_SECONDS = 60.0
_WorkflowIdentity = tuple[int, str, str]
_LineageKey = tuple[str, int] | tuple[str, int, str, str]
_WORKFLOW_RUN_CACHE: dict[tuple[str, str], dict[int, _WorkflowIdentity]] = {}
_WORKFLOW_SUITE_CACHE: dict[tuple[str, str], dict[int, _WorkflowIdentity]] = {}
_WORKFLOW_BACKOFF: dict[tuple[str, str, str], float] = {}


def clear_workflow_lineage_cache() -> None:
    """Clear cached Actions workflow-lineage lookups and failure backoffs."""
    _WORKFLOW_RUN_CACHE.clear()
    _WORKFLOW_SUITE_CACHE.clear()
    _WORKFLOW_BACKOFF.clear()
_TIMESTAMP = re.compile(
    r"(?P<clock>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-5][0-9](?::[0-5][0-9])?)"
    r"(?:[.,](?P<fraction>[0-9]{1,6}))?(?P<offset>Z|[+-][0-9]{2}(?::?[0-5][0-9])?)"
)


def _url(value: object) -> str:
    if not isinstance(value, str) or len(value) > MAX_TEXT_CHARS:
        return ""
    if any(not char.isprintable() or char.isspace() for char in value):
        return ""
    try:
        parsed = urlparse(value)
        valid = parsed.scheme in ("http", "https") and bool(parsed.netloc)
        return value if valid and not parsed.username and not parsed.password else ""
    except ValueError:
        return ""


@dataclass(frozen=True)
class _Attempt:
    index: int
    run_id: int
    started: datetime
    finished: datetime | None
    actions_run_id: int | None = None
    suite_id: int | None = None


def _time(value: object) -> datetime | None:
    if not isinstance(value, str) or (match := _TIMESTAMP.fullmatch(value)) is None:
        return None
    clock, fraction, offset = match.group("clock", "fraction", "offset")
    if len(clock) == 16:
        if fraction:
            return None
        clock += ":00"
    if fraction:
        clock += "." + fraction.ljust(6, "0")
    # Normalize spellings that Python 3.10's fromisoformat does not accept.
    offset = "+00:00" if offset == "Z" else offset
    if len(offset) == 3:
        offset += ":00"
    elif len(offset) == 5:
        offset = offset[:3] + ":" + offset[3:]
    try:
        return datetime.fromisoformat(clock + offset).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _actions_run_id(run: Mapping[str, object]) -> int | None:
    for field in ("details_url", "html_url"):
        value = run.get(field)
        if isinstance(value, str) and (match := _ACTIONS_RUN_URL.search(value)) is not None:
            return int(match.group(1))
    return None


def _is_actions_run(run: Mapping[str, object], app_id: int) -> bool:
    app = run.get("app")
    slug = str(app.get("slug", "")).strip().lower() if isinstance(app, dict) else ""
    return app_id == _ACTIONS_APP_ID or slug == "github-actions" or _actions_run_id(run) is not None


def _suite_id(run: Mapping[str, object]) -> int | None:
    suite = run.get("check_suite")
    if not isinstance(suite, dict):
        return None
    raw = suite.get("id")
    return raw if type(raw) is int and raw > 0 else None


def _run_lineage(
    run: Mapping[str, object],
    app_id: int,
    workflow_by_run: Mapping[int, _WorkflowIdentity],
    workflow_by_suite: Mapping[int, _WorkflowIdentity],
) -> _LineageKey | None:
    suite_id = _suite_id(run)
    if "check_suite" in run and suite_id is None:
        return None
    if _is_actions_run(run, app_id):
        actions_id = _actions_run_id(run)
        # Actions runs require proven workflow + event lineage across distinct
        # workflow runs; never fall back to same-run/same-suite keys because
        # sequential matrix jobs in one run share both run_id and check_suite.
        if actions_id is None:
            return None
        wf_from_run = workflow_by_run.get(actions_id)
        wf_from_suite = workflow_by_suite.get(suite_id) if suite_id is not None else None
        if wf_from_run is not None and wf_from_suite is not None and wf_from_run != wf_from_suite:
            return None
        wf = wf_from_run if wf_from_run is not None else wf_from_suite
        if wf is None:
            return None
        return ("workflow", wf[0], wf[1], wf[2])
    return ("suite", suite_id) if suite_id is not None else None


def _candidate_actions_ids(runs: Sequence[object]) -> tuple[set[int], set[int]]:
    by_key: dict[tuple[str, int], list[tuple[bool, int | None, int | None]]] = {}
    for run in runs:
        if not isinstance(run, dict):
            continue
        name, app = run.get("name"), run.get("app")
        app_id = app.get("id") if isinstance(app, dict) else None
        if not isinstance(name, str) or not name.strip() or type(app_id) is not int or app_id <= 0:
            continue
        if not _is_actions_run(run, app_id):
            continue
        failed = (
            str(run.get("status", "")).strip().lower() == "completed"
            and str(run.get("conclusion", "")).strip().lower() in FAILED_CONCLUSIONS
        )
        by_key.setdefault((name.casefold(), app_id), []).append(
            (failed, _actions_run_id(run), _suite_id(run)),
        )
    need_runs: set[int] = set()
    need_suites: set[int] = set()
    for entries in by_key.values():
        if len(entries) >= 2 and any(failed for failed, _, _ in entries):
            run_ids = {run_id for _, run_id, _ in entries if run_id is not None}
            # Only distinct workflow runs can supersede each other; skip lookup
            # when all runs share one actions_run_id (e.g. same-run matrix jobs).
            if len(run_ids) >= 2:
                need_runs.update(run_ids)
                need_suites.update(suite_id for _, _, suite_id in entries if suite_id is not None)
    return need_runs, need_suites


def _cache_store(
    cache_key: tuple[str, str],
    by_run: Mapping[int, _WorkflowIdentity],
    by_suite: Mapping[int, _WorkflowIdentity],
) -> None:
    if cache_key not in _WORKFLOW_RUN_CACHE and len(_WORKFLOW_RUN_CACHE) >= _LINEAGE_MAX_REPOS:
        oldest = next(iter(_WORKFLOW_RUN_CACHE))
        _WORKFLOW_RUN_CACHE.pop(oldest, None)
        _WORKFLOW_SUITE_CACHE.pop(oldest, None)
    run_map = _WORKFLOW_RUN_CACHE.setdefault(cache_key, {})
    suite_map = _WORKFLOW_SUITE_CACHE.setdefault(cache_key, {})
    run_map.update(by_run)
    suite_map.update(by_suite)
    while len(run_map) > _LINEAGE_MAX_ENTRIES:
        run_map.pop(next(iter(run_map)))
    while len(suite_map) > _LINEAGE_MAX_ENTRIES:
        suite_map.pop(next(iter(suite_map)))


def _record_backoff(backoff_key: tuple[str, str, str], now: float) -> None:
    if len(_WORKFLOW_BACKOFF) >= _LINEAGE_MAX_REPOS * 4:
        expired = [k for k, deadline in _WORKFLOW_BACKOFF.items() if deadline <= now]
        for k in expired:
            _WORKFLOW_BACKOFF.pop(k, None)
        if len(_WORKFLOW_BACKOFF) >= _LINEAGE_MAX_REPOS * 4:
            _WORKFLOW_BACKOFF.pop(next(iter(_WORKFLOW_BACKOFF)))
    _WORKFLOW_BACKOFF[backoff_key] = now + _LINEAGE_BACKOFF_SECONDS


def _read_workflow_lineage(
    repo: str, sha: str, *, host: str,
    invoke: Callable[[list[str]], subprocess.CompletedProcess[str]],
    need_runs: set[int],
    need_suites: set[int],
    clock: Callable[[], float] = time.monotonic,
) -> tuple[dict[int, _WorkflowIdentity], dict[int, _WorkflowIdentity]]:
    cache_key = (host.casefold(), repo.casefold())
    backoff_key = (cache_key[0], cache_key[1], sha)
    cached_runs = dict(_WORKFLOW_RUN_CACHE.get(cache_key, ()))
    cached_suites = dict(_WORKFLOW_SUITE_CACHE.get(cache_key, ()))
    if need_runs.issubset(cached_runs) and need_suites.issubset(cached_suites):
        return cached_runs, cached_suites
    now = clock()
    if _WORKFLOW_BACKOFF.get(backoff_key, 0.0) > now:
        return cached_runs, cached_suites

    workflow_by_run: dict[int, _WorkflowIdentity] = {}
    workflow_by_suite: dict[int, _WorkflowIdentity] = {}
    seen_runs: set[int] = set()
    records = 0
    for page in range(1, 22):
        try:
            proc = invoke([
                "gh", "api", "--hostname", host,
                f"/repos/{repo}/actions/runs?head_sha={sha}&per_page=100&page={page}",
            ])
        except ObservationCredentialError as exc:
            if (exc.details or {}).get("http_status") == 403:
                _record_backoff(backoff_key, now)
                return cached_runs, cached_suites
            raise
        if proc.returncode != 0:
            _record_backoff(backoff_key, now)
            return cached_runs, cached_suites
        try:
            body = json.loads(proc.stdout or "")
        except (ValueError, TypeError):
            _record_backoff(backoff_key, now)
            return cached_runs, cached_suites
        batch = body.get("workflow_runs") if isinstance(body, dict) else None
        total = body.get("total_count") if isinstance(body, dict) else None
        if (
            not isinstance(batch, list) or type(total) is not int
            or not 0 <= total <= 2_000 or len(batch) > 100
        ):
            _record_backoff(backoff_key, now)
            return cached_runs, cached_suites
        for item in batch:
            if not isinstance(item, dict) or item.get("head_sha") != sha:
                _record_backoff(backoff_key, now)
                return cached_runs, cached_suites
            run_id = item.get("id")
            wf_id = item.get("workflow_id")
            suite_id = item.get("check_suite_id")
            raw_event = item.get("event")
            event = raw_event.strip().lower() if isinstance(raw_event, str) else ""
            raw_branch = item.get("head_branch")
            branch = raw_branch.strip() if isinstance(raw_branch, str) else ""
            if (
                type(run_id) is not int or run_id <= 0
                or type(wf_id) is not int or wf_id <= 0
                or not event
                or not branch
                or any(not ch.isprintable() or ch.isspace() for ch in branch)
            ):
                _record_backoff(backoff_key, now)
                return cached_runs, cached_suites
            if run_id in seen_runs:
                continue
            seen_runs.add(run_id)
            identity = (wf_id, event, branch)
            workflow_by_run[run_id] = identity
            if type(suite_id) is int and suite_id > 0:
                prev = workflow_by_suite.get(suite_id)
                if prev is not None and prev != identity:
                    _record_backoff(backoff_key, now)
                    return cached_runs, cached_suites
                workflow_by_suite[suite_id] = identity
        records += len(batch)
        if records >= total or len(batch) < 100:
            if len(seen_runs) == total:
                _cache_store(cache_key, workflow_by_run, workflow_by_suite)
                cached_runs.update(workflow_by_run)
                cached_suites.update(workflow_by_suite)
                if need_runs.issubset(cached_runs) and need_suites.issubset(cached_suites):
                    _WORKFLOW_BACKOFF.pop(backoff_key, None)
                else:
                    _record_backoff(backoff_key, now)
                return cached_runs, cached_suites
            _record_backoff(backoff_key, now)
            return cached_runs, cached_suites
    _record_backoff(backoff_key, now)
    return cached_runs, cached_suites


def _superseded_runs(
    runs: Sequence[object],
    *,
    expected_head: str = "",
    workflow_by_run: Mapping[int, _WorkflowIdentity] = {},
    workflow_by_suite: Mapping[int, _WorkflowIdentity] = {},
) -> set[int]:
    series: dict[tuple[str, int, _LineageKey], list[_Attempt]] = {}
    poisoned_series: set[tuple[str, int, _LineageKey]] = set()
    poisoned_app_name: set[tuple[str, int]] = set()
    for index, run in enumerate(runs):
        if not isinstance(run, dict):
            continue
        status = str(run.get("status", "")).strip().lower()
        if status not in _RUN_STATES or (
            status == "completed" and str(run.get("conclusion", "")).strip().lower() not in _CONCLUSIONS
        ):
            continue
        name, app, run_id = run.get("name"), run.get("app"), run.get("id")
        app_id = app.get("id") if isinstance(app, dict) else None
        if not isinstance(name, str) or not name.strip() or type(app_id) is not int or app_id <= 0:
            continue
        app_key = (name.casefold(), app_id)
        if expected_head and run.get("head_sha") != expected_head:
            poisoned_app_name.add(app_key)
            continue
        lineage = _run_lineage(run, app_id, workflow_by_run, workflow_by_suite)
        if lineage is None:
            poisoned_app_name.add(app_key)
            continue
        key = (app_key[0], app_key[1], lineage)
        if type(run_id) is not int or run_id <= 0:
            poisoned_series.add(key)
            continue
        started = _time(run.get("started_at"))
        raw_end = run.get("completed_at")
        finished = _time(raw_end)
        if (
            started is None or (status == "completed" or raw_end is not None) and finished is None
            or finished is not None and finished < started
        ):
            poisoned_series.add(key)
            continue
        actions_id = _actions_run_id(run) if lineage[0] == "workflow" else None
        suite_id = _suite_id(run)
        series.setdefault(key, []).append(
            _Attempt(index, run_id, started, finished, actions_id, suite_id),
        )

    superseded: set[int] = set()
    for key, attempts in series.items():
        if key in poisoned_series or (key[0], key[1]) in poisoned_app_name or len(attempts) < 2:
            continue
        attempts.sort(key=lambda attempt: attempt.run_id)
        if key[2][0] == "workflow":
            # In GitHub Actions, multiple same-name check runs sharing one
            # workflow run or check suite (e.g. sequential max-parallel: 1
            # matrix jobs) are independent sibling jobs, not retries.
            seen_actions_runs: set[int] = set()
            seen_suites: set[int] = set()
            ambiguous_workflow = False
            for attempt in attempts:
                if (
                    attempt.actions_run_id is None
                    or attempt.actions_run_id in seen_actions_runs
                    or (attempt.suite_id is not None and attempt.suite_id in seen_suites)
                ):
                    ambiguous_workflow = True
                    break
                seen_actions_runs.add(attempt.actions_run_id)
                if attempt.suite_id is not None:
                    seen_suites.add(attempt.suite_id)
            if ambiguous_workflow or any(
                (a.actions_run_id or 0) >= (b.actions_run_id or 0)
                for a, b in pairwise(attempts)
            ):
                continue
        # Every consecutive pair must be strictly sequential (a finished before b
        # started). Any overlapping pair proves concurrent same-name jobs exist,
        # so a later third run cannot unambiguously supersede either of them.
        if any(
            a.run_id == b.run_id
            or a.finished is None
            or b.started < a.finished
            or (b.finished is not None and b.finished < a.finished)
            for a, b in pairwise(attempts)
        ):
            continue
        superseded.update(attempt.index for attempt in attempts[:-1])
    return superseded


def _read_pages(
    argv: list[str], invoke: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> subprocess.CompletedProcess[str]:
    """Keep gh from following later pages with an already-acquired credential."""
    launch = [argument for argument in argv[:-1] if argument != "--paginate"]
    pages: list[str] = []
    seen: set[str] = set()
    records = 0
    for page in range(1, 202):
        proc = invoke([*launch, f"{argv[-1]}?per_page=100&page={page}"])
        pages.append(proc.stdout or "")
        if proc.returncode:
            return subprocess.CompletedProcess(argv, proc.returncode, "\n".join(pages), "")
        try:
            body = json.loads(proc.stdout)
        except (ValueError, TypeError):
            break
        batch = body.get("check_runs") if isinstance(body, dict) else None
        total = body.get("total_count") if isinstance(body, dict) else None
        if (
            not isinstance(batch, list) or type(total) is not int
            or not 0 <= total <= 20_000 or len(batch) > 100
        ):
            break
        signature = json.dumps(batch, sort_keys=True)
        if batch and signature in seen:
            break
        seen.add(signature)
        records += len(batch)
        if records > 20_000:
            break
        if records >= total or len(batch) < 100:
            return subprocess.CompletedProcess(argv, 0, "\n".join(pages), "")
    return subprocess.CompletedProcess(argv, 1, "\n".join(pages), "")


def read_checks(
    repo: str, sha: str, *, host: str,
    invoke: Callable[[list[str]], subprocess.CompletedProcess[str]],
    renew_per_page: bool = False,
) -> ChecksReport:
    """Read existing status/check-run endpoints once; failure dominates pending.

    This is observed evidence, including optional reviewer checks. Neither a
    green rollup nor its diagnostic list proves required merge-policy readiness.
    """
    if not sha:
        return ChecksReport()
    proc = invoke([
        "gh", "api", "--hostname", host, f"/repos/{repo}/commits/{sha}/status",
    ])
    data: object = None
    if proc.returncode == 0:
        try:
            data = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            pass
    argv = [
        "gh", "api", "--paginate", "--hostname", host,
        f"/repos/{repo}/commits/{sha}/check-runs",
    ]
    proc = _read_pages(argv, invoke) if renew_per_page else invoke(argv)
    evidence = check_run_evidence_from_pages(proc.stdout or "")
    runs_complete = evidence.complete and proc.returncode == 0
    workflow_by_run: dict[int, _WorkflowIdentity] = {}
    workflow_by_suite: dict[int, _WorkflowIdentity] = {}
    if runs_complete:
        need_runs, need_suites = _candidate_actions_ids(evidence.runs)
        if need_runs:
            workflow_by_run, workflow_by_suite = _read_workflow_lineage(
                repo, sha, host=host, invoke=invoke,
                need_runs=need_runs, need_suites=need_suites,
            )
    return checks_from_data(
        data, evidence.runs, runs_complete=runs_complete,
        expected_head=sha, workflow_by_run=workflow_by_run,
        workflow_by_suite=workflow_by_suite,
    )


def checks_from_data(
    data: object, runs: Sequence[object], *, runs_complete: bool, expected_head: str = "",
    workflow_by_run: Mapping[int, _WorkflowIdentity] | None = None,
    workflow_by_suite: Mapping[int, _WorkflowIdentity] | None = None,
) -> ChecksReport:
    """Normalize native REST evidence and equivalent typed query evidence alike."""
    failures: list[CheckFailure] = []
    failure_count = 0
    superseded_failures: list[CheckFailure] = []
    superseded_count = 0
    any_signal = failure = pending = False
    status_readable = runs_readable = False

    def add(item: CheckFailure) -> None:
        nonlocal failure_count
        failure_count += 1
        if len(failures) < MAX_FAILURES:
            failures.append(item)

    if isinstance(data, dict):
        statuses = data.get("statuses")
        if isinstance(statuses, list):
            status_readable = True
            if "total_count" in data:
                total = data["total_count"]
                if type(total) is not int or total != len(statuses):
                    status_readable = False
        if isinstance(statuses, list) and statuses:
            any_signal = True
            raw = str(data.get("state", "")).strip().lower()
            failure = raw in ("failure", "error")
            pending = raw == "pending"
            if raw not in ("failure", "error", "pending", "success"):
                status_readable = False
            seen_contexts: set[str] = set()
            for status in statuses:
                if not isinstance(status, dict):
                    status_readable = False
                    continue
                state = str(status.get("state", "")).strip().lower()
                valid_state = state in ("failure", "error", "pending", "success")
                if not valid_state:
                    status_readable = False
                context = status.get("context")
                if isinstance(context, str) and context:
                    # Status arrays are newest-first; a rerun supersedes older context entries.
                    key = context.casefold()
                    if key in seen_contexts:
                        continue
                    seen_contexts.add(key)
                if not valid_state:
                    continue
                pending = pending or state == "pending"
                if state in ("failure", "error"):
                    failure = True
                    add(CheckFailure(
                        _text(status.get("context")) or "(unnamed commit status)",
                        state, "commit-status", _url(status.get("target_url")),
                        _text(status.get("description")),
                    ))
            if failure and not failures:
                add(CheckFailure(
                    "combined commit status", raw, "commit-status",
                    description="Provider aggregate failed without an identified failing status.",
                ))
    runs_readable = runs_complete and not (
        bool(expected_head) and any(
            isinstance(run, dict) and "head_sha" in run and run["head_sha"] != expected_head
            for run in runs
        )
    )
    for run in runs:
        if not isinstance(run, dict):
            runs_readable = False
            continue
        run_status = str(run.get("status", "")).strip().lower()
        if run_status not in _RUN_STATES:
            runs_readable = False
            continue
        if run_status == "completed" and str(run.get("conclusion", "")).strip().lower() not in _CONCLUSIONS:
            runs_readable = False
    superseded = (
        _superseded_runs(
            runs,
            expected_head=expected_head,
            workflow_by_run=workflow_by_run or {},
            workflow_by_suite=workflow_by_suite or {},
        )
        if runs_readable else set()
    )
    any_signal = any_signal or bool(runs)
    for index, run in enumerate(runs):
        if not isinstance(run, dict):
            continue
        run_status = str(run.get("status", "")).strip().lower()
        if run_status not in _RUN_STATES:
            continue
        if run_status != "completed":
            pending = pending or index not in superseded
            continue
        conclusion = str(run.get("conclusion", "")).strip().lower()
        if conclusion in FAILED_CONCLUSIONS:
            output = run.get("output")
            output = output if isinstance(output, dict) else {}
            description = output.get("summary") or output.get("title") or ""
            item = CheckFailure(
                _text(run.get("name")) or "(unnamed check run)",
                conclusion, "check-run",
                _url(run.get("details_url")) or _url(run.get("html_url")),
                _text(description),
            )
            if index in superseded:
                superseded_count += 1
                if len(superseded_failures) < MAX_FAILURES:
                    superseded_failures.append(item)
            else:
                failure = True
                add(item)

    complete = status_readable and runs_readable
    state = (
        "failure" if failure else "pending" if pending
        else ("success" if any_signal else "none") if complete else ""
    )
    return ChecksReport(
        state, tuple(failures), complete, failure_count - len(failures),
        tuple(superseded_failures), superseded_count - len(superseded_failures),
    )
