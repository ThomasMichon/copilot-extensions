"""Observed check evidence remains actionable without granting merge authority."""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict
from typing import Protocol

import pytest

from agent_worktrees import config, pr_contract, pr_ops, pr_watch, providers, tracking
from agent_worktrees.pr_checks import MAX_FAILURES, MAX_TEXT_CHARS, CheckFailure, ChecksReport
from agent_worktrees.providers import gitea, github
from agent_worktrees.providers.base import ProviderError
from agent_worktrees.providers.gitea_checks import combined_status_report
from agent_worktrees.providers.github_checks import checks_from_data
from agent_worktrees.providers.github_required_checks import RequiredChecksError, verified_merge_head
from agent_worktrees.providers.observation_credentials import ObservationCredentialError

HEAD = "a" * 40
REPO = "owner/project"
GITEA = "https://gitea.example.test"
PR = {"state": "open", "draft": False, "title": "Update", "labels": [],
      "head": {"sha": HEAD}, "base": {"ref": "dev"}, "user": {"login": "author"}}


class _Provider(Protocol):
    name: str


def _live(
    monkeypatch: pytest.MonkeyPatch, selected: _Provider, api_base: str = "",
) -> dict[str, object]:
    monkeypatch.setattr(providers, "get_provider", lambda _: selected)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_: "test-token")
    monkeypatch.setattr(pr_ops, "self_merge_bypass_note", lambda *_, **_options: None)
    policy = config.PRConfig(provider=selected.name, api_base=api_base)
    active = tracking.PRRecord(number=1, provider=selected.name, repo=REPO)
    result = pr_ops._live_pr_state(None, active, config.Config("", "", ""), prcfg=policy)
    assert result is not None
    live: dict[str, object] = result["live"]
    return live


def _status(state: str, context: str = "Build", url: str = "") -> dict[str, object]:
    return {"context": context, "state": state, "description": "Runner unavailable", "target_url": url}


def test_gitea_observed_failure_reaches_status_and_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    selected = gitea.GiteaProvider()
    url = f"{GITEA}/{REPO}/actions/runs/42"
    status = {"state": "failure", "total_count": 1, "statuses": [_status("failure", url=url)]}

    def curl(method: str, endpoint: str, token: str) -> tuple[int, str]:
        assert method == "GET" and token == "test-token"
        responses = {
            f"{GITEA}/api/v1/repos/{REPO}/pulls/1": PR,
            f"{GITEA}/api/v1/repos/{REPO}/commits/{HEAD}/status": status,
        }
        return 200, json.dumps(responses[endpoint])

    monkeypatch.setattr(selected, "_curl", curl)
    monkeypatch.setattr(selected, "_all_review_objs", lambda *_: ())
    snap = selected.get_snapshot(REPO, 1, api_base=GITEA, token="test-token")
    failure = CheckFailure("Build", "failure", "commit-status", url, "Runner unavailable")
    assert snap.check_failures == (failure,)
    events = pr_contract.compute_events(pr_contract.Baseline(checks_state="pending"), snap, ["checks_failed"])
    watch = pr_watch.decorate_events(events, REPO, 1, snap)
    assert events[0]["event"] == "checks_failed"
    for payload in (_live(monkeypatch, selected, GITEA), watch, *events):
        assert payload["check_failures"] == [asdict(failure)]
        assert payload["checks_state"] == "failure"
        assert payload["checks_scope"] == "observed"
        assert payload["checks_complete"] is True


@pytest.mark.parametrize(("target", "expected"), [
    ("/owner/project/actions/runs/42", f"{GITEA}/owner/project/actions/runs/42"),
    ("//other.example.test/x", ""), ("/../secret", ""), ("/a/%2e%2e/secret", ""),
    ("/\\other.example.test/x", ""), ("/with space", ""), ("/with\nnewline", ""),
    ("javascript:alert(1)", ""), ("https://user:pass@gitea.example.test/x", ""),
    ("https://@gitea.example.test/x", ""),
])
def test_gitea_only_exposes_safe_links(target: str, expected: str) -> None:
    report = combined_status_report({"statuses": [_status("error", url=target)]}, api_base=f"{GITEA}/api/v1")
    assert report.failures[0].url == expected


