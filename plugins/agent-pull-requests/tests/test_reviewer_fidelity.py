"""Focused tests for PR 3 reviewer fidelity: ADO policies in checks, enriched threads + --format, and status roster/lineage."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests.protocol_azure_devops import AzureDevOpsProtocolDriver
from agent_pull_requests.protocol_azure_devops_helpers import (
    combine_ado_checks_and_policy_state,
    normalize_ado_policy_evaluations,
)
from agent_pull_requests.protocol_base import ResolvedToken
from agent_pull_requests.protocol_gitea import GiteaProtocolDriver
from agent_pull_requests.protocol_github import GitHubProtocolDriver
from agent_pull_requests.repo_config import ResolvedRepoConfig
from agent_pull_requests.standalone_cli import normalize_check_rows
from agent_pull_requests.standalone_inspect import normalize_diff_rows, normalize_thread_rows


class _LoopbackServer:
    def __init__(
        self,
        handler_fn: Callable[[str, str, dict[str, str], bytes], tuple[int, dict[str, str], bytes]],
    ) -> None:
        self.calls: list[tuple[str, str, dict[str, str], bytes]] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                _ = (format, args)

            def _dispatch(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                outer.calls.append((self.command, self.path, hdrs, raw))
                status, resp_headers, body = handler_fn(self.command, self.path, hdrs, raw)
                self.send_response(status)
                for k, v in resp_headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                self._dispatch()

            def do_POST(self) -> None:
                self._dispatch()

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _json_resp(status: int, payload: Any) -> tuple[int, dict[str, str], bytes]:
    return status, {"Content-Type": "application/json"}, json.dumps(payload).encode("utf-8")


def test_ado_policy_normalization_and_state_combination() -> None:
    policy_state, rows = normalize_ado_policy_evaluations(
        [
            {
                "evaluationId": "ev-1",
                "status": "queued",
                "configuration": {
                    "id": 10, "isBlocking": True, "isEnabled": True, "isDeleted": False,
                    "type": {"displayName": "Build"},
                    "settings": {"displayName": "Static Validation"},
                },
                "context": {"buildId": 4242, "isExpired": True},
            },
            {
                "evaluationId": "ev-2",
                "status": "rejected",
                "configuration": {
                    "id": 11, "isBlocking": False, "isEnabled": True, "isDeleted": False,
                    "type": {"displayName": "Optional Gate"},
                },
                "context": None,
            },
            {
                "evaluationId": "ev-disabled",
                "status": "rejected",
                "configuration": {
                    "id": 12, "isBlocking": True, "isEnabled": False, "isDeleted": False,
                    "type": {"displayName": "Disabled"},
                },
            },
        ],
        org_base="https://dev.azure.com/demo",
        project="My Proj",
    )
    # Non-blocking rejected policy does not turn blocking rollup into failure; disabled is skipped.
    assert policy_state == "pending"
    assert len(rows) == 2
    assert rows[0]["name"] == "Build: Static Validation"
    assert rows[0]["kind"] == "ado_policy"
    assert rows[0]["is_blocking"] is True
    assert rows[0]["description"] == "expired"
    assert rows[0]["url"] == "https://dev.azure.com/demo/My%20Proj/_build/results?buildId=4242"
    assert rows[1]["is_blocking"] is False

    assert combine_ado_checks_and_policy_state("success", "failure") == "failure"
    assert combine_ado_checks_and_policy_state("success", "pending") == "pending"
    assert combine_ado_checks_and_policy_state("success", "success") == "success"
    assert combine_ado_checks_and_policy_state("", "") == ""


def test_ado_checks_policies_enriched_threads_and_status_roster_lineage() -> None:
    proj_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    src_sha = "1" * 40
    tgt_sha = "2" * 40
    mb_sha = "3" * 40

    def _handler(
        method: str, path: str, _h: dict[str, str], _raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        parsed = urlsplit(path)
        if method == "GET" and parsed.path == "/My%20Proj/_apis/git/repositories/App/pullRequests/55":
            return _json_resp(200, {
                "pullRequestId": 55,
                "title": "Fidelity PR",
                "description": "Body",
                "status": "active",
                "mergeStatus": "succeeded",
                "sourceRefName": "refs/heads/feat",
                "targetRefName": "refs/heads/main",
                "lastMergeSourceCommit": {"commitId": src_sha},
                "lastMergeTargetCommit": {"commitId": tgt_sha},
                "createdBy": {"displayName": "Author One", "uniqueName": "author@example.com"},
                "reviewers": [
                    {
                        "id": "rev-1", "displayName": "Reviewer One",
                        "uniqueName": "rev1@example.com", "vote": 5,
                        "isRequired": True, "isContainer": False, "hasDeclined": False,
                    },
                    {
                        "id": "grp-1", "displayName": "[Proj]\\Owners",
                        "uniqueName": "vstfs:///group/owners", "vote": 0,
                        "isRequired": True, "isContainer": True,
                    },
                ],
                "repository": {"name": "App", "project": {"id": proj_id, "name": "My Proj"}},
            })
        if method == "GET" and parsed.path == "/My%20Proj/_apis/git/repositories/App/pullRequests/55/iterations":
            return _json_resp(200, {"value": [{
                "id": 4,
                "sourceRefCommit": {"commitId": src_sha},
                "targetRefCommit": {"commitId": tgt_sha},
                "commonRefCommit": {"commitId": mb_sha},
            }]})
        if method == "GET" and parsed.path == "/My%20Proj/_apis/git/repositories/App/pullRequests/55/statuses":
            return _json_resp(200, {"value": [
                {"id": 1, "iterationId": 4, "state": "succeeded", "context": {"genre": "ci", "name": "unit"}},
            ]})
        if method == "GET" and parsed.path == "/My%20Proj/_apis/policy/evaluations":
            return _json_resp(200, {"value": [
                {
                    "evaluationId": "pol-1",
                    "status": "rejected",
                    "configuration": {
                        "id": 1, "isBlocking": True, "isEnabled": True, "isDeleted": False,
                        "type": {"displayName": "Build"},
                        "settings": {"displayName": "PR Validation"},
                    },
                    "context": {"buildId": 9001},
                },
                {
                    "evaluationId": "pol-2",
                    "status": "approved",
                    "configuration": {
                        "id": 2, "isBlocking": True, "isEnabled": True, "isDeleted": False,
                        "type": {"displayName": "Minimum number of reviewers"},
                    },
                },
            ]})
        if method == "GET" and parsed.path == "/My%20Proj/_apis/git/repositories/App/pullRequests/55/threads":
            return _json_resp(200, {"value": [
                {
                    "id": 101,
                    "status": "active",
                    "threadContext": {
                        "filePath": "/src/app.ts",
                        "rightFileStart": {"line": 12, "offset": 1},
                        "rightFileEnd": {"line": 15, "offset": 20},
                    },
                    "pullRequestThreadContext": {
                        "iterationContext": {"firstComparingIteration": 1, "secondComparingIteration": 4},
                    },
                    "properties": {
                        "CodeReviewThreadType": {"$type": "System.String", "$value": "VoteUpdate"},
                        "CustomFlag": True,
                    },
                    "comments": [
                        {
                            "id": 1, "parentCommentId": 0, "commentType": 1,
                            "content": "Check null guard",
                            "author": {"id": "u-1", "displayName": "Rev A", "uniqueName": "reva@example.com"},
                            "publishedDate": "2026-12-22T10:00:00Z",
                            "lastUpdatedDate": "2026-12-22T10:00:00Z",
                        },
                        {
                            "id": 2, "parentCommentId": 1, "commentType": "codeChange",
                            "content": "Applied fix",
                            "author": {"id": "u-2", "displayName": "Dev B", "uniqueName": "devb@example.com"},
                            "publishedDate": "2026-12-22T10:05:00Z",
                            "lastUpdatedDate": "2026-12-22T10:05:00Z",
                        },
                    ],
                },
                {
                    "id": 102,
                    "status": "fixed",
                    "threadContext": {
                        "filePath": "/src/old.ts",
                        "leftFileStart": {"line": 8, "offset": 1},
                        "leftFileEnd": {"line": 8, "offset": 10},
                    },
                    "comments": [
                        {"id": 1, "commentType": "text", "content": "Why delete?", "author": {"displayName": "Rev A"}},
                    ],
                },
                {
                    "id": 103,
                    "status": "active",
                    "threadContext": None,
                    "comments": [
                        {"id": 1, "commentType": 1, "content": "PR-level note", "author": {"displayName": "Rev B"}},
                    ],
                },
            ]})
        return _json_resp(404, {"message": f"unexpected {method} {path}"})

    srv = _LoopbackServer(_handler)
    try:
        cfg = ResolvedRepoConfig(
            repo="My Proj/App", protocol="azure-devops", perspective="reviewer",
            api_base=srv.base_url, source="master",
        )
        tok = ResolvedToken(value="tok", auth_kind="bearer")
        drv = AzureDevOpsProtocolDriver()

        # 1. status surfaces reviewer roster and exact iteration lineage:
        st = drv.get_status("My Proj/App", 55, config=cfg, token=tok)
        assert st["iteration_id"] == 4
        assert st["target_sha"] == tgt_sha
        assert st["merge_base_sha"] == mb_sha
        assert len(st["reviewers"]) == 2
        assert st["reviewers"][0]["unique_name"] == "rev1@example.com"
        assert st["reviewers"][0]["vote"] == 5 and st["reviewers"][0]["is_required"] is True
        assert st["reviewers"][1]["is_container"] is True

        # 2. checks merges ADO PR statuses and branch-policy evaluations into rollup and rows:
        chk = drv.get_checks("My Proj/App", 55, config=cfg, token=tok)
        assert chk["policy_evaluations_available"] is True
        assert chk["state"] == "failure"
        kinds = [c["kind"] for c in chk["checks"]]
        assert kinds == ["ado_status", "ado_policy", "ado_policy"]
        assert chk["blocking_unmet_policies"] == [{"name": "Build", "status": "rejected"}]
        norm_rows = normalize_check_rows("My Proj/App", 55, chk)
        pol_row = next(r for r in norm_rows if r["name"] == "Build: PR Validation")
        assert pol_row["is_blocking"] is True
        assert pol_row["evaluation_id"] == "pol-1"
        assert "_build/results?buildId=9001" in str(pol_row["details_url"])

        # 3. threads exposes comment_type, author_id/email, line ranges, side, iteration_id, properties, and PR scope:
        th = drv.get_threads("My Proj/App", 55, config=cfg, token=tok)["threads"]
        assert len(th) == 3
        t0, t1, t2 = th
        assert t0["scope"] == "inline" and t0["side"] == "RIGHT" and t0["iteration_id"] == 4
        assert t0["right_file_start"] == {"line": 12, "offset": 1}
        assert t0["right_file_end"] == {"line": 15, "offset": 20}
        assert t0["properties"] == {"CodeReviewThreadType": "VoteUpdate", "CustomFlag": True}
        assert t0["comments"][0]["author_id"] == "u-1" and t0["comments"][0]["author_email"] == "reva@example.com"
        assert t0["comments"][1]["comment_type"] == "code_change" and t0["comments"][1]["parent_comment_id"] == 1
        assert t1["side"] == "LEFT" and t1["line"] == 8 and t1["is_resolved"] is True
        assert t2["scope"] == "pr" and t2["kind"] == "pr_thread" and t2["path"] == ""
    finally:
        srv.close()


def test_github_and_gitea_enriched_threads_and_status_roster() -> None:
    def _gh_handler(
        _m: str, _path: str, _h: dict[str, str], raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        req = json.loads(raw.decode("utf-8"))
        q = req.get("query", "")
        if "reviewThreads(" in q:
            return _json_resp(200, {"data": {"repository": {"pullRequest": {
                "comments": {
                    "pageInfo": {"hasNextPage": True, "endCursor": "IC_CUR1"},
                    "nodes": [{"id": "IC_1", "body": "Top-level discussion", "createdAt": "2026-12-22T01:00:00Z", "updatedAt": "2026-12-22T01:00:00Z", "author": {"login": "alice"}}],
                },
                "reviews": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        {"id": "PRR_1", "state": "COMMENTED", "body": "Overview summary", "submittedAt": "2026-12-22T02:00:00Z", "author": {"login": "copilot-pull-request-reviewer"}, "commit": {"oid": "a" * 40}},
                        {"id": "PRR_2", "state": "APPROVED", "body": "", "submittedAt": "2026-12-22T03:00:00Z", "author": {"login": "bob"}, "commit": {"oid": "a" * 40}},
                    ],
                },
                "reviewThreads": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        {
                            "id": "PRRT_open", "isResolved": False, "isOutdated": False,
                            "path": "src/a.py", "line": 10, "originalLine": 10,
                            "startLine": 8, "originalStartLine": 8, "diffSide": "RIGHT",
                            "comments": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [
                                {"id": "C_1", "body": "Inline nit", "createdAt": "2026-12-22T02:01:00Z", "updatedAt": "2026-12-22T02:01:00Z", "author": {"login": "bob"}},
                            ]},
                        },
                        {
                            "id": "PRRT_res", "isResolved": True, "isOutdated": True,
                            "path": "src/b.py", "line": None, "originalLine": 4,
                            "startLine": None, "originalStartLine": None, "diffSide": "LEFT",
                            "comments": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [
                                {"id": "C_2", "body": "Done", "createdAt": "2026-12-22T02:02:00Z", "updatedAt": "2026-12-22T02:02:00Z", "author": {"login": "alice"}},
                            ]},
                        },
                    ],
                },
            }}}})
        if "comments(first: 100, after: $cursor)" in q:
            return _json_resp(200, {"data": {"repository": {"pullRequest": {
                "comments": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{"id": "IC_2", "body": "Page 2 comment", "createdAt": "2026-12-22T01:30:00Z", "updatedAt": "2026-12-22T01:30:00Z", "author": {"login": "carol"}}],
                },
            }}}})
        if "baseRefOid" in q:
            return _json_resp(200, {"data": {"repository": {"pullRequest": {
                "id": "PR_1", "number": 7, "title": "GH PR", "body": "Desc", "url": "https://github.com/octo/demo/pull/7",
                "state": "OPEN", "isDraft": False, "isCrossRepository": False, "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED",
                "headRefName": "feat", "baseRefName": "main", "headRefOid": "a" * 40, "baseRefOid": "b" * 40,
                "updatedAt": "2026-12-22T03:00:00Z", "author": {"login": "dev"}, "labels": {"nodes": []},
                "reviewRequests": {"nodes": [
                    {"requestedReviewer": {"login": "bob"}},
                    {"requestedReviewer": {"slug": "core-team", "name": "Core Team"}},
                ]},
                "latestReviews": {"nodes": [
                    {"id": "PRR_2", "state": "APPROVED", "submittedAt": "2026-12-22T03:00:00Z", "author": {"login": "bob"}, "commit": {"oid": "a" * 40}},
                ]},
            }}}})
        return _json_resp(404, {})

    gh_srv = _LoopbackServer(_gh_handler)
    try:
        gh_cfg = ResolvedRepoConfig(
            repo="octo/demo", protocol="github", perspective="reviewer",
            api_base=f"{gh_srv.base_url}/api/v3",
        )
        gh_tok = ResolvedToken(value="tok", auth_kind="bearer")
        gh = GitHubProtocolDriver()

        st = gh.get_status("octo/demo", 7, config=gh_cfg, token=gh_tok)
        assert st["target_sha"] == "b" * 40
        by_login = {r["login"]: r for r in st["reviewers"]}
        assert by_login["bob"]["state"] == "APPROVED" and by_login["bob"]["is_requested"] is True
        assert by_login["core-team"]["kind"] == "team" and by_login["core-team"]["state"] == "REQUESTED"

        th_res = gh.get_threads("octo/demo", 7, config=gh_cfg, token=gh_tok)
        assert len(th_res["threads"]) == 2
        assert th_res["threads"][0]["start_line"] == 8 and th_res["threads"][0]["side"] == "RIGHT"
        assert th_res["threads"][1]["is_resolved"] is True and th_res["threads"][1]["side"] == "LEFT"
        assert [c["id"] for c in th_res["issue_comments"]] == ["IC_1", "IC_2"]
        assert len(th_res["reviews"]) == 2
        rows = normalize_thread_rows("octo/demo", 7, th_res)
        assert [r["kind"] for r in rows] == [
            "review_thread", "review_thread", "issue_comment", "issue_comment", "review_summary", "review_summary",
        ]
    finally:
        gh_srv.close()

    # Gitea status surfaces target_sha, merge_base_sha, and reviewers:
    def _gt_handler(_m: str, path: str, _h: dict[str, str], _raw: bytes) -> tuple[int, dict[str, str], bytes]:
        if path.endswith("/pulls/2"):
            return _json_resp(200, {
                "number": 2, "title": "GT PR", "body": "", "html_url": "https://gt/org/app/pulls/2",
                "state": "open", "merged": False, "mergeable": True,
                "head": {"ref": "feat", "sha": "a" * 40},
                "base": {"ref": "main", "sha": "b" * 40},
                "merge_base": "c" * 40,
                "user": {"login": "dev"},
            })
        if "/pulls/2/reviews" in path:
            if "page=1" in path:
                return _json_resp(200, [
                    {"id": 10, "state": "APPROVED", "commit_id": "a" * 40, "submitted_at": "2026-12-22T01:00:00Z", "user": {"login": "rev1"}},
                ])
            return _json_resp(200, [])
        return _json_resp(404, {})

    gt_srv = _LoopbackServer(_gt_handler)
    try:
        gt_cfg = ResolvedRepoConfig(
            repo="org/app", protocol="gitea", perspective="reviewer", api_base=gt_srv.base_url,
        )
        gt = GiteaProtocolDriver()
        gt_st = gt.get_status("org/app", 2, config=gt_cfg, token=ResolvedToken(value="t", auth_kind="token"))
        assert gt_st["target_sha"] == "b" * 40 and gt_st["merge_base_sha"] == "c" * 40
        assert gt_st["reviewers"] == [{
            "login": "rev1", "state": "APPROVED", "commit_sha": "a" * 40,
            "submitted_at": "2026-12-22T01:00:00Z", "is_requested": False, "kind": "user",
        }]
    finally:
        gt_srv.close()


def test_cli_format_consistency_on_threads_diff_and_status_direct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    class _StubDriver:
        protocol = "github"

        def get_diff(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {
                "repo": repo, "number": number, "provider": "github", "supported": True,
                "diff": (
                    "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-1\n+2\n"
                    "diff --git a/old.py b/new.py\nrename from old.py\nrename to new.py\n"
                ),
            }

        def get_threads(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {
                "repo": repo, "number": number, "provider": "github", "supported": True,
                "threads": [{
                    "id": "T1", "kind": "review_thread", "scope": "inline",
                    "is_resolved": False, "path": "src/a.py", "line": 5, "side": "RIGHT",
                    "comments": [{"author": "rev", "body": "Looks good \U0001f389", "created_at": "2026-12-22T00:00:00Z"}],
                }],
                "issue_comments": [{"id": "IC1", "author": "dev", "body": "Ready", "created_at": "2026-12-22T00:01:00Z"}],
                "reviews": [{"id": "R1", "author": "bot", "state": "COMMENTED", "body": "No open issues", "submitted_at": "2026-12-22T00:02:00Z"}],
                "threads_truncated": True,
            }

    state_root = tmp_path / "apr-fmt"
    state_root.mkdir()
    monkeypatch.setenv("AGENT_PULL_REQUESTS_STATE_DIR", str(state_root))
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(tmp_path / "wt-fmt"))
    monkeypatch.setattr("agent_pull_requests.standalone_cli.get_protocol_driver", lambda _p: _StubDriver())
    monkeypatch.setattr("agent_pull_requests.standalone_inspect.enroll_for_read", lambda *a, **kw: None)
    monkeypatch.setattr("agent_pull_requests.standalone_inspect.enroll_for_review_lifecycle", lambda *a, **kw: None)

    # 1. diff --format jsonl extracts changed file rows from unified diff:
    assert cli.main(["diff", "--repo", "octo/demo", "--number", "3", "--format", "jsonl"]) == 0
    diff_lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert [(r["path"], r["change_type"], r["original_path"]) for r in diff_lines] == [
        ("src/a.py", "edit", ""),
        ("new.py", "rename", "old.py"),
    ]
    assert len(normalize_diff_rows("octo/demo", 3, {
        "changed_files": [{"path": "/x.py", "change_type": "edit"}],
        "omitted_files": [{"path": "/x.py", "reason": "file_too_large"}],
        "truncated": False,
    })) == 1

    # 2. threads --format jsonl & --format table emit unified discussion rows and warn on truncation in table mode:
    assert cli.main(["threads", "--repo", "octo/demo", "--number", "3", "--format", "jsonl"]) == 0
    th_lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert [r["kind"] for r in th_lines] == ["review_thread", "issue_comment", "review_summary"]

    assert cli.main(["threads", "--repo", "octo/demo", "--number", "3", "--format", "table"]) == 0
    cap = capsys.readouterr()
    assert "T1" in cap.out and "IC1" in cap.out and "R1" in cap.out
    assert "warning: discussion list" in cap.err

    # 3. --format with --worktrees-command refuses cleanly (exit 2) on both diff and threads:
    assert cli.main([
        "threads", "--repo", "octo/demo", "--number", "3",
        "--format", "jsonl", "--worktrees-command", "agent-worktrees",
    ]) == 2
    assert "--format" in json.loads(capsys.readouterr().out)["error"]

    assert cli.main([
        "diff", "--repo", "octo/demo", "--number", "3",
        "--format", "table", "--worktrees-command", "agent-worktrees",
    ]) == 2
    assert "--format" in capsys.readouterr().err

    # 4. status --direct with --worktrees-command refuses cleanly (exit 2):
    assert cli.main([
        "status", "--repo", "octo/demo", "--number", "3",
        "--direct", "--worktrees-command", "agent-worktrees", "--json",
    ]) == 2
    assert "--direct" in json.loads(capsys.readouterr().out)["error"]


def test_review_round1_fixes_github_reviewer_pagination_team_key_and_truncation_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Regression coverage for Copilot Round 1 review findings on PR #17150."""
    # 1. Paginated latestReviews & reviewRequests + team slug colliding with user login survive distinctly.
    def _gh_handler(_m: str, _path: str, _h: dict[str, str], raw: bytes) -> tuple[int, dict[str, str], bytes]:
        req = json.loads(raw.decode("utf-8"))
        q = req.get("query", "")
        if "latestReviews(first: 100, after: $cursor)" in q:
            return _json_resp(200, {"data": {"repository": {"pullRequest": {
                "latestReviews": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{"id": "R2", "state": "CHANGES_REQUESTED", "submittedAt": "2026-12-22T04:00:00Z", "author": {"login": "dana"}, "commit": {"oid": "a" * 40}}],
                },
            }}}})
        if "reviewRequests(first: 100, after: $cursor)" in q:
            return _json_resp(200, {"data": {"repository": {"pullRequest": {
                "reviewRequests": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{"requestedReviewer": {"login": "erin"}}],
                },
            }}}})
        return _json_resp(200, {"data": {"repository": {"pullRequest": {
            "id": "PR_9", "number": 9, "title": "Paginated", "body": "", "url": "https://github.com/octo/demo/pull/9",
            "state": "OPEN", "isDraft": False, "isCrossRepository": False, "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN", "reviewDecision": "CHANGES_REQUESTED",
            "headRefName": "feat", "baseRefName": "main", "headRefOid": "a" * 40, "baseRefOid": "b" * 40,
            "updatedAt": "2026-12-22T04:00:00Z", "author": {"login": "dev"}, "labels": {"nodes": []},
            "reviewRequests": {
                "pageInfo": {"hasNextPage": True, "endCursor": "REQ_C1"},
                "nodes": [{"requestedReviewer": {"slug": "core", "name": "Core Team"}}],
            },
            "latestReviews": {
                "pageInfo": {"hasNextPage": True, "endCursor": "REV_C1"},
                "nodes": [{"id": "R1", "state": "APPROVED", "submittedAt": "2026-12-22T03:00:00Z", "author": {"login": "core"}, "commit": {"oid": "a" * 40}}],
            },
        }}}})

    srv = _LoopbackServer(_gh_handler)
    try:
        cfg = ResolvedRepoConfig(
            repo="octo/demo", protocol="github", perspective="reviewer",
            api_base=f"{srv.base_url}/api/v3",
        )
        st = GitHubProtocolDriver().get_status(
            "octo/demo", 9, config=cfg, token=ResolvedToken(value="tok", auth_kind="bearer"),
        )
        assert st["reviewers_truncated"] is False
        by_key = {(r["kind"], r["login"]): r for r in st["reviewers"]}
        assert ("user", "core") in by_key and by_key[("user", "core")]["state"] == "APPROVED"
        assert by_key[("user", "core")]["is_requested"] is False
        assert ("team", "core") in by_key and by_key[("team", "core")]["state"] == "REQUESTED"
        assert ("user", "dana") in by_key and ("user", "erin") in by_key
    finally:
        srv.close()

    # 2. status --threads --json preserves truncation flags AND threads --format jsonl warns on stderr.
    class _TruncDriver:
        protocol = "github"

        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {
                "repo": repo, "number": number, "title": "T", "state": "OPEN",
                "headRefOid": "a" * 40, "provider": "github", "transport": "direct-github",
            }

        def get_threads(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {
                "repo": repo, "number": number, "provider": "github", "supported": True,
                "threads": [{"id": "T1", "is_resolved": False, "path": "a.py", "line": 1, "comments": [{"author": "a", "body": "b"}]}],
                "issue_comments": [{"id": "IC1", "author": "a", "body": "hi"}],
                "reviews": [],
                "threads_truncated": True,
                "issue_comments_truncated": True,
                "reviews_truncated": False,
            }

    state_root = tmp_path / "apr-r1"
    state_root.mkdir()
    monkeypatch.setenv("AGENT_PULL_REQUESTS_STATE_DIR", str(state_root))
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(tmp_path / "wt-r1"))
    monkeypatch.setattr("agent_pull_requests.standalone_cli.get_protocol_driver", lambda _p: _TruncDriver())
    monkeypatch.setattr("agent_pull_requests.standalone_cli.enroll_for_read", lambda *a, **kw: None)
    monkeypatch.setattr("agent_pull_requests.standalone_cli.observe_snapshot", lambda *a, **kw: None)
    monkeypatch.setattr("agent_pull_requests.standalone_inspect.enroll_for_review_lifecycle", lambda *a, **kw: None)

    assert cli.main(["status", "--repo", "octo/demo", "--number", "9", "--threads", "--json"]) == 0
    sout = json.loads(capsys.readouterr().out)
    assert sout["threads_truncated"] is True
    assert sout["issue_comments_truncated"] is True
    assert sout["reviews_truncated"] is False

    assert cli.main(["threads", "--repo", "octo/demo", "--number", "9", "--format", "jsonl"]) == 0
    cap = capsys.readouterr()
    assert len(cap.out.strip().splitlines()) == 2
    assert "warning: discussion list" in cap.err


