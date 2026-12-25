"""Azure DevOps CommentType handling: unknown=0, text=1, codeChange=2, system=3."""

import json
import subprocess
from typing import Any

import pytest

from agent_worktrees.pr_ado_remediation import RemediationError
from agent_worktrees.providers import azure_devops as azure
from agent_worktrees.providers.azure_remediation import thread_fingerprint

AT = "2026-10-18T01:00:00.1234567Z"


def _comment(author: str, content: str, comment_type: object) -> dict[str, Any]:
    return {"author": {"displayName": author}, "content": content, "commentType": comment_type}


def test_thread_listing_drops_numeric_and_named_system_comments(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"value": [
        {"id": 1, "status": "active", "comments": [
            _comment("Rev", "fix", "text"), _comment("sys", "voted", "system")]},
        {"id": 2, "status": "active", "comments": [_comment("sys", "x", "system")]},
        {"id": 4, "status": "active", "comments": [_comment("sys", "y", 3)]},
        {"id": 3, "status": "fixed", "comments": [_comment("R", "done", "text")]},
    ]}

    def run_cli(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=json.dumps(payload) + "\n200", stderr="")

    monkeypatch.setattr(azure, "run_cli", run_cli)
    result = azure.AzureDevOpsProvider().get_comment_threads(
        "proj/repo", 5, api_base="https://dev.azure.com/org", token="pat")
    assert [row.id for row in result.threads] == [1, 3]
    assert [row.id for row in result.active] == [1]
    assert result.threads[0].comments[0].content == "fix"


def _thread() -> dict[str, Any]:
    first = {"id": 3, "parentCommentId": 0, "author": {"id": "reviewer"}, "commentType": 1,
             "publishedDate": AT, "lastUpdatedDate": AT, "content": "Please clarify the boundary."}
    return {
        "id": 7, "status": "active", "lastUpdatedDate": AT,
        "pullRequestThreadContext": {"iterationContext": {
            "firstComparingIteration": 1, "secondComparingIteration": 2}},
        "comments": [first, {**first, "id": 4, "author": {"id": "bot"}}],
    }


@pytest.mark.parametrize(("kind", "valid"), [
    ("absent", True), (0, True), ("unknown", True), (3, True),
    ("bogus", False), (4, False), (True, False),
])
def test_thread_fingerprint_accepts_every_native_comment_type(kind: object, valid: bool) -> None:
    row = _thread()
    if kind == "absent":
        del row["comments"][1]["commentType"]
    else:
        row["comments"][1]["commentType"] = kind
    if valid:
        assert thread_fingerprint(row)
    else:
        with pytest.raises(RemediationError, match="Comment identity"):
            thread_fingerprint(row)