@pytest.mark.parametrize(("statuses", "expected"), [
    ([_status("success")], "success"),
    ([_status("pending")], "pending"),
    ([_status("warning")], "pending"),
    ([], "none"),
])
def test_gitea_handles_success_pending_and_empty_pending_aggregate(
    statuses: list[dict[str, object]], expected: str,
) -> None:
    aggregate = "pending" if not statuses else "success"
    report = combined_status_report({"state": aggregate, "statuses": statuses})
    assert report == ChecksReport(state=expected, complete=True)


def test_gitea_preserves_independent_statuses_with_duplicate_display_names() -> None:
    """Gitea's combined-status endpoint can return independent workflows sharing
    a display context name; never drop a failing status by deduplicating names."""
    report = combined_status_report({
        "state": "failure",
        "total_count": 3,
        "statuses": [
            _status("success", "Build", url="/owner/project/actions/runs/1"),
            _status("failure", "Build", url="/owner/project/actions/runs/2"),
            _status("failure", "Lint", url="/owner/project/actions/runs/3"),
        ],
    }, api_base=f"{GITEA}/api/v1")
    assert report.complete is True
    assert report.state == "failure"
    assert report.omitted == 0
    assert [(f.name, f.url) for f in report.failures] == [
        ("Build", f"{GITEA}/owner/project/actions/runs/2"),
        ("Lint", f"{GITEA}/owner/project/actions/runs/3"),
    ]


@pytest.mark.parametrize(("data", "expected"), [
    ({"total_count": 2, "statuses": [_status("success")]}, ""),
    ({"total_count": 2, "statuses": [_status("error")]}, "failure"),
    ({"total_count": 1, "statuses": []}, ""),
    ({"total_count": True, "statuses": [_status("success")]}, ""),
    ({"statuses": {}}, ""), ({"state": "success"}, ""), ([], ""),
    ({"statuses": [None]}, ""), ({"statuses": [_status("unrecognized")]}, ""),
])
def test_gitea_partial_evidence_cannot_be_green(data: object, expected: str) -> None:
    report = combined_status_report(data)
    assert not report.complete and report.state == expected
    if expected == "failure":
        assert report.failures[0].name == "Build"


def test_gitea_bounds_diagnostics_and_preserves_aggregate_failure() -> None:
    statuses = [_status("error", f"Build\n{i}") for i in range(MAX_FAILURES + 2)]
    statuses[0]["description"] = "x" * (MAX_TEXT_CHARS + 1)
    report = combined_status_report({"statuses": statuses})
    assert report.state == "failure" and report.complete
    assert len(report.failures) == MAX_FAILURES and report.omitted == 2
    assert report.failures[0].name == "Build 0"
    assert len(report.failures[0].description) == MAX_TEXT_CHARS
    assert report.failures[0].description.endswith("[truncated]")
    aggregate = combined_status_report({"state": "error", "statuses": [_status("success")]})
    assert aggregate.failures == (CheckFailure(
        "combined commit status", "error", "commit-status",
        description="Provider aggregate failed without an identified failing status.",
    ),)


@pytest.mark.parametrize("response", [(500, "{}"), (200, "{"), ProviderError("unavailable"), OSError("unavailable")])
def test_gitea_unavailable_check_read_degrades(
    monkeypatch: pytest.MonkeyPatch, response: tuple[int, str] | Exception,
) -> None:
    selected = gitea.GiteaProvider()

    def curl(*_args: object) -> tuple[int, str]:
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(selected, "_curl", curl)
    assert selected._combined_status_report(REPO, HEAD, GITEA, "test-token") == ChecksReport()


def test_gitea_check_read_does_not_swallow_credential_error(monkeypatch: pytest.MonkeyPatch) -> None:
    selected = gitea.GiteaProvider()

    def curl(*_args: object) -> tuple[int, str]:
        raise ObservationCredentialError("credential read refused")

    monkeypatch.setattr(selected, "_curl", curl)
    with pytest.raises(ObservationCredentialError):
        selected._combined_status_report(REPO, HEAD, GITEA, "test-token")


def _run(
    run_id: int, start: str, end: str | None, conclusion: str = "success", *,
    app: int = 17, suite: int = 500,
) -> dict[str, object]:
    return {
        "name": "Build", "id": run_id, "app": {"id": app}, "check_suite": {"id": suite},
        "head_sha": HEAD,
        "status": "completed" if end else "in_progress", "conclusion": conclusion if end else None,
        "started_at": f"2026-01-02T{start}", "completed_at": f"2026-01-02T{end}" if end else None,
        "html_url": f"https://example.test/runs/{run_id}", "output": {"summary": f"Attempt {run_id}"},
    }


