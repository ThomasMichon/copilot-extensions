"""Member-error diagnostics survive the native parser without exposing raw errors."""

from __future__ import annotations

import json

import pytest

from agent_worktrees.providers import github_batch as batch
from agent_worktrees.providers.observation_credentials import ObservationCredential
from test_github_snapshot_batch import candidate, connection, envelope, review, transport
from test_pr_observation_credentials import Source


@pytest.mark.parametrize(("kind", "tail", "reason"), [
    ("FORBIDDEN", ["reviews", "nodes", 0], "forbidden:reviews"),
    ("NOT_FOUND", [], "not-found:candidate"),
    ("INTERNAL", ["author", "login"], "internal:candidate"),
    ("UNPROCESSABLE", ["labels"], "unprocessable:labels"),
    ("SERVICE_UNAVAILABLE",
     ["commits", "nodes", 0, "commit", "checkSuites", "edges", 0, "node", "checkRuns"],
     "service-unavailable:checks"),
    ("MAX_NODE_LIMIT_EXCEEDED", ["commits", "nodes", 0, "commit", "statusCheckRollup"],
     "node-limit:checks"),
])
def test_scoped_categories_preserve_unavailable_and_healthy_sibling(
    monkeypatch: pytest.MonkeyPatch, kind: str, tail: list[object], reason: str,
) -> None:
    value = envelope(None, candidate(8))
    value["errors"] = [{
        "type": kind, "path": ["repository", "p0", *tail], "message": "raw-provider-detail",
    }]
    calls = transport(monkeypatch, [value])
    source = Source()
    result = batch.snapshots("owner/repository", [7, 8], credential_source=source)
    assert result["results"][0] == {
        "pr": 7, "outcome": "unavailable",
        "reason": "provider-member-error:" + reason, "snapshot": None,
    }
    assert result["results"][1]["outcome"] == "complete"
    assert result["stop_reason"] == "" and result["backoff"] is None
    assert source.calls == len(calls) == result["validated_primary_points"] == 1
    assert "raw-provider-detail" not in json.dumps(result)


@pytest.mark.parametrize("kind", ["private-kind", {"private-kind": True}, None])
def test_unknown_categories_and_extensions_never_echo_provider_content(
    monkeypatch: pytest.MonkeyPatch, kind: object,
) -> None:
    value = envelope(None)
    value["errors"] = [{
        "type": kind, "path": ["repository", "p0", {"private-path": "private-value"}],
        "message": "private-message", "extensions": {"code": "private-code"},
    }]
    calls = transport(monkeypatch, [value])
    result = batch.snapshots("owner/repository", [7], credential_source=Source())
    assert result["results"][0]["reason"] == "provider-member-error:other:other"
    assert result["results"][0]["snapshot"] is None and len(calls) == 1
    assert "private-" not in json.dumps(result)


def test_multiple_errors_and_later_page_aliases_keep_member_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending = candidate(8)
    pending["reviews"] = connection([review()], total=2, after="next")
    second = envelope(None)
    second["errors"] = [
        {"type": "FORBIDDEN", "path": ["repository", "p0", "reviews"]},
        {"type": "INTERNAL", "path": ["repository", "p0", "labels"]},
        {"type": "FORBIDDEN", "path": ["repository", "p0", "reviews"]},
    ]
    calls = transport(monkeypatch, [envelope(candidate(), pending), second])
    source = Source()
    result = batch.snapshots("owner/repository", [7, 8], credential_source=source)
    assert result["results"][0]["pr"] == 7
    assert result["results"][0]["outcome"] == "complete"
    assert result["results"][1] == {
        "pr": 8, "outcome": "unavailable",
        "reason": "provider-member-error:mixed:mixed", "snapshot": None,
    }
    assert source.calls == len(calls) == result["validated_primary_points"] == 2


@pytest.mark.parametrize("path", [
    ["repository", "p2", "reviews"], ["repository", {"p0": True}],
    ["rateLimit"], None,
])
def test_unscoped_or_invalid_alias_still_invalidates_envelope(
    monkeypatch: pytest.MonkeyPatch, path: object,
) -> None:
    value = envelope(candidate(), candidate(8))
    value["errors"] = [{"type": "FORBIDDEN", "path": path, "message": "private-detail"}]
    calls = transport(monkeypatch, [value])
    result = batch.snapshots("owner/repository", [7, 8], credential_source=Source())
    assert result["stop_reason"] == "invalid-provider-evidence" and len(calls) == 1
    assert all(row["snapshot"] is None for row in result["results"])
    assert "private-detail" not in json.dumps(result)


def test_presend_credential_failure_reports_no_query_launched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invoked: list[object] = []

    def unexpected_cli(*args: object, **kwargs: object) -> object:
        invoked.append((args, kwargs))
        raise AssertionError("curl should not be invoked when credential acquisition fails")

    def broken_source() -> ObservationCredential:
        raise RuntimeError("credential source offline")

    monkeypatch.setattr(batch, "run_cli", unexpected_cli)
    result = batch.snapshots("owner/repository", [7, 8], credential_source=broken_source)
    assert invoked == []
    assert result["stop_reason"] == "no-query-launched"
    assert result["query_attempts"] == result["credential_acquisitions"] == 1
    assert result["validated_primary_points"] == 0
    assert result["quota"] is None and result["backoff"] is None
    assert all(row["outcome"] == "unavailable" and row["snapshot"] is None for row in result["results"])


def test_inflight_transport_failure_keeps_credential_or_transport_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    calls: list[object] = []

    def failing_cli(*args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(["curl"], 28, "", "operation timed out")

    monkeypatch.setattr(batch, "run_cli", failing_cli)
    result = batch.snapshots("owner/repository", [7], credential_source=Source())
    assert len(calls) == 1
    assert result["stop_reason"] == "credential-or-transport-unavailable"
    assert result["query_attempts"] == result["credential_acquisitions"] == 1
    assert result["validated_primary_points"] == 0


def test_second_page_credential_failure_after_launch_stays_conservative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending = candidate(8)
    pending["reviews"] = connection([review()], total=2, after="next")
    calls = transport(monkeypatch, [envelope(candidate(), pending)])
    base = Source()
    count = 0

    def flaky_source() -> ObservationCredential:
        nonlocal count
        count += 1
        if count == 1:
            return base()
        raise RuntimeError("credential source offline on second page")

    result = batch.snapshots("owner/repository", [7, 8], credential_source=flaky_source)
    assert len(calls) == 1
    assert result["stop_reason"] == "credential-or-transport-unavailable"
    assert result["query_attempts"] == result["credential_acquisitions"] == 2
    assert result["validated_primary_points"] == 1
