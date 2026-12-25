"""Member-error diagnostics survive the native parser without exposing raw errors."""

from __future__ import annotations

import json

import pytest

from agent_worktrees.providers import github_batch as batch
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