def _report(*runs: dict[str, object], complete: bool = True) -> ChecksReport:
    return checks_from_data({"statuses": []}, runs, runs_complete=complete, expected_head=HEAD)


OLD = _run(100, "10:00:00Z", "10:01:00Z", "failure")
PENDING = _run(200, "11:05:00+01:00", None)
SUCCESS = _run(200, "11:05:00+01:00", "10:06:00Z")
HISTORY = CheckFailure("Build", "failure", "check-run", "https://example.test/runs/100", "Attempt 100")


@pytest.mark.parametrize("via_pending", [False, True])
def test_github_paginated_rerun_wakes_watch_and_preserves_history(
    monkeypatch: pytest.MonkeyPatch, via_pending: bool,
) -> None:
    pages = [[OLD]]

    def invoke(args: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        endpoint = args[-1]
        if endpoint.endswith("/status"):
            body = '{"statuses":[]}'
        elif endpoint.endswith("/check-runs"):
            body = "\n".join(
                json.dumps({"check_runs": page, "total_count": sum(map(len, pages))}) for page in pages
            )
        elif "/reviews?" in endpoint:
            body = "[]"
        else:
            assert endpoint.endswith("/pulls/1")
            body = json.dumps(PR)
        return subprocess.CompletedProcess(args, 0, body, "")

    monkeypatch.setattr(github, "run_cli", invoke)
    selected = github.GitHubProvider()

    def fetch() -> pr_contract.PRSnapshot:
        return selected.get_snapshot(REPO, 1)

    before = fetch()
    assert before.checks_state == "failure" and before.check_failures == (HISTORY,)
    pages = [[SUCCESS], [OLD]]
    after = fetch()
    pages.reverse()
    assert fetch() == after and before.head_sha == after.head_sha == HEAD
    polls = iter([after])
    if via_pending:
        pages = [[OLD], [PENDING]]
        pending = fetch()
        assert pending.checks_state == "pending" and pending.check_failures == ()
        assert pending.superseded_check_failures == (HISTORY,)
        polls = iter([pending, after])

    result = pr_watch.run_wait(
        repo=REPO, pr=1, until=["checks_succeeded"], baseline=pr_contract.Baseline.from_snapshot(before),
        fetch=lambda: next(polls), timeout=1, interval=1, now=lambda: 0.0, sleep=lambda _: None,
    )
    assert result.matched and result.payload["transitions"] == ["checks_succeeded"]
    pages = [[OLD], [SUCCESS]]
    for payload in (_live(monkeypatch, selected), result.payload, result.payload["events"][0]):
        assert payload["checks_state"] == "success" and payload["checks_complete"] is True
        assert payload["check_failures"] == []
        assert payload["superseded_check_failures"] == [asdict(HISTORY)]


@pytest.mark.parametrize(("new", "complete"), [
    ({**SUCCESS, "app": {"id": 18}}, True),
    ({**SUCCESS, "app": {}}, True),
    ({key: value for key, value in SUCCESS.items() if key != "id"}, True),
    ({**SUCCESS, "id": True}, True),
    ({**SUCCESS, "id": 99}, True),
    ({**SUCCESS, "started_at": None}, True),
    ({**SUCCESS, "started_at": "bad date"}, True),
    ({**SUCCESS, "started_at": "2026-01-02T10:05:00"}, True),
    ({**SUCCESS, "started_at": "2026-01-02T11:05:00+00:60"}, True),
    ({**SUCCESS, "started_at": "2026-01-02T10:00:30Z"}, True),
    ({**SUCCESS, "completed_at": "2026-01-02T10:03:00Z"}, True),
    ({**SUCCESS, "head_sha": "b" * 40}, False),
    ({key: value for key, value in SUCCESS.items() if key != "head_sha"}, True),
    ({key: value for key, value in SUCCESS.items() if key != "check_suite"}, True),
    ({**SUCCESS, "check_suite": {"id": 501}}, True),
    ({**SUCCESS, "conclusion": "unknown"}, False),
])
def test_github_requires_positive_proof_to_supersede(new: dict[str, object], complete: bool) -> None:
    report = _report(new, OLD)
    assert report.state == "failure" and report.failures == (HISTORY,) and report.complete is complete
    assert report.superseded_failures == ()


def test_github_keeps_failures_from_incomplete_pages_and_current_reruns() -> None:
    assert _report(SUCCESS, OLD, complete=False) == ChecksReport("failure", (HISTORY,))
    new_failure = {**SUCCESS, "name": "BUILD", "conclusion": "failure"}
    report = _report(new_failure, {**OLD, "conclusion": "success"})
    assert report.state == "failure" and report.complete and report.superseded_failures == ()
    assert report.failures[0].name == "BUILD" and report.failures[0].url.endswith("/200")


def test_github_bounds_superseded_history_separately() -> None:
    older = [{**OLD, "name": f"Build {i}", "id": i + 1} for i in range(MAX_FAILURES + 1)]
    newer = [{**SUCCESS, "name": run["name"], "id": 100 + i} for i, run in enumerate(older)]
    report = _report(*older, *newer)
    assert report.state == "success" and report.complete and report.failures == ()
    assert len(report.superseded_failures) == MAX_FAILURES and report.superseded_failures_omitted == 1


@pytest.mark.parametrize(("blocked_by", "error"), [
    ("missing", "required checks are missing"),
    ("failed", "required checks are missing"),
    ("unreadable", "required-check verification failed"),
    ("integration", "wrong integration"),
    ("threads", "unresolved review threads"),
])
def test_observed_green_does_not_satisfy_authoritative_gate(blocked_by: str, error: str) -> None:
    report = _report(OLD, SUCCESS)
    assert report.state == "success" and report.complete and report.superseded_failures == (HISTORY,)

    def invoke(args: list[str]) -> subprocess.CompletedProcess[str]:
        endpoint = args[2]
        data: object
        if endpoint == "checks":
            if blocked_by == "unreadable":
                return subprocess.CompletedProcess(args, 1, "", "unavailable")
            data = [] if blocked_by == "missing" else [{
                "name": "Build", "bucket": "fail" if blocked_by == "failed" else "pass",
                "link": "https://example.test/runs/other" if blocked_by == "integration" else "",
            }]
        elif endpoint.endswith("/pulls/1"):
            data = PR
        elif endpoint == "graphql":
            repo: dict[str, object] = {"ref": {"branchProtectionRule": None}}
            if any("reviewThreads" in arg for arg in args):
                repo = {"pullRequest": {
                    "headRefOid": HEAD, "baseRefName": "dev",
                    "reviewThreads": {
                        "nodes": [{"id": "thread-1", "isResolved": False}],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    },
                }}
            data = {"data": {"repository": repo}}
        elif "/rules/branches/" in endpoint:
            data = [[{
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [{"context": "Build", "integration_id": 17}]},
            }, {
                "type": "pull_request",
                "parameters": {"required_review_thread_resolution": True},
            }]]
        else:
            assert endpoint.endswith("/check-runs")
            runs = [SUCCESS]
            if blocked_by == "integration":
                runs.append({**SUCCESS, "app": {"id": 18}, "html_url": "https://example.test/runs/other"})
            data = [{"check_runs": runs, "total_count": len(runs)}]
        return subprocess.CompletedProcess(args, 0, json.dumps(data), "")

    with pytest.raises(RequiredChecksError, match=error):
        verified_merge_head(REPO, 1, invoke=invoke, host="github.com", expected_head_sha=HEAD)


