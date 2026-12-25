"""Compact inventory through real query, credential and transport construction."""

from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
from dataclasses import replace
import json
import subprocess
import time
from typing import Any

import pytest

from agent_worktrees.providers import github_inventory as inventory
from agent_worktrees.providers.github_inventory_query import query
from test_pr_observation_credentials import Binding, Source

Document = dict[str, Any]
Call = tuple[list[str], dict[str, Any]]


def envelope(
    numbers: Sequence[int] = (), *, total: int | None = None, after: str | None = None,
) -> Document:
    return {"data": {
        "rateLimit": {"cost": 1, "remaining": 99, "resetAt": "2099-01-01T00:00:00Z"},
        "repository": {
            "nameWithOwner": "owner/repository",
            "pullRequests": {
                "totalCount": len(numbers) if total is None else total,
                "nodes": [{"number": number, "state": "OPEN"} for number in numbers],
                "pageInfo": {
                    "hasNextPage": after is not None,
                    "endCursor": after or ("terminal" if numbers else None),
                },
            },
        },
    }}


def transport(monkeypatch: pytest.MonkeyPatch, replies: Sequence[Any]) -> list[Call]:
    calls: list[Call] = []
    responses = iter(replies)

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        value = next(responses)
        if callable(value):
            value = value()
        if isinstance(value, subprocess.CompletedProcess):
            return value
        return subprocess.CompletedProcess(argv, 0, "HTTP/1.1 200 OK\r\n\r\n" + json.dumps(value), "")

    monkeypatch.setattr(inventory, "run_cli", run)
    return calls


def test_repository_only_query_renews_credentials_and_keeps_fixed_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = transport(monkeypatch, [envelope([7, 8], total=3, after="next"), envelope([9], total=3)])
    source = Source()
    result = inventory.inventory(
        "owner/repository", credential_source=source, page_size=2, max_pulls=3,
    )
    assert result["outcome"] == "complete" and result["numbers"] == [7, 8, 9]
    assert result["pages"] == result["query_attempts"] == source.calls == 2
    assert result["credential_acquisitions"] == result["validated_primary_points"] == 2
    for index, (argv, options) in enumerate(calls):
        assert argv[:2] == ["curl", "-q"]
        for flag, value in {
            "-X": "POST", "--retry": "0", "--max-redirs": "0",
            "--proto": "=https", "--noproxy": "*",
        }.items():
            assert argv[argv.index(flag) + 1] == value
        assert "--http1.1" in argv and "https://api.github.com/graphql" in argv
        assert "env" not in options and "synthetic-" not in " ".join(argv)
        assert options["max_stdout_bytes"] == 1_048_576 and options["timeout"] <= 60
        lines = options["input_text"].splitlines()
        scheme = "Bear" + "er "
        assert json.loads(lines[0].partition(" = ")[2]) == (
            "Authorization: " + scheme + "synthetic-" + str(index + 1)
        )
        document = json.loads(json.loads(lines[1].partition(" = ")[2]))
        assert document == query("owner/repository", 2 if index == 0 else 1, None if index == 0 else "next")
        for excluded in ("organization", "checkSuite", "app {", "reviews", "body", "mutation"):
            assert excluded not in document["query"]
        assert "CREATED_AT" in document["query"] and "direction: ASC" in document["query"]
    assert "synthetic-" not in json.dumps(result)


@pytest.mark.parametrize("numbers,total,after,cap,outcome,error", [
    ([], 0, None, 2, "complete", ""),
    ([7, 8], 2, None, 2, "complete", ""),
    ([7, 8], 3, "next", 2, "partial", "pull-limit"),
    ([7], 2, "next", 2, "partial", "page-limit"),
])
def test_terminal_and_nonterminal_capacity(
    monkeypatch: pytest.MonkeyPatch, numbers: list[int], total: int, after: str | None,
    cap: int, outcome: str, error: str,
) -> None:
    calls = transport(monkeypatch, [envelope(numbers, total=total, after=after)])
    result = inventory.inventory(
        "owner/repository", credential_source=Source(), max_pages=1, max_pulls=cap,
    )
    assert (result["outcome"], result["error"], result["numbers"]) == (outcome, error, numbers)
    assert result["total_count"] == total and len(calls) == 1


