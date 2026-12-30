"""Regression tests for HTTP 204 ADO build timelines and queue/template validation errors."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from email.message import Message
from io import BytesIO
import json
import time
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from agent_worktrees.pr_observation import Policy, fingerprint
from agent_worktrees.pr_observation_events import cursor_for, events_since
from agent_worktrees.providers import azure_observation as ado
from agent_worktrees.providers.azure_devops import AzureDevOpsProvider
from agent_worktrees.providers.azure_observation_reads import AdoReader
from agent_worktrees.providers.observation_credentials import (
    CredentialSource,
    ObservationCredentialError,
)


HEAD, MERGE = "a" * 40, "b" * 40
POSTED = "2026-01-01T10:00:00Z"
APPROVED = "2026-01-01T10:01:00Z"
API_BASE = "https://dev.azure.com/example"


class _FakeResponse:
    def __init__(
        self,
        status: int,
        body: bytes = b"",
        headers: dict[str, str] | list[tuple[str, str]] | None = None,
    ) -> None:
        self.status = status
        self._buf = BytesIO(body)
        msg = Message()
        items = headers.items() if isinstance(headers, dict) else (headers or ())
        for key, value in items:
            msg.add_header(key, value)
        self.headers = msg

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _json_response(payload: dict[str, Any], *, status: int = 200) -> _FakeResponse:
    return _FakeResponse(status, json.dumps(payload).encode("utf-8"))


def _build_policy_eval(policy_id: int, build_id: int, *, name: str = "Required Build") -> dict[str, Any]:
    return {
        "evaluationId": f"eval-{policy_id}",
        "status": "rejected",
        "startedDate": APPROVED,
        "context": {
            "lastMergeSourceCommitId": HEAD,
            "buildId": build_id,
            "isExpired": False,
        },
        "configuration": {
            "id": policy_id,
            "isEnabled": True,
            "isBlocking": True,
            "type": {"displayName": "Build", "id": ado.BUILD_POLICY},
            "settings": {"displayName": name},
        },
    }


class _ScriptedOpener:
    def __init__(
        self,
        evaluations: list[dict[str, Any]],
        builds: dict[int, Any],
        timelines: dict[int, Any],
    ) -> None:
        self.evaluations = evaluations
        self.builds = builds
        self.timelines = timelines
        self.urls: list[str] = []

    def open(self, request: Request, timeout: float = 20) -> _FakeResponse:
        del timeout
        url = request.full_url
        self.urls.append(url)
        if "/pullRequests/7?api-version=7.1" in url:
            return _json_response({
                "status": "active",
                "mergeStatus": "rejectedByPolicy",
                "title": "Example PR",
                "createdBy": {"id": "author"},
                "lastMergeSourceCommit": {"commitId": HEAD},
                "lastMergeTargetCommit": {"commitId": "0" * 40},
                "lastMergeCommit": {"commitId": MERGE},
                "targetRefName": "refs/heads/main",
                "repository": {
                    "id": "repo-id",
                    "name": "repository",
                    "project": {"id": "proj-id", "name": "Project"},
                },
                "reviewers": [{
                    "id": "reviewer",
                    "displayName": "reviewer",
                    "vote": 10,
                    "isRequired": False,
                    "isContainer": False,
                    "votedFor": [],
                }],
            })
        if "/iterations?api-version=7.1" in url:
            return _json_response({
                "count": 1,
                "value": [{
                    "id": 1,
                    "reason": "push",
                    "sourceRefCommit": {"commitId": HEAD},
                    "createdDate": POSTED,
                    "push": {"date": POSTED},
                }],
            })
        if "/threads?api-version=7.1" in url:
            return _json_response({
                "count": 1,
                "value": [{
                    "id": 1,
                    "publishedDate": APPROVED,
                    "comments": [{"commentType": "system"}],
                    "properties": {
                        "CodeReviewThreadType": {"$value": "VoteUpdate"},
                        "CodeReviewVotedByTfId": {"$value": "reviewer"},
                        "CodeReviewVoteResult": {"$value": "10"},
                    },
                }],
            })
        if "/statuses?api-version=7.1" in url:
            return _json_response({"count": 0, "value": []})
        if "/git/policy/configurations?" in url:
            configs = [row["configuration"] for row in self.evaluations]
            return _json_response({"count": len(configs), "value": configs})
        if "/policy/evaluations?" in url:
            return _json_response({"count": len(self.evaluations), "value": self.evaluations})
        if "/_apis/build/builds/" in url:
            tail = url.split("/_apis/build/builds/", 1)[1].split("?", 1)[0]
            parts = tail.split("/")
            build_id = int(parts[0])
            target = self.timelines[build_id] if len(parts) > 1 and parts[1] == "timeline" else self.builds[build_id]
            if isinstance(target, Exception):
                raise target
            if isinstance(target, _FakeResponse):
                return target
            return _json_response(target)
        raise AssertionError(f"unexpected URL: {url}")


def _snapshot_with_opener(
    opener: _ScriptedOpener,
    *,
    credential_source: CredentialSource | None = None,
) -> Any:
    def make_reader(
        provider: Any, repo: str, number: int, api_base: str, token: str | None, **kwargs: Any,
    ) -> AdoReader:
        return AdoReader(
            provider, repo, number, api_base, token, opener=opener, **kwargs,
        )

    return ado.get_snapshot(
        AzureDevOpsProvider(),
        "Project/repository",
        7,
        api_base=API_BASE,
        token=None if credential_source is not None else "synthetic-pat",
        reader_factory=make_reader,
        credential_source=credential_source,
    )


def test_http_204_absent_timeline_retains_evidence_surfaces_validation_errors_and_keeps_gate_blocked() -> None:
    evals = [
        _build_policy_eval(1, 101, name="Build A"),
        _build_policy_eval(2, 102, name="Build B"),
        _build_policy_eval(3, 103, name="Build C"),
        _build_policy_eval(4, 104, name="Build D"),
    ]
    builds: dict[int, Any] = {
        101: {
            "id": 101,
            "status": "completed",
            "result": "failed",
            "sourceVersion": MERGE,
            "validationResults": [
                {"result": "warning", "message": "Non-fatal template warning"},
                {"result": "error", "message": "Template parameter 'mode' is invalid."},
                {"result": 2, "message": "Required template input missing."},
                {"result": "error", "message": "Template parameter 'mode' is invalid."},
                {"result": "error", "message": "   "},
                "malformed-entry",
            ],
        },
        102: {
            "id": 102, "status": "completed", "result": "failed", "sourceVersion": MERGE,
            "validationResults": [{"result": "error", "message": "Pipeline YAML parse failed."}],
        },
        103: {
            "id": 103, "status": "completed", "result": "failed", "sourceVersion": MERGE,
            "validationResults": [],
        },
        104: {
            "id": 104, "status": "completed", "result": "failed", "sourceVersion": MERGE,
        },
    }
    timelines: dict[int, Any] = {
        bid: _FakeResponse(204, b"", {"Content-Length": "0"}) for bid in (101, 102, 103, 104)
    }

    snap = _snapshot_with_opener(_ScriptedOpener(evals, builds, timelines))
    obs = snap.observation
    assert obs is not None
    report = obs.to_dict()

    assert obs.complete is True
    assert obs.errors == ()
    assert report["unknown"] == []
    assert snap.checks_state == "failure"
    assert snap.checks_complete is True
    assert report["all_required_satisfied"] is False
    assert report["ready_for_human"] is False
    assert set(report["agent_actionable"]) == {"policy:1", "policy:2", "policy:3", "policy:4"}

    by_id = {p.id: p for p in obs.policies}
    assert by_id["1"].failed_tasks == ()
    assert by_id["1"].diagnostics_status == "timeline_unavailable"
    assert "build 101" in by_id["1"].diagnostics_detail
    assert "build/builds/101/timeline" in by_id["1"].diagnostics_detail
    assert "204" in by_id["1"].diagnostics_detail
    assert by_id["1"].validation_errors == (
        "Template parameter 'mode' is invalid.",
        "Required template input missing.",
    )
    assert by_id["2"].validation_errors == ("Pipeline YAML parse failed.",)
    assert by_id["3"].validation_errors == ()
    assert "no validation error details returned" in by_id["3"].diagnostics_detail
    assert by_id["4"].validation_errors == ()
    assert "no validation error details returned" in by_id["4"].diagnostics_detail


@pytest.mark.parametrize(("body", "headers"), [
    (b"", [("Content-Length", "4")]),
    (b"", [("Content-Length", "not-a-number")]),
    (b"", [("Content-Length", "\u00b2")]),
    (b"", [("Content-Length", "0"), ("Content-Length", "4")]),
    (b"", [("Transfer-Encoding", "")]),
    (b"", [("Transfer-Encoding", "chunked")]),
    (b"", [("Transfer-Encoding", ""), ("Transfer-Encoding", "chunked")]),
    (b"", [("x-ms-continuationtoken", "next-page")]),
    (b"", [("x-ms-continuationtoken", ""), ("x-ms-continuationtoken", "next-page")]),
    (b" ", []),
    (b"{}", []),
])
def test_malformed_http_204_timeline_response_is_rejected_with_build_and_endpoint(
    body: bytes,
    headers: list[tuple[str, str]],
) -> None:
    evals = [_build_policy_eval(1, 205)]
    builds = {205: {"id": 205, "sourceVersion": MERGE}}
    timelines = {205: _FakeResponse(204, body, headers)}

    snap = _snapshot_with_opener(_ScriptedOpener(evals, builds, timelines))
    obs = snap.observation
    assert obs is not None
    assert obs.complete is False
    assert "read_evidence" in obs.to_dict()["unknown"]
    assert len(obs.errors) == 1
    assert "build 205" in obs.errors[0]
    assert "build/builds/205/timeline" in obs.errors[0]
    assert obs.policies[0].diagnostics_status == "error"


def test_http_204_on_build_metadata_endpoint_remains_an_error_naming_build_endpoint() -> None:
    evals = [_build_policy_eval(1, 309)]
    builds = {309: _FakeResponse(204, b"")}
    timelines: dict[int, Any] = {}

    snap = _snapshot_with_opener(_ScriptedOpener(evals, builds, timelines))
    obs = snap.observation
    assert obs is not None
    assert obs.complete is False
    assert "read_evidence" in obs.to_dict()["unknown"]
    assert len(obs.errors) == 1
    assert "build 309" in obs.errors[0]
    assert "endpoint build/builds/309)" in obs.errors[0]
    assert "HTTP 204" in obs.errors[0]
    assert obs.policies[0].diagnostics_status == "error"


@pytest.mark.parametrize("timeline_payload", [
    {"records": [None]},
    {"records": [{"type": "Task", "result": "failed", "name": "Build", "issues": "not-a-list"}]},
    {"records": [{"type": "Task", "result": "failed", "name": "Build", "log": "not-a-dict"}]},
    {"records": [{"type": "Task", "result": "failed", "name": "Build", "issues": ["bad"]}]},
    {
        "records": [
            *[{"type": "Task", "result": "failed", "name": f"Task {i}"} for i in range(5)],
            {"type": "Task", "result": "failed", "name": "Task 6", "issues": "not-a-list"},
        ],
    },
])
def test_malformed_timeline_records_become_scoped_errors_retaining_validation_errors(
    timeline_payload: dict[str, Any],
) -> None:
    evals = [_build_policy_eval(1, 412)]
    builds = {
        412: {
            "id": 412,
            "sourceVersion": MERGE,
            "validationResults": [{"result": "error", "message": "Validation failed early."}],
        },
    }
    timelines = {412: timeline_payload}

    snap = _snapshot_with_opener(_ScriptedOpener(evals, builds, timelines))
    obs = snap.observation
    assert obs is not None
    assert obs.complete is False
    assert "read_evidence" in obs.to_dict()["unknown"]
    assert "build 412" in obs.errors[0]
    assert "build/builds/412/timeline" in obs.errors[0]
    assert obs.policies[0].validation_errors == ("Validation failed early.",)
    assert obs.policies[0].diagnostics_status == "error"


def test_null_issues_and_log_on_failed_task_record_are_accepted_cleanly() -> None:
    evals = [_build_policy_eval(1, 413)]
    builds = {413: {"id": 413, "sourceVersion": MERGE}}
    timelines = {
        413: {
            "records": [{
                "type": "Task", "result": "failed", "name": "Compile",
                "log": None, "issues": None,
            }],
        },
    }
    snap = _snapshot_with_opener(_ScriptedOpener(evals, builds, timelines))
    obs = snap.observation
    assert obs is not None
    assert obs.complete is True
    assert obs.policies[0].diagnostics_status == "available"
    assert obs.policies[0].failed_tasks == ({"task": "Compile", "log": "", "errors": []},)


def test_timeline_auth_failure_preserves_renewable_credential_error_and_explicit_pat_error() -> None:
    evals = [_build_policy_eval(1, 515)]
    builds = {515: {"id": 515, "sourceVersion": MERGE}}
    url = f"{API_BASE}/Project/_apis/build/builds/515/timeline?api-version=7.1"
    timelines = {515: HTTPError(url, 401, "Unauthorized", Message(), BytesIO(b""))}

    snap = _snapshot_with_opener(_ScriptedOpener(evals, builds, timelines))
    obs = snap.observation
    assert obs is not None
    assert obs.complete is False
    assert "build 515" in obs.errors[0]
    assert "build/builds/515/timeline" in obs.errors[0]
    assert "HTTP 401" in obs.errors[0]

    @dataclass(frozen=True)
    class _FakeForge:
        provider: str = "azure-devops"
        api_base: str = API_BASE
        repository: str = "Project/repository"
        permission: str = "observe"
        authentication: str = "bearer"

    @dataclass(frozen=True)
    class _FakeCredential:
        token: str = "synthetic-token"
        expires_at: float = time.time() + 3600.0
        forge: _FakeForge = _FakeForge()

    with pytest.raises(ObservationCredentialError, match="authorization lost"):
        _snapshot_with_opener(
            _ScriptedOpener(evals, builds, timelines),
            credential_source=_FakeCredential,
        )


def test_legacy_policy_fingerprint_remains_stable_when_new_diagnostic_fields_are_empty() -> None:
    evals = [{
        "evaluationId": "eval-1",
        "status": "approved",
        "startedDate": APPROVED,
        "context": {"lastMergeSourceCommitId": HEAD},
        "configuration": {
            "id": 1,
            "isEnabled": True,
            "isBlocking": True,
            "type": {"displayName": "Build", "id": ado.BUILD_POLICY},
            "settings": {"displayName": "Build"},
        },
    }]
    snap = _snapshot_with_opener(_ScriptedOpener(evals, {}, {}))
    obs = snap.observation
    assert obs is not None
    policy_obj: Policy = obs.policies[0]
    legacy_row = asdict(policy_obj)
    for key in ("diagnostics_status", "diagnostics_detail", "validation_errors"):
        legacy_row.pop(key, None)

    assert obs.to_dict()["fingerprints"]["policies"] == fingerprint([legacy_row])
    cur = cursor_for(obs)
    assert events_since(cur, obs, {"policies_changed"}) == []