def test_gitea_native_status_field_and_conflict_handling() -> None:
    from agent_worktrees.providers.gitea_checks import combined_status_report

    native = combined_status_report({
        "state": "failure",
        "total_count": 1,
        "statuses": [{
            "context": "ci/build",
            "status": "failure",
            "description": "compile error",
            "target_url": "/owner/repo/actions/runs/99",
        }],
    }, api_base="https://gitea.example.test/api/v1")
    assert native.state == "failure" and native.complete is True
    assert len(native.failures) == 1
    assert native.failures[0].name == "ci/build"
    assert native.failures[0].url == "https://gitea.example.test/owner/repo/actions/runs/99"

    conflicting = combined_status_report({
        "state": "success",
        "total_count": 1,
        "statuses": [{"context": "ci/build", "status": "failure", "state": "success"}],
    }, api_base="https://gitea.example.test/api/v1")
    assert conflicting.complete is False and conflicting.state == ""


def test_github_poisoned_series_and_malformed_run_refuse_supersession() -> None:
    poisoned = _report(OLD, SUCCESS, {
        "name": "Build", "app": {"id": 17}, "status": "completed", "conclusion": "success",
        "started_at": "2026-11-01T00:05:00Z", "completed_at": "2026-11-01T00:06:00Z",
    })
    assert poisoned.state == "failure" and poisoned.failures == (HISTORY,)
    assert poisoned.superseded_failures == ()

    malformed = checks_from_data(
        {"state": "success", "statuses": []},
        [OLD, SUCCESS, "not-a-dict"],
        runs_complete=True,
        expected_head=HEAD,
    )
    assert malformed.complete is False
    assert malformed.state == "failure" and malformed.failures == (HISTORY,)
    assert malformed.superseded_failures == ()