def test_review_round2_fixes_ado_lineage_target_precedence_and_gh_missing_cursor_truncation() -> None:
    """Regression coverage for Copilot Round 2 review findings on PR #17150."""
    pr_target = "1" * 40
    iter_target = "2" * 40
    src_sha = "3" * 40
    mb_sha = "4" * 40

    def _ado_h(_m: str, path: str, _h: dict[str, str], _raw: bytes) -> tuple[int, dict[str, str], bytes]:
        if "/iterations?" in path:
            return _json_resp(200, {"value": [{
                "id": 5,
                "sourceRefCommit": {"commitId": src_sha},
                "targetRefCommit": {"commitId": iter_target},
                "commonRefCommit": {"commitId": mb_sha},
            }]})
        if "/pullRequests/12?" in path:
            return _json_resp(200, {
                "pullRequestId": 12, "title": "T", "status": "active",
                "lastMergeSourceCommit": {"commitId": src_sha},
                "lastMergeTargetCommit": {"commitId": pr_target},
                "repository": {"name": "App", "project": {"name": "Proj"}},
            })
        return _json_resp(404, {})

    ado_srv = _LoopbackServer(_ado_h)
    try:
        cfg = ResolvedRepoConfig(
            repo="Proj/App", protocol="azure-devops", perspective="reviewer",
            api_base=ado_srv.base_url, source="master",
        )
        st = AzureDevOpsProtocolDriver().get_status(
            "Proj/App", 12, config=cfg, token=ResolvedToken(value="t", auth_kind="bearer"),
        )
        assert st["iteration_id"] == 5
        assert st["target_sha"] == iter_target
        assert st["merge_base_sha"] == mb_sha
    finally:
        ado_srv.close()

    def _gh_h(_m: str, _p: str, _h: dict[str, str], _raw: bytes) -> tuple[int, dict[str, str], bytes]:
        return _json_resp(200, {"data": {"repository": {"pullRequest": {
            "id": "PR_1", "number": 1, "title": "T", "body": "", "url": "https://github.com/o/r/pull/1",
            "state": "OPEN", "isDraft": False, "isCrossRepository": False, "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN", "reviewDecision": "",
            "headRefName": "f", "baseRefName": "m", "headRefOid": src_sha, "baseRefOid": iter_target,
            "updatedAt": "2026-12-22T00:00:00Z", "author": {"login": "dev"}, "labels": {"nodes": []},
            "reviewRequests": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
            "latestReviews": {"pageInfo": {"hasNextPage": True, "endCursor": None}, "nodes": []},
        }}}})

    gh_srv = _LoopbackServer(_gh_h)
    try:
        gcfg = ResolvedRepoConfig(
            repo="o/r", protocol="github", perspective="reviewer", api_base=f"{gh_srv.base_url}/api/v3",
        )
        gst = GitHubProtocolDriver().get_status(
            "o/r", 1, config=gcfg, token=ResolvedToken(value="t", auth_kind="bearer"),
        )
        assert gst["reviewers_truncated"] is True
    finally:
        gh_srv.close()