@pytest.mark.parametrize("defect", [
    "foreign", "absent", "duplicate", "changed-total", "repeated-cursor",
    "wrong-state", "boolean-number", "missing-cursor", "oversize-page",
    "inconsistent-terminal", "scoped-error", "unscoped-error", "null-errors",
    "missing-quota", "wrong-cost", "stale-reset",
])
def test_invalid_later_page_keeps_only_the_accepted_prefix(
    monkeypatch: pytest.MonkeyPatch, defect: str,
) -> None:
    first = envelope([7], total=2, after="next")
    invalid = envelope([8], total=2)
    connection = invalid["data"]["repository"]["pullRequests"]
    if defect == "foreign":
        invalid["data"]["repository"]["nameWithOwner"] = "other/repository"
    elif defect == "absent":
        invalid["data"]["repository"] = None
    elif defect == "duplicate":
        connection["nodes"][0]["number"] = 7
    elif defect == "changed-total":
        connection["totalCount"] = 3
        connection["pageInfo"]["hasNextPage"] = True
    elif defect == "repeated-cursor":
        connection["pageInfo"]["endCursor"] = "next"
    elif defect == "wrong-state":
        connection["nodes"][0]["state"] = "CLOSED"
    elif defect == "boolean-number":
        connection["nodes"][0]["number"] = True
    elif defect == "missing-cursor":
        del connection["pageInfo"]["endCursor"]
    elif defect == "oversize-page":
        connection["nodes"].append({"number": 9, "state": "OPEN"})
    elif defect == "inconsistent-terminal":
        connection["pageInfo"]["hasNextPage"] = True
    elif defect in ("scoped-error", "unscoped-error"):
        invalid["errors"] = [{"type": "FORBIDDEN", "message": "private-detail"}]
        if defect == "scoped-error":
            invalid["errors"][0]["path"] = ["repository", "pullRequests", "nodes", 0]
    elif defect == "null-errors":
        invalid["errors"] = None
    elif defect == "missing-quota":
        del invalid["data"]["rateLimit"]
    elif defect == "wrong-cost":
        invalid["data"]["rateLimit"]["cost"] = 2
    else:
        invalid["data"]["rateLimit"]["resetAt"] = "2000-01-01T00:00:00Z"
    calls = transport(monkeypatch, [first, invalid])
    result = inventory.inventory("owner/repository", credential_source=Source(), page_size=1)
    assert result["outcome"] == "partial" and result["numbers"] == [7] and result["pages"] == 1
    assert result["error"] == "invalid-provider-evidence" and len(calls) == 2
    assert result["total_count"] == 2 and "private-detail" not in json.dumps(result)