def test_github_three_run_overlap_refuses_supersession() -> None:
    """If earlier same-series runs A and B overlap, a third run C starting after
    both finish cannot prove which parallel job C replaced."""
    run_a = _run(100, "10:00:00Z", "10:05:00Z", "failure")
    run_b = _run(150, "10:01:00Z", "10:03:00Z", "success")
    run_c = _run(200, "10:06:00Z", "10:07:00Z", "success")
    report = _report(run_a, run_b, run_c)
    assert report.complete is True
    assert report.state == "failure"
    assert report.failures == (HISTORY,)
    assert report.superseded_failures == ()


@pytest.mark.parametrize("case", [
    "same-workflow",
    "independent-workflows",
    "different-event",
    "different-branch",
    "missing-branch",
    "workflow-lookup-unavailable",
])
def test_github_actions_requires_stable_workflow_lineage(case: str) -> None:
    from agent_worktrees.providers.github_checks import clear_workflow_lineage_cache, read_checks

    clear_workflow_lineage_cache()
    old_actions = {
        **_run(100, "10:00:00Z", "10:01:00Z", "failure", app=15368, suite=1001),
        "app": {"id": 15368, "slug": "github-actions"},
        "details_url": f"https://github.com/{REPO}/actions/runs/44100/job/100",
        "html_url": f"https://github.com/{REPO}/actions/runs/44100/job/100",
    }
    new_actions = {
        **_run(200, "10:05:00Z", "10:06:00Z", "success", app=15368, suite=1002),
        "app": {"id": 15368, "slug": "github-actions"},
        "details_url": f"https://github.com/{REPO}/actions/runs/44200/job/200",
        "html_url": f"https://github.com/{REPO}/actions/runs/44200/job/200",
    }
    expected_history = CheckFailure(
        "Build", "failure", "check-run",
        f"https://github.com/{REPO}/actions/runs/44100/job/100", "Attempt 100",
    )

    def invoke(args: list[str]) -> subprocess.CompletedProcess[str]:
        endpoint = args[-1]
        if endpoint.endswith("/status"):
            return subprocess.CompletedProcess(args, 0, '{"statuses":[]}', "")
        if endpoint.endswith("/check-runs"):
            payload = {"check_runs": [old_actions, new_actions], "total_count": 2}
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
        assert "/actions/runs?" in endpoint
        if case == "workflow-lookup-unavailable":
            return subprocess.CompletedProcess(args, 1, "", "unavailable")
        wf_new = 888 if case == "independent-workflows" else 777
        event_new = "push" if case == "different-event" else "pull_request_target"
        branch_new: object = (
            "pr/other" if case == "different-branch"
            else "" if case == "missing-branch"
            else "pr/update"
        )
        payload = {
            "total_count": 2,
            "workflow_runs": [
                {"id": 44100, "workflow_id": 777, "event": "pull_request_target", "head_branch": "pr/update", "check_suite_id": 1001, "head_sha": HEAD},
                {"id": 44200, "workflow_id": wf_new, "event": event_new, "head_branch": branch_new, "check_suite_id": 1002, "head_sha": HEAD},
            ],
        }
        return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

    report = read_checks(REPO, HEAD, host="github.com", invoke=invoke)
    assert report.complete is True
    if case == "same-workflow":
        assert report.state == "success"
        assert report.failures == ()
        assert report.superseded_failures == (expected_history,)
    else:
        assert report.state == "failure"
        assert report.failures == (expected_history,)
        assert report.superseded_failures == ()


@pytest.mark.parametrize("mode", ["same-run-matrix", "multi-job-workflow"])
def test_github_actions_same_name_matrix_jobs_are_not_retries(mode: str) -> None:
    """Sequential same-name matrix jobs in one Actions run (or a workflow run
    that emits multiple same-name jobs) must never hide an earlier failure."""
    from agent_worktrees.providers.github_checks import clear_workflow_lineage_cache, read_checks

    clear_workflow_lineage_cache()
    matrix_fail = {
        **_run(100, "10:00:00Z", "10:01:00Z", "failure", app=15368, suite=1001),
        "app": {"id": 15368, "slug": "github-actions"},
        "details_url": f"https://github.com/{REPO}/actions/runs/44100/job/100",
        "html_url": f"https://github.com/{REPO}/actions/runs/44100/job/100",
    }
    matrix_pass = {
        **_run(101, "10:02:00Z", "10:03:00Z", "success", app=15368, suite=1001),
        "app": {"id": 15368, "slug": "github-actions"},
        "details_url": f"https://github.com/{REPO}/actions/runs/44100/job/101",
        "html_url": f"https://github.com/{REPO}/actions/runs/44100/job/101",
    }
    later_pass = {
        **_run(200, "10:05:00Z", "10:06:00Z", "success", app=15368, suite=1002),
        "app": {"id": 15368, "slug": "github-actions"},
        "details_url": f"https://github.com/{REPO}/actions/runs/44200/job/200",
        "html_url": f"https://github.com/{REPO}/actions/runs/44200/job/200",
    }
    runs = [matrix_fail, matrix_pass] if mode == "same-run-matrix" else [matrix_fail, matrix_pass, later_pass]
    actions_calls = 0

    def invoke(args: list[str]) -> subprocess.CompletedProcess[str]:
        nonlocal actions_calls
        endpoint = args[-1]
        if endpoint.endswith("/status"):
            return subprocess.CompletedProcess(args, 0, '{"statuses":[]}', "")
        if endpoint.endswith("/check-runs"):
            return subprocess.CompletedProcess(args, 0, json.dumps({"check_runs": runs, "total_count": len(runs)}), "")
        actions_calls += 1
        payload = {
            "total_count": 2,
            "workflow_runs": [
                {"id": 44100, "workflow_id": 777, "event": "pull_request", "head_branch": "pr/update", "check_suite_id": 1001, "head_sha": HEAD},
                {"id": 44200, "workflow_id": 777, "event": "pull_request", "head_branch": "pr/update", "check_suite_id": 1002, "head_sha": HEAD},
            ],
        }
        return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

    report = read_checks(REPO, HEAD, host="github.com", invoke=invoke)
    assert report.complete is True
    assert report.state == "failure"
    assert len(report.failures) == 1 and report.failures[0].url.endswith("/job/100")
    assert report.superseded_failures == ()
    if mode == "same-run-matrix":
        assert actions_calls == 0