@pytest.mark.parametrize("kind", ["secondary", "primary", "graphql", "redirect", "capture", "duplicate-json"])
def test_transport_loss_retains_prefix_without_retry_or_rest_fallback(
    monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    raw = {
        "secondary": "HTTP/1.1 429 Rate Limited\r\nRetry-After: 120\r\n\r\n{}",
        "primary": "HTTP/1.1 403 Forbidden\r\nX-RateLimit-Remaining: 0\r\n"
                   "X-RateLimit-Reset: 4070908800\r\n\r\n{}",
        "redirect": "HTTP/1.1 302 Found\r\nLocation: https://other.example\r\n\r\n{}",
        "capture": "x" * 1_048_577,
        "duplicate-json": 'HTTP/1.1 200 OK\r\n\r\n{"data": {}, "data": {}}',
        "graphql": 'HTTP/1.1 200 OK\r\n\r\n{"errors":[{"type":"RATE_LIMITED","message":"private-detail"}]}',
    }[kind]
    calls = transport(monkeypatch, [
        envelope([7], total=2, after="next"), subprocess.CompletedProcess([], 0, raw, ""),
    ])
    before = time.time()
    result = inventory.inventory("owner/repository", credential_source=Source())
    assert result["outcome"] == "partial" and result["numbers"] == [7] and len(calls) == 2
    if kind in ("secondary", "primary", "graphql"):
        assert result["backoff"]["resource"] == ("graphql-primary" if kind == "primary" else "shared-secondary")
        assert result["backoff"]["not_before"] >= before + 60
    else:
        assert result["backoff"] is None
    assert "private-detail" not in json.dumps(result)


@pytest.mark.parametrize("terminal", [True, False])
@pytest.mark.parametrize("evidence", ["body", "headers", "both"])
def test_exhausted_quota_accepts_current_page_but_never_sends_another(
    monkeypatch: pytest.MonkeyPatch, terminal: bool, evidence: str,
) -> None:
    value = envelope([7], total=1 if terminal else 2, after=None if terminal else "next")
    if evidence != "headers":
        value["data"]["rateLimit"]["remaining"] = 0
    headers = "" if evidence == "body" else (
        "X-RateLimit-Remaining: 0\r\nX-RateLimit-Reset: 4070908860\r\n"
    )
    raw = "HTTP/1.1 200 OK\r\n" + headers + "\r\n" + json.dumps(value)
    calls = transport(monkeypatch, [subprocess.CompletedProcess([], 0, raw, "")])
    result = inventory.inventory("owner/repository", credential_source=Source())
    assert result["numbers"] == [7] and len(calls) == 1
    assert result["outcome"] == ("complete" if terminal else "partial")
    assert result["backoff"]["resource"] == "graphql-primary"
    assert result["backoff"]["not_before"] == (4070908800 if evidence == "body" else 4070908860)
    assert result["validated_primary_points"] == 1


@pytest.mark.parametrize("defect", ["missing-quota", "invalid-quota", "malformed-json"])
def test_success_headers_retain_exhaustion_when_body_evidence_is_invalid(
    monkeypatch: pytest.MonkeyPatch, defect: str,
) -> None:
    value = envelope([8], total=2)
    if defect == "missing-quota":
        del value["data"]["rateLimit"]
    else:
        value["data"]["rateLimit"]["cost"] = 2
    raw = (
        "HTTP/1.1 200 OK\r\nX-RateLimit-Remaining: 0\r\n"
        "X-RateLimit-Reset: 4070908860\r\n\r\n"
        + ("{" if defect == "malformed-json" else json.dumps(value))
    )
    calls = transport(monkeypatch, [
        envelope([7], total=2, after="next"), subprocess.CompletedProcess([], 0, raw, ""),
    ])
    result = inventory.inventory("owner/repository", credential_source=Source())
    assert result["outcome"] == "partial" and result["numbers"] == [7] and result["pages"] == 1
    assert result["error"] == "invalid-provider-evidence" and len(calls) == 2
    assert result["backoff"] == {
        "resource": "graphql-primary", "not_before": 4070908860, "reason": "primary-exhausted",
    }
    assert result["validated_primary_points"] == 1


def test_credential_withdrawal_and_wrong_scope_never_send_or_lose_prior_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = transport(monkeypatch, [envelope([7], total=2, after="next")])
    result = inventory.inventory("owner/repository", credential_source=Source(fail_at=2))
    assert result["numbers"] == [7] and result["outcome"] == "partial"
    assert result["error"] == "credential-or-transport-unavailable"
    assert result["credential_acquisitions"] == 2 and len(calls) == 1
    result = inventory.inventory(
        "owner/repository", credential_source=Source(replace(Binding(), repository="other/project")),
    )
    assert result["outcome"] == "unavailable" and not result["numbers"] and len(calls) == 1
    assert result["error"] == "no-query-launched"

    calls = transport(monkeypatch, [subprocess.CompletedProcess([], 1, "", "")])
    result = inventory.inventory("owner/repository", credential_source=Source())
    assert len(calls) == 1
    assert result["error"] == "credential-or-transport-unavailable"


def test_invalid_page_does_not_clear_valid_exhaustion_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    value = deepcopy(envelope([7]))
    value["data"]["rateLimit"]["remaining"] = 0
    value["errors"] = [{"type": "FORBIDDEN", "path": ["repository"]}]
    calls = transport(monkeypatch, [value])
    result = inventory.inventory("owner/repository", credential_source=Source())
    assert result["outcome"] == "unavailable" and result["numbers"] == [] and len(calls) == 1
    assert result["backoff"]["resource"] == "graphql-primary"