def test_github_actions_lineage_caches_and_backs_off_repeated_polls() -> None:
    from agent_worktrees.providers.github_checks import clear_workflow_lineage_cache, read_checks

    old_actions = {
        **_run(100, "10:00:00Z", "10:01:00Z", "failure", app=15368, suite=1001),
        "app": {"id": 15368, "slug": "github-actions"},
        "details_url": f"https://github.com/{REPO}/actions/runs/44100/job/100",
        "html_url": f"https://github.com/{REPO}/actions/runs/44100/job/100",
    }
    new_actions = {
        **_run(200, "10:05:00Z", "10:06:00Z", "success", app=15368, suite=1002),
        "app": {"id": 15368, "slug": "github-actions"},
        "details_url": f"https://github.com/{REPO}/actions/runs/44200/job/200",
        "html_url": f"https://github.com/{REPO}/actions/runs/44200/job/200",
    }

    # 1. Success path: second unchanged-head poll reuses cached lineage (0 extra calls).
    clear_workflow_lineage_cache()
    actions_calls = 0

    def invoke_ok(args: list[str]) -> subprocess.CompletedProcess[str]:
        nonlocal actions_calls
        endpoint = args[-1]
        if endpoint.endswith("/status"):
            return subprocess.CompletedProcess(args, 0, '{"statuses":[]}', "")
        if endpoint.endswith("/check-runs"):
            return subprocess.CompletedProcess(
                args, 0, json.dumps({"check_runs": [old_actions, new_actions], "total_count": 2}), "",
            )
        actions_calls += 1
        return subprocess.CompletedProcess(args, 0, json.dumps({
            "total_count": 2,
            "workflow_runs": [
                {"id": 44100, "workflow_id": 777, "event": "pull_request", "head_branch": "pr/update", "check_suite_id": 1001, "head_sha": HEAD},
                {"id": 44200, "workflow_id": 777, "event": "pull_request", "head_branch": "pr/update", "check_suite_id": 1002, "head_sha": HEAD},
            ],
        }), "")

    first = read_checks(REPO, HEAD, host="github.com", invoke=invoke_ok)
    second = read_checks(REPO, HEAD, host="github.com", invoke=invoke_ok)
    assert first == second and first.state == "success" and actions_calls == 1

    # 2. Failure backoff path: repeated poll after failure makes 0 extra /actions/runs calls.
    clear_workflow_lineage_cache()
    fail_calls = 0

    def invoke_fail(args: list[str]) -> subprocess.CompletedProcess[str]:
        nonlocal fail_calls
        endpoint = args[-1]
        if endpoint.endswith("/status"):
            return subprocess.CompletedProcess(args, 0, '{"statuses":[]}', "")
        if endpoint.endswith("/check-runs"):
            return subprocess.CompletedProcess(
                args, 0, json.dumps({"check_runs": [old_actions, new_actions], "total_count": 2}), "",
            )
        fail_calls += 1
        return subprocess.CompletedProcess(args, 1, "", "HTTP 403 Forbidden")

    r1 = read_checks(REPO, HEAD, host="github.com", invoke=invoke_fail)
    r2 = read_checks(REPO, HEAD, host="github.com", invoke=invoke_fail)
    assert r1.state == "failure" and r2.state == "failure" and fail_calls == 1


@pytest.mark.parametrize("transport", ["cli-renewable", "direct-http"])
def test_github_actions_optional_403_degrades_without_aborting_snapshot(transport: str) -> None:
    from agent_worktrees.providers.github_checks import clear_workflow_lineage_cache

    clear_workflow_lineage_cache()
    old_actions = {
        **_run(100, "10:00:00Z", "10:01:00Z", "failure", app=15368, suite=1001),
        "app": {"id": 15368, "slug": "github-actions"},
        "details_url": f"https://github.com/{REPO}/actions/runs/44100/job/100",
        "html_url": f"https://github.com/{REPO}/actions/runs/44100/job/100",
    }
    new_actions = {
        **_run(200, "10:05:00Z", "10:06:00Z", "success", app=15368, suite=1002),
        "app": {"id": 15368, "slug": "github-actions"},
        "details_url": f"https://github.com/{REPO}/actions/runs/44200/job/200",
        "html_url": f"https://github.com/{REPO}/actions/runs/44200/job/200",
    }

    def native_read(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        endpoint = argv[-1]
        if endpoint.endswith("/status"):
            return subprocess.CompletedProcess(argv, 0, '{"statuses":[]}', "")
        if "/check-runs" in endpoint:
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"check_runs": [old_actions, new_actions], "total_count": 2}), "",
            )
        assert "/actions/runs?" in endpoint
        if transport == "direct-http":
            raise ObservationCredentialError(
                "observation authorization lost", transient=True, details={"http_status": 403},
            )
        return subprocess.CompletedProcess(argv, 1, "", "gh: Resource not accessible by integration (HTTP 403)")

    selected = github.GitHubProvider()
    report = selected._checks_report(
        REPO, HEAD, None, host="github.com",
        credential_env=lambda: {"GH_TOKEN": "tok"},
        native_read=native_read,
    )
    assert report.complete is True
    assert report.state == "failure"
    assert len(report.failures) == 1 and report.failures[0].url.endswith("/job/100")
    assert report.superseded_failures == ()

    # HTTP 401 and credential-source failures still abort the observation.
    clear_workflow_lineage_cache()

    def native_read_401(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if "/actions/runs?" in argv[-1]:
            if transport == "direct-http":
                raise ObservationCredentialError(
                    "observation authorization lost", transient=True, details={"http_status": 401},
                )
            return subprocess.CompletedProcess(argv, 1, "", "gh: Bad credentials (HTTP 401)")
        return native_read(argv)

    with pytest.raises(ObservationCredentialError):
        selected._checks_report(
            REPO, HEAD, None, host="github.com",
            credential_env=lambda: {"GH_TOKEN": "tok"},
            native_read=native_read_401,
        )


def test_gitea_header_pagination_catches_page_local_json_total_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.providers.gitea_pagination import CountedResponse, counted_page

    url = f"{GITEA}/api/v1/repos/{REPO}/commits/{HEAD}/status"
    assert counted_page("GET", url) is True
    selected = gitea.GiteaProvider()
    body = json.dumps({"state": "success", "total_count": 1, "statuses": [_status("success")]})

    # Page 1 has 1 passing status and page-local JSON total_count=1, but X-Total-Count=2.
    monkeypatch.setattr(selected, "_curl", lambda *_a, **_kw: CountedResponse(200, body, 2))
    partial = selected._combined_status_report(REPO, HEAD, GITEA, "test-token")
    assert partial.complete is False and partial.state == ""

    # Missing X-Total-Count header on a counted transport with non-empty statuses is incomplete.
    monkeypatch.setattr(selected, "_curl", lambda *_a, **_kw: CountedResponse(200, body, None))
    uncounted = selected._combined_status_report(REPO, HEAD, GITEA, "test-token")
    assert uncounted.complete is False and uncounted.state == ""

    # Matching X-Total-Count=1 proves the single-page result is complete.
    monkeypatch.setattr(selected, "_curl", lambda *_a, **_kw: CountedResponse(200, body, 1))
    full = selected._combined_status_report(REPO, HEAD, GITEA, "test-token")
    assert full.complete is True and full.state == "success"


@pytest.mark.parametrize(("data", "expected_state", "expected_failures"), [
    ({"state": "unrecognized", "total_count": 0, "statuses": []}, "", 0),
    ({"state": "failure", "total_count": 0, "statuses": []}, "failure", 1),
    ({"state": "error", "total_count": 2, "statuses": []}, "failure", 1),
])
def test_gitea_empty_statuses_validates_aggregate_state(
    data: dict[str, object], expected_state: str, expected_failures: int,
) -> None:
    report = combined_status_report(data)
    assert report.complete is False
    assert report.state == expected_state
    assert len(report.failures) == expected_failures
    if expected_failures:
        assert report.failures[0].name == "combined commit status"


def test_github_partial_http_200_workflow_listing_arms_backoff() -> None:
    from agent_worktrees.providers.github_checks import clear_workflow_lineage_cache, read_checks

    clear_workflow_lineage_cache()
    old_actions = {
        **_run(100, "10:00:00Z", "10:01:00Z", "failure", app=15368, suite=1001),
        "app": {"id": 15368, "slug": "github-actions"},
        "details_url": f"https://github.com/{REPO}/actions/runs/44100/job/100",
        "html_url": f"https://github.com/{REPO}/actions/runs/44100/job/100",
    }
    new_actions = {
        **_run(200, "10:05:00Z", "10:06:00Z", "success", app=15368, suite=1002),
        "app": {"id": 15368, "slug": "github-actions"},
        "details_url": f"https://github.com/{REPO}/actions/runs/44200/job/200",
        "html_url": f"https://github.com/{REPO}/actions/runs/44200/job/200",
    }
    actions_calls = 0

    def invoke(args: list[str]) -> subprocess.CompletedProcess[str]:
        nonlocal actions_calls
        endpoint = args[-1]
        if endpoint.endswith("/status"):
            return subprocess.CompletedProcess(args, 0, '{"statuses":[]}', "")
        if endpoint.endswith("/check-runs"):
            return subprocess.CompletedProcess(
                args, 0, json.dumps({"check_runs": [old_actions, new_actions], "total_count": 2}), "",
            )
        actions_calls += 1
        # HTTP 200 listing returns only run 44100, omitting requested run 44200.
        return subprocess.CompletedProcess(args, 0, json.dumps({
            "total_count": 1,
            "workflow_runs": [
                {"id": 44100, "workflow_id": 777, "event": "pull_request", "head_branch": "pr/update", "check_suite_id": 1001, "head_sha": HEAD},
            ],
        }), "")

    first = read_checks(REPO, HEAD, host="github.com", invoke=invoke)
    second = read_checks(REPO, HEAD, host="github.com", invoke=invoke)
    assert first.state == "failure" and second.state == "failure"
    assert first.superseded_failures == () and second.superseded_failures == ()
    assert actions_calls == 1
