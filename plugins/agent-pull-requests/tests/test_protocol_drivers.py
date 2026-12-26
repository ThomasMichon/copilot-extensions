"""End-to-end tests for standalone in-process GitHub, Gitea, and Azure DevOps drivers."""

from __future__ import annotations

import base64
import json
import os
import shlex
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests.master_cli import wrap_daemon_bound_fetch
from agent_pull_requests.protocol_azure_devops import AzureDevOpsProtocolDriver
from agent_pull_requests.protocol_base import (
    MAX_TOKEN_COMMAND_STDOUT_BYTES,
    ProtocolError,
    ResolvedToken,
    basic_pat_auth_header,
    bearer_auth_header,
    gitea_token_auth_header,
    http_json_request,
    resolve_driver_token,
    resolve_github_account,
    validate_endpoint_url,
)
from agent_pull_requests.protocol_drivers import (
    get_protocol_driver,
    standalone_bound_fetch,
    standalone_supports_binding,
)
from agent_pull_requests.protocol_gitea import GiteaProtocolDriver
from agent_pull_requests.protocol_github import GitHubProtocolDriver, github_endpoints
from agent_pull_requests.repo_config import ResolvedRepoConfig
from agent_pull_requests.watch_contract import PRSnapshot
from agent_pull_requests.watch_daemon import WatchDaemon


class _LoopbackServer:
    """Minimal loopback HTTP server capturing requests and serving scripted responses."""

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

            def do_PUT(self) -> None:
                self._dispatch()

            def do_PATCH(self) -> None:
                self._dispatch()

            def do_DELETE(self) -> None:
                self._dispatch()

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _json_resp(status: int, payload: Any) -> tuple[int, dict[str, str], bytes]:
    return status, {"Content-Type": "application/json"}, json.dumps(payload).encode("utf-8")


def test_auth_header_construction_preserves_unmasked_scheme_and_secret() -> None:
    sample = "tok_test_value_12345"
    b = bearer_auth_header(sample)
    assert b.startswith("Bear" + "er ")
    assert b.endswith(sample)
    assert "*" not in b

    g = gitea_token_auth_header(sample)
    assert g.startswith("to" + "ken ")
    assert g.endswith(sample)
    assert "*" not in g

    p = basic_pat_auth_header(sample)
    assert p.startswith("Bas" + "ic ")
    decoded = base64.b64decode(p.split(" ", 1)[1]).decode("utf-8")
    assert decoded == f":{sample}"
    assert "*" not in p


def test_url_validation_and_redirect_refusal() -> None:
    assert validate_endpoint_url("https://api.github.com/graphql").startswith("https://")
    assert validate_endpoint_url("http://127.0.0.1:9999/test").startswith("http://127.0.0.1")
    with pytest.raises(ProtocolError, match="non-HTTPS"):
        validate_endpoint_url("http://example.com/api")
    with pytest.raises(ProtocolError, match="embedded credentials"):
        validate_endpoint_url("https://user:pass@example.com/api")

    def _redirect(
        _m: str, _p: str, _h: dict[str, str], _b: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        return 302, {"Location": "https://other.example.test/steal"}, b""

    srv = _LoopbackServer(_redirect)
    try:
        with pytest.raises(ProtocolError, match="redirect"):
            http_json_request("GET", f"{srv.base_url}/api")
    finally:
        srv.close()


def test_github_endpoints_and_standalone_driver_end_to_end() -> None:
    assert github_endpoints("") == ("https://api.github.com", "https://api.github.com/graphql")
    assert github_endpoints("https://ghe.example.test") == (
        "https://ghe.example.test/api/v3",
        "https://ghe.example.test/api/graphql",
    )
    assert github_endpoints("https://ghe.example.test/api/v3") == (
        "https://ghe.example.test/api/v3",
        "https://ghe.example.test/api/graphql",
    )
    assert github_endpoints("https://acme.ghe.com") == (
        "https://api.acme.ghe.com",
        "https://api.acme.ghe.com/graphql",
    )

    def _handler(
        method: str, path: str, headers: dict[str, str], raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        assert headers.get("authorization") == bearer_auth_header("gh-secret-1")
        if method == "POST" and path == "/api/graphql":
            req = json.loads(raw.decode("utf-8"))
            query = req["query"]
            if "statusCheckRollup" in query and "contexts(" in query:
                return _json_resp(200, {"data": {"repository": {"pullRequest": {
                    "headRefOid": "sha111",
                    "commits": {"nodes": [{"commit": {"statusCheckRollup": {
                        "state": "SUCCESS",
                        "contexts": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": "https://ci.test/1"}],
                        },
                    }}}]},
                }}}})
            if "statusCheckRollup" in query:
                return _json_resp(200, {"data": {"repository": {"pullRequest": {
                    "state": "OPEN", "merged": False, "mergeable": "MERGEABLE",
                    "reviewDecision": "APPROVED", "headRefOid": "sha111",
                    "updatedAt": "2026-12-16T10:00:00Z",
                    "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
                }}}})
            if "reviewThreads" in query:
                return _json_resp(200, {"data": {"repository": {"pullRequest": {
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [{
                            "id": "PRRT_1", "isResolved": False, "isOutdated": False,
                            "path": "a.py", "line": 12,
                            "comments": {"nodes": [{"id": "C1", "body": "fix", "createdAt": "t1", "updatedAt": "t1", "author": {"login": "rev"}}]},
                        }],
                    },
                }}}})
            if "pullRequests(" in query:
                return _json_resp(200, {"data": {"repository": {"pullRequests": {"nodes": [{
                    "number": 9, "title": "Feat", "url": "https://ghe/o/r/pull/9",
                    "state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE",
                    "reviewDecision": "APPROVED", "headRefName": "feat", "baseRefName": "main",
                    "headRefOid": "sha111", "updatedAt": "2026-12-16T10:00:00Z",
                    "author": {"login": "dev"},
                }]}}}})
            if "enablePullRequestAutoMerge" in query:
                return _json_resp(200, {"data": {"enablePullRequestAutoMerge": {"pullRequest": {"number": 9}}}})
            if "markPullRequestReadyForReview" in query:
                return _json_resp(200, {"data": {"markPullRequestReadyForReview": {"pullRequest": {"number": 9, "isDraft": False}}}})
            if "PullRequestReviewThread" in query and "nameWithOwner" in query:
                tid = req.get("variables", {}).get("threadId", "")
                if tid == "PRRT_FOREIGN":
                    return _json_resp(200, {"data": {"node": {
                        "id": "PRRT_FOREIGN",
                        "pullRequest": {"number": 999, "repository": {"nameWithOwner": "other/repo"}},
                    }}})
                return _json_resp(200, {"data": {"node": {
                    "id": tid,
                    "pullRequest": {"number": 9, "repository": {"nameWithOwner": "octo/demo"}},
                }}})
            if "resolveReviewThread" in query or "unresolveReviewThread" in query:
                return _json_resp(200, {"data": {"resolveReviewThread": {"thread": {"id": "PRRT_1", "isResolved": True}}}})
            return _json_resp(200, {"data": {"repository": {"pullRequest": {
                "id": "PR_node_9", "number": 9, "title": "Feat",
                "url": "https://ghe/o/r/pull/9", "state": "OPEN", "isDraft": True,
                "mergeable": "MERGEABLE", "reviewDecision": "APPROVED",
                "headRefName": "feat", "baseRefName": "main", "headRefOid": "sha111",
                "updatedAt": "2026-12-16T10:00:00Z", "author": {"login": "dev"},
                "labels": {"nodes": [{"name": "ready"}]},
            }}}})
        if method == "GET" and path == "/api/v3/repos/octo/demo/pulls/9":
            return 200, {"Content-Type": "text/plain"}, b"diff --git a/a.py b/a.py\n+hi\n"
        if method == "POST" and path == "/api/v3/repos/octo/demo/pulls":
            return _json_resp(201, {"number": 9, "title": "New", "html_url": "https://ghe/octo/demo/pull/9", "head": {"sha": "sha111"}, "draft": False})
        if method == "PATCH" and path == "/api/v3/repos/octo/demo/pulls/9":
            body = json.loads(raw.decode("utf-8"))
            return _json_resp(200, {"number": 9, "title": body.get("title", "Feat"), "html_url": "https://ghe/octo/demo/pull/9", "base": {"ref": "main"}})
        if method == "PUT" and path == "/api/v3/repos/octo/demo/pulls/9/merge":
            return _json_resp(200, {"merged": True, "sha": "merged1", "message": "Pull Request successfully merged"})
        if method == "DELETE" and path == "/api/v3/repos/octo/demo/git/refs/heads/feat":
            return 204, {}, b""
        if method == "POST" and path == "/api/v3/repos/octo/demo/issues/9/comments":
            return _json_resp(201, {"id": 501, "html_url": "https://ghe/c/501"})
        if method == "POST" and path == "/api/v3/repos/octo/demo/pulls/9/reviews":
            return _json_resp(200, {"id": 601, "html_url": "https://ghe/r/601"})
        if method == "POST" and path == "/api/v3/repos/octo/demo/pulls/9/requested_reviewers":
            return _json_resp(201, {"requested_reviewers": []})
        return _json_resp(404, {"message": f"unexpected {method} {path}"})

    srv = _LoopbackServer(_handler)
    try:
        cfg = ResolvedRepoConfig(
            repo="octo/demo", protocol="github", perspective="author",
            api_base=srv.base_url, reviewer="copilot",
        )
        tok = ResolvedToken(value="gh-secret-1", auth_kind="bearer")
        drv = GitHubProtocolDriver()

        snap = drv.get_snapshot("octo/demo", 9, config=cfg, token=tok)
        assert snap.provider == "github" and snap.head_sha == "sha111" and snap.checks_state == "success"
        st = drv.get_status("octo/demo", 9, config=cfg, token=tok)
        assert st["transport"] == "direct-github" and st["labels"] == ["ready"]
        assert len(drv.list_pulls("octo/demo", config=cfg, token=tok)) == 1
        assert drv.get_checks("octo/demo", 9, config=cfg, token=tok)["checks"][0]["name"] == "ci"
        assert "+hi" in drv.get_diff("octo/demo", 9, config=cfg, token=tok)["diff"]
        assert drv.get_threads("octo/demo", 9, config=cfg, token=tok)["threads"][0]["id"] == "PRRT_1"
        assert drv.create_pull("octo/demo", head="feat", base="main", title="New", config=cfg, token=tok)["number"] == 9
        assert drv.update_pull("octo/demo", 9, title="Updated", config=cfg, token=tok)["title"] == "Updated"
        assert drv.mark_ready("octo/demo", 9, config=cfg, token=tok)["isDraft"] is False
        assert drv.merge_pull("octo/demo", 9, auto=True, config=cfg, token=tok)["auto"] is True
        merged = drv.merge_pull("octo/demo", 9, expected_head_sha="sha111", config=cfg, token=tok)
        assert merged["merged"] is True and merged["branch_deleted"] is True
        assert drv.post_comment("octo/demo", 9, "hello", config=cfg, token=tok)["comment_id"] == "501"
        assert drv.submit_review("octo/demo", 9, event="approve", body="lgtm", config=cfg, token=tok)["state"] == "APPROVED"
        assert drv.set_thread_resolved("octo/demo", 9, "PRRT_1", resolved=True, config=cfg, token=tok)["is_resolved"] is True
        before_calls = len(srv.calls)
        with pytest.raises(ProtocolError, match="does not belong to octo/demo#9"):
            drv.set_thread_resolved("octo/demo", 9, "PRRT_FOREIGN", resolved=True, config=cfg, token=tok)
        # Only the ownership query executed; zero mutation call occurred.
        assert len(srv.calls) == before_calls + 1
        assert "resolveReviewThread" not in srv.calls[-1][3].decode("utf-8")
        assert drv.request_review("octo/demo", 9, config=cfg, token=tok)["reviewer"] == "copilot-pull-request-reviewer[bot]"
        assert drv.close_pull("octo/demo", 9, comment="bye", config=cfg, token=tok)["state"] == "closed"

        with pytest.raises(ProtocolError, match="@copilot"):
            drv.post_comment("octo/demo", 9, "please check @copilot", config=cfg, token=tok)
    finally:
        srv.close()


def test_gitea_standalone_driver_and_watch_daemon_polling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    merged_flag = {"merged": False}

    def _handler(
        method: str, path: str, headers: dict[str, str], raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        assert headers.get("authorization") == gitea_token_auth_header("gt-secret-1")
        if method == "GET" and path == "/api/v1/repos/org/app/pulls/42":
            return _json_resp(200, {
                "number": 42,
                "title": "WIP: Change",
                "html_url": "http://127.0.0.1/org/app/pulls/42",
                "state": "closed" if merged_flag["merged"] else "open",
                "merged": merged_flag["merged"],
                "mergeable": True,
                "head": {"ref": "feat", "sha": "gtsha1"},
                "base": {"ref": "master"},
                "user": {"login": "author1"},
                "labels": [{"name": "auto-merge"}],
                "updated_at": "2026-12-16T11:00:00Z",
            })
        if method == "GET" and path.startswith("/api/v1/repos/org/app/pulls/42/reviews?"):
            if "page=1" in path:
                return 200, {"Content-Type": "application/json", "X-Total-Count": "2"}, json.dumps([
                    {"id": 1, "state": "REQUEST_CHANGES", "user": {"login": "rev1"}, "commit_id": "old", "dismissed": False},
                    {"id": 2, "state": "APPROVED", "user": {"login": "rev1"}, "commit_id": "gtsha1", "dismissed": False},
                ]).encode("utf-8")
            return _json_resp(200, [])
        if method == "GET" and path == "/api/v1/repos/org/app/pulls/42/reviews/2/comments":
            return _json_resp(200, [
                {"id": 88, "body": "nice", "path": "x.py", "position": 4, "user": {"login": "rev1"}, "resolver": None},
            ])
        if method == "GET" and path == "/api/v1/repos/org/app/pulls/42/reviews/1/comments":
            return _json_resp(200, [])
        if method == "GET" and path == "/api/v1/repos/org/app/commits/gtsha1/status":
            return _json_resp(200, {"state": "success", "statuses": [{"context": "lint", "status": "success"}]})
        if method == "GET" and path == "/api/v1/repos/org/app/pulls/42.diff":
            return 200, {"Content-Type": "text/plain"}, b"diff --git a/x.py b/x.py\n+ok\n"
        if method == "GET" and path.startswith("/api/v1/repos/org/app/labels?"):
            if "page=1" in path:
                return _json_resp(200, [{"id": 7, "name": "auto-merge"}])
            return _json_resp(200, [])
        if method == "POST" and path == "/api/v1/repos/org/app/issues/42/labels":
            return _json_resp(200, [{"id": 7, "name": "auto-merge"}])
        if method == "PATCH" and path == "/api/v1/repos/org/app/pulls/42":
            body = json.loads(raw.decode("utf-8"))
            return _json_resp(200, {"number": 42, "title": body.get("title", "Change"), "base": {"ref": "master"}})
        if method == "POST" and path == "/api/v1/repos/org/app/pulls/42/merge":
            return 200, {}, b""
        if method == "POST" and path == "/api/v1/repos/org/app/issues/42/comments":
            return _json_resp(201, {"id": 99, "html_url": "http://127.0.0.1/c/99"})
        if method == "POST" and path == "/api/v1/repos/org/app/pulls/42/reviews":
            return _json_resp(200, {"id": 55})
        if method == "POST" and path == "/api/v1/repos/org/app/pulls":
            return _json_resp(201, {"number": 42, "title": "WIP: Change", "html_url": "http://127.0.0.1/org/app/pulls/42", "head": {"sha": "gtsha1"}})
        if method == "GET" and path.startswith("/api/v1/repos/org/app/pulls?"):
            return _json_resp(200, [{"number": 42, "title": "Change", "state": "open", "merged": False, "head": {"ref": "feat", "sha": "gtsha1"}, "base": {"ref": "master"}}])
        return _json_resp(404, {"message": f"unexpected {method} {path}"})

    srv = _LoopbackServer(_handler)
    try:
        monkeypatch.setenv("TEST_GITEA_TOKEN", "gt-secret-1")
        cfg = ResolvedRepoConfig(
            repo="org/app", protocol="gitea", perspective="author",
            api_base=srv.base_url, token_env="TEST_GITEA_TOKEN",  # noqa: S106
            automerge_label="auto-merge",
        )
        drv = GiteaProtocolDriver()
        snap = drv.get_snapshot("org/app", 42, config=cfg)
        assert snap.provider == "gitea" and snap.review_decision == "APPROVED" and snap.checks_state == "success"
        st = drv.get_status("org/app", 42, config=cfg)
        assert st["isDraft"] is True and st["transport"] == "direct-gitea"
        assert drv.get_checks("org/app", 42, config=cfg)["checks"][0]["name"] == "lint"
        assert "+ok" in drv.get_diff("org/app", 42, config=cfg)["diff"]
        assert drv.get_threads("org/app", 42, config=cfg)["threads"][0]["comments"][0]["body"] == "nice"
        assert drv.create_pull("org/app", head="feat", base="master", title="Change", draft=True, labels=("auto-merge",), config=cfg)["number"] == 42
        assert drv.mark_ready("org/app", 42, config=cfg)["title"] == "Change"
        consent = drv.merge_pull("org/app", 42, automerge_label="auto-merge", config=cfg)
        assert consent["consent_label"] == "auto-merge" and consent["merged"] is False
        direct = drv.merge_pull("org/app", 42, config=cfg)
        assert direct["merged"] is True
        assert drv.submit_review("org/app", 42, event="request_changes", body="fix", config=cfg)["state"] == "CHANGES_REQUESTED"
        assert len(drv.list_pulls("org/app", config=cfg)) == 1
        assert drv.close_pull("org/app", 42, comment="closing", config=cfg)["state"] == "closed"

        # Now prove WatchDaemon + wrap_daemon_bound_fetch polls Gitea standalone without agent-worktrees!
        home = tmp_path / "home"
        wt_home = home / ".agent-worktrees"
        wt_home.mkdir(parents=True)
        (wt_home / "config.yaml").write_text(
            f"pr:\n  provider: gitea\n  api_base: {srv.base_url}\n  token_env: TEST_GITEA_TOKEN\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("AGENT_HOME", str(home))
        monkeypatch.setenv("AGENT_WORKTREES_HOME", str(wt_home))
        state_dir = tmp_path / "daemon-state"
        bound = wrap_daemon_bound_fetch(state_root=state_dir)
        daemon = WatchDaemon(
            fetch=lambda r, n: standalone_bound_fetch(r, n, "github", ""),
            bound_fetch=bound,
            poll_interval=0.05,
            idle_exit=0.3,
            persist=True,
            state_root=state_dir,
        )
        try:
            res = daemon.compute("cached_snapshot", {
                "repo": "org/app",
                "number": 42,
                "protocol": "gitea",
                "api_base": srv.base_url,
                "ensure_temp": True,
            })
            assert res["ok"] is True
            assert res["snapshot"]["head_sha"] == "gtsha1"
            assert res["snapshot"]["provider"] == "gitea"

            # Flip PR to merged on the mock Gitea server and verify daemon retires subscription.
            merged_flag["merged"] = True
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                listed = daemon.compute("list_subscriptions", {"repo": "org/app"})
                if not listed["subscriptions"]:
                    break
                time.sleep(0.05)
            assert daemon.compute("list_subscriptions", {"repo": "org/app"})["subscriptions"] == []
        finally:
            daemon.close()
    finally:
        srv.close()


def test_azure_devops_standalone_driver_end_to_end() -> None:
    def _handler(
        method: str, path: str, headers: dict[str, str], raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        assert headers.get("authorization") == basic_pat_auth_header("ado-pat-9")
        base_prefix = "/Proj/_apis/git/repositories/Repo/pullRequests"
        if method == "GET" and path == "/_apis/connectionData":
            return _json_resp(200, {"authenticatedUser": {"id": "user-guid-1"}})
        if method == "GET" and path == f"{base_prefix}/15?api-version=7.1":
            return _json_resp(200, {
                "pullRequestId": 15,
                "title": "ADO Change",
                "status": "active",
                "isDraft": True,
                "mergeStatus": "succeeded",
                "sourceRefName": "refs/heads/feat",
                "targetRefName": "refs/heads/main",
                "lastMergeSourceCommit": {"commitId": "adosha1"},
                "createdBy": {"displayName": "Dev One"},
                "reviewers": [{"id": "r1", "vote": 10}],
                "repository": {"name": "Repo", "project": {"name": "Proj"}},
            })
        if method == "GET" and path == f"{base_prefix}/15/statuses?api-version=7.1":
            return _json_resp(200, {"value": [{"state": "succeeded", "context": {"genre": "ci", "name": "build"}}]})
        if method == "GET" and path == f"{base_prefix}?searchCriteria.status=active&$top=30&api-version=7.1":
            return _json_resp(200, {"value": [{"pullRequestId": 15, "title": "ADO Change", "status": "active"}]})
        if method == "GET" and path == f"{base_prefix}/15/threads?api-version=7.1":
            return _json_resp(200, {"value": [
                {"id": 3, "status": "active", "threadContext": {"filePath": "/src/a.py", "rightFileStart": {"line": 7}},
                 "comments": [{"id": 1, "commentType": 1, "content": "nit", "author": {"displayName": "Rev"}}]},
                {"id": 4, "status": "closed", "comments": [{"id": 2, "commentType": 3, "content": "system note"}]},
            ]})
        if method == "GET" and path == f"{base_prefix}/15/iterations?api-version=7.1":
            return _json_resp(200, {"value": [{"id": 1}]})
        if method == "GET" and path.startswith(f"{base_prefix}/15/iterations/1/changes?api-version=7.1"):
            return _json_resp(200, {"changeEntries": [{"changeType": "edit", "item": {"path": "/src/a.py"}}]})
        if method == "POST" and path == f"{base_prefix}?api-version=7.1":
            return _json_resp(201, {"pullRequestId": 15, "title": "ADO Change", "isDraft": True, "lastMergeSourceCommit": {"commitId": "adosha1"}})
        if method == "PATCH" and path == f"{base_prefix}/15?api-version=7.1":
            body = json.loads(raw.decode("utf-8"))
            return _json_resp(200, {
                "pullRequestId": 15,
                "title": body.get("title", "ADO Change"),
                "status": body.get("status", "active"),
                "targetRefName": body.get("targetRefName", "refs/heads/main"),
            })
        if method == "POST" and path == f"{base_prefix}/15/threads?api-version=7.1":
            return _json_resp(201, {"id": 33})
        if method == "PATCH" and path == f"{base_prefix}/15/threads/3?api-version=7.1":
            return _json_resp(200, {"id": 3, "status": "fixed"})
        if method == "PUT" and path == f"{base_prefix}/15/reviewers/user-guid-1?api-version=7.1":
            return _json_resp(200, {"id": "user-guid-1", "vote": 10})
        return _json_resp(404, {"message": f"unexpected {method} {path}"})

    srv = _LoopbackServer(_handler)
    try:
        cfg = ResolvedRepoConfig(
            repo="Proj/Repo", protocol="azure-devops", perspective="author", api_base=srv.base_url,
        )
        tok = ResolvedToken(value="ado-pat-9", auth_kind="basic-pat")
        drv = AzureDevOpsProtocolDriver()
        snap = drv.get_snapshot("Proj/Repo", 15, config=cfg, token=tok)
        assert snap.provider == "azure-devops" and snap.review_decision == "APPROVED" and snap.checks_state == "success"
        st = drv.get_status("Proj/Repo", 15, config=cfg, token=tok)
        assert st["transport"] == "direct-azure-devops" and st["mergeable"] == "MERGEABLE"
        assert len(drv.list_pulls("Proj/Repo", config=cfg, token=tok)) == 1
        assert drv.get_checks("Proj/Repo", 15, config=cfg, token=tok)["checks"][0]["name"] == "ci/build"
        assert drv.get_diff("Proj/Repo", 15, config=cfg, token=tok)["changed_files"][0]["path"] == "/src/a.py"
        threads = drv.get_threads("Proj/Repo", 15, config=cfg, token=tok)["threads"]
        assert len(threads) == 1 and threads[0]["id"] == "3"
        assert drv.create_pull("Proj/Repo", head="feat", base="main", title="ADO Change", draft=True, config=cfg, token=tok)["number"] == 15
        assert drv.update_pull("Proj/Repo", 15, title="Renamed", config=cfg, token=tok)["title"] == "Renamed"
        assert drv.mark_ready("Proj/Repo", 15, config=cfg, token=tok)["isDraft"] is False
        assert drv.merge_pull("Proj/Repo", 15, auto=True, config=cfg, token=tok)["auto"] is True
        assert drv.merge_pull("Proj/Repo", 15, auto=False, bypass_policy=True, config=cfg, token=tok)["merged"] is True
        assert drv.submit_review("Proj/Repo", 15, event="approve", body="looks good", config=cfg, token=tok)["vote"] == 10
        assert drv.set_thread_resolved("Proj/Repo", 15, "3", resolved=True, config=cfg, token=tok)["status"] == "fixed"
        assert drv.close_pull("Proj/Repo", 15, comment="abandoning", config=cfg, token=tok)["state"] == "closed"
        assert drv.request_review("Proj/Repo", 15, config=cfg, token=tok)["supported"] is False
    finally:
        srv.close()


def test_github_account_resolution_and_token_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    wt_home = home / ".agent-worktrees"
    wt_home.mkdir(parents=True)
    (wt_home / "repos.yaml").write_text(
        "\n".join([
            "default_account: default-user",
            "account_map:",
            "  OrgA: org-user",
            "repos:",
            "  custom:",
            "    remote: https://github.com/OrgA/custom.git",
            "    account: explicit-user",
            "  dup1:",
            "    remote: https://github.com/OrgB/shared.git",
            "    account: user-one",
            "  dup2:",
            "    remote: https://github.com/OrgB/shared.git",
            "    account: user-two",
        ]) + "\n",
        encoding="utf-8",
    )
    assert resolve_github_account("OrgA/custom", home=home, worktrees_home=wt_home) == ("explicit-user", True)
    assert resolve_github_account("OrgA/other", home=home, worktrees_home=wt_home) == ("org-user", True)
    assert resolve_github_account("OtherOrg/repo", home=home, worktrees_home=wt_home) == ("default-user", True)
    with pytest.raises(ProtocolError, match="ambiguous"):
        resolve_github_account("OrgB/shared", home=home, worktrees_home=wt_home)

    # Configured account whose gh token is missing must refuse ambient auth (fail-closed).
    monkeypatch.setattr("agent_pull_requests.protocol_base._gh_auth_token", lambda *_a, **_kw: None)
    cfg = ResolvedRepoConfig(repo="OrgA/custom", protocol="github", perspective="author")
    with pytest.raises(ProtocolError, match="refusing ambient authentication"):
        resolve_driver_token(cfg, home=home, worktrees_home=wt_home)

    # token_env overrides gh lookup cleanly.
    monkeypatch.setenv("CUSTOM_GH_TOK", "env-tok-123")
    cfg_env = ResolvedRepoConfig(
        repo="OrgA/custom", protocol="github", perspective="author",
        token_env="CUSTOM_GH_TOK",  # noqa: S106
    )
    tok = resolve_driver_token(cfg_env, home=home, worktrees_home=wt_home)
    assert tok.value == "env-tok-123" and tok.auth_kind == "bearer"

    assert standalone_supports_binding("github", "") is True
    assert standalone_supports_binding("github", "https://ghe.example.test") is True
    assert standalone_supports_binding("gitea", "https://gitea.example.test") is True
    assert standalone_supports_binding("gitea", "") is False
    assert standalone_supports_binding("azure-devops", "https://dev.azure.com/org") is True
    assert standalone_supports_binding("azure-devops", "") is False
    assert get_protocol_driver("github").protocol == "github"
    assert get_protocol_driver("gitea").protocol == "gitea"
    assert get_protocol_driver("azure-devops").protocol == "azure-devops"


@pytest.mark.parametrize("entry", ["Example Space/CI Identity (author)", "Example/Read & Write"])
def test_token_command_preserves_quoted_entry_name(tmp_path: Path, entry: str) -> None:
    fixture = tmp_path / "credential helper.py"
    fixture.write_text(
        "import sys\n"
        f"assert sys.argv[1:] == {[entry, 'password', '--require-running']!r}\n"
        "print('fixture-value')\n",
        encoding="utf-8",
    )
    args = [sys.executable, str(fixture), entry]
    prefix = " ".join(f'"{arg}"' for arg in args) if os.name == "nt" else shlex.join(args)
    config = ResolvedRepoConfig(
        repo="example/project",
        protocol="gitea",
        perspective="author",
        token_command=f"{prefix} password --require-running",
    )
    result = resolve_driver_token(config)
    assert result.value == "fixture-value"
    assert result.auth_kind == "token"


@pytest.mark.parametrize("output_size", [0, MAX_TOKEN_COMMAND_STDOUT_BYTES + 1])
def test_token_command_refuses_empty_or_oversized_stdout(
    tmp_path: Path, output_size: int,
) -> None:
    fixture = tmp_path / "credential helper.py"
    fixture.write_text(f"import sys\nsys.stdout.write('x' * {output_size})\n", encoding="utf-8")
    args = [sys.executable, str(fixture)]
    command = " ".join(f'"{arg}"' for arg in args) if os.name == "nt" else shlex.join(args)
    config = ResolvedRepoConfig(
        repo="example/project",
        protocol="gitea",
        perspective="author",
        token_command=command,
    )
    with pytest.raises(ProtocolError, match="Gitea authentication unavailable"):
        resolve_driver_token(config)


def test_review_fixes_cross_endpoint_isolation_and_binding_cache_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import protocol_base, protocol_drivers
    from agent_pull_requests.protocol_drivers import clear_binding_caches

    clear_binding_caches()
    monkeypatch.setenv("FORGE_A_SECRET", "tok-forge-a")
    received_auth: list[str] = []

    def _forge_handler(
        method: str, path: str, headers: dict[str, str], _raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        received_auth.append(headers.get("authorization", ""))
        if path.endswith("/pulls/1") or path.endswith("/pulls/2"):
            return _json_resp(200, {
                "number": 1, "title": "T", "state": "open", "merged": False,
                "mergeable": True, "head": {"sha": "abc"}, "base": {"ref": "main"},
            })
        if "/reviews?" in path:
            return 200, {"Content-Type": "application/json", "X-Total-Count": "0"}, b"[]"
        if "/commits/" in path:
            return _json_resp(200, {"state": "success", "statuses": []})
        return _json_resp(404, {})

    forge_a = _LoopbackServer(_forge_handler)
    forge_b = _LoopbackServer(_forge_handler)
    try:
        home = tmp_path / "home"
        wt_home = home / ".agent-worktrees"
        wt_home.mkdir(parents=True)
        (wt_home / "repos.yaml").write_text(
            f"repos:\n  app:\n    remote: {forge_a.base_url}/org/app.git\n",
            encoding="utf-8",
        )
        (home / ".app").mkdir(parents=True)
        (home / ".app" / "config.yaml").write_text(
            f"pr:\n  provider: gitea\n  api_base: {forge_a.base_url}\n  token_env: FORGE_A_SECRET\n",
            encoding="utf-8",
        )

        # 1. Cross-endpoint isolation: subscribing to forge_b MUST NOT inherit forge_a's token_env!
        with pytest.raises(ProtocolError, match="Gitea authentication unavailable"):
            standalone_bound_fetch(
                "org/app", 1, "gitea", forge_b.base_url, home=home, worktrees_home=wt_home,
            )
        assert received_auth == []

        # 2. Binding-level cache reuses discovery & token resolution across multiple PR polls.
        from agent_pull_requests.repo_config import resolve_repo_config as orig_resolve_repo

        resolve_calls = 0
        token_calls = 0
        orig_resolve_tok = protocol_base.resolve_driver_token

        def _counting_repo(*args: Any, **kwargs: Any) -> ResolvedRepoConfig:
            nonlocal resolve_calls
            resolve_calls += 1
            return orig_resolve_repo(*args, **kwargs)

        def _counting_tok(*args: Any, **kwargs: Any) -> ResolvedToken:
            nonlocal token_calls
            token_calls += 1
            return orig_resolve_tok(*args, **kwargs)

        clear_binding_caches()
        monkeypatch.setattr(protocol_drivers, "resolve_repo_config", _counting_repo)
        monkeypatch.setattr(protocol_drivers, "resolve_driver_token", _counting_tok)
        for pr_num in (1, 2, 1, 2):
            snap = standalone_bound_fetch(
                "org/app", pr_num, "gitea", forge_a.base_url, home=home, worktrees_home=wt_home,
            )
            assert snap.provider == "gitea"
        assert resolve_calls == 1
        assert token_calls == 1
    finally:
        clear_binding_caches()
        forge_a.close()
        forge_b.close()


def test_review_fixes_github_enterprise_fork_merge_422_and_thread_pagination() -> None:
    # Already-prefixed Enterprise Cloud API URL must not duplicate api.
    assert github_endpoints("https://api.acme.ghe.com") == (
        "https://api.acme.ghe.com",
        "https://api.acme.ghe.com/graphql",
    )

    state = {"is_cross": True, "ref_exists_on_422": True, "delete_called": 0}

    def _handler(
        method: str, path: str, _headers: dict[str, str], raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if method == "POST" and path == "/api/graphql":
            req = json.loads(raw.decode("utf-8"))
            q = req["query"]
            if "PullRequestReviewThread" in q:
                return _json_resp(200, {"data": {"node": {"comments": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{"id": "C2", "body": "second page", "createdAt": "t2", "updatedAt": "t2", "author": {"login": "rev"}}],
                }}}})
            if "reviewThreads" in q:
                return _json_resp(200, {"data": {"repository": {"pullRequest": {
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [{
                            "id": "PRRT_LONG", "isResolved": False, "isOutdated": False,
                            "path": "a.py", "line": 10,
                            "comments": {
                                "pageInfo": {"hasNextPage": True, "endCursor": "CUR1"},
                                "nodes": [{"id": "C1", "body": "first page", "createdAt": "t1", "updatedAt": "t1", "author": {"login": "rev"}}],
                            },
                        }],
                    },
                }}}})
            return _json_resp(200, {"data": {"repository": {"pullRequest": {
                "id": "PR1", "number": 5, "title": "Fork PR", "url": "https://ghe/o/r/pull/5",
                "state": "OPEN", "isDraft": False, "isCrossRepository": state["is_cross"],
                "headRepository": {"nameWithOwner": "forker/demo" if state["is_cross"] else "octo/demo"},
                "mergeable": "MERGEABLE", "reviewDecision": "APPROVED",
                "headRefName": "feature", "baseRefName": "main", "headRefOid": "sha5",
                "updatedAt": "2026-12-16T10:00:00Z", "author": {"login": "forker"},
                "labels": {"nodes": []},
            }}}})
        if method == "PUT" and path == "/api/v3/repos/octo/demo/pulls/5/merge":
            return _json_resp(200, {"merged": True, "sha": "m5", "message": "merged"})
        if method == "DELETE" and path == "/api/v3/repos/octo/demo/git/refs/heads/feature":
            state["delete_called"] += 1
            return _json_resp(422, {"message": "Reference cannot be deleted"})
        if method == "GET" and path == "/api/v3/repos/octo/demo/git/refs/heads/feature":
            return _json_resp(200, {"ref": "refs/heads/feature"}) if state["ref_exists_on_422"] else _json_resp(404, {})
        return _json_resp(404, {})

    srv = _LoopbackServer(_handler)
    try:
        cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="author", api_base=srv.base_url)
        tok = ResolvedToken(value="gh-tok", auth_kind="bearer")
        drv = GitHubProtocolDriver()

        # 1. Fork PR must NEVER delete same-named branch in base repository.
        res_fork = drv.merge_pull("octo/demo", 5, delete_branch=True, config=cfg, token=tok)
        assert res_fork["merged"] is True and res_fork["branch_deleted"] is False
        assert state["delete_called"] == 0

        # 2. Same-repo HTTP 422 when ref still exists reports branch_deleted=False; when 404 reports True.
        state["is_cross"] = False
        res_still = drv.merge_pull("octo/demo", 5, delete_branch=True, config=cfg, token=tok)
        assert res_still["branch_deleted"] is False and state["delete_called"] == 1
        state["ref_exists_on_422"] = False
        res_gone = drv.merge_pull("octo/demo", 5, delete_branch=True, config=cfg, token=tok)
        assert res_gone["branch_deleted"] is True and state["delete_called"] == 2

        # 3. Long thread paginates comments across cursors.
        threads = drv.get_threads("octo/demo", 5, config=cfg, token=tok)["threads"]
        assert [c["id"] for c in threads[0]["comments"]] == ["C1", "C2"]
        assert threads[0]["comments_truncated"] is False
    finally:
        srv.close()


def test_review_fixes_gitea_automerge_refusal_pagination_and_wip_listing() -> None:
    merge_posts = 0
    drift_mode = {"drift": False}

    def _handler(
        method: str, path: str, _headers: dict[str, str], _raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        nonlocal merge_posts
        if method == "POST" and path.endswith("/merge"):
            merge_posts += 1
            return 200, {}, b""
        if method == "GET" and path.endswith("/pulls/8"):
            return _json_resp(200, {
                "number": 8, "title": "WIP: Work", "state": "open", "merged": False,
                "mergeable": True, "head": {"sha": "s8"}, "base": {"ref": "master"},
            })
        if method == "GET" and "/pulls/8/reviews?" in path:
            # Clamped server page size (1 item per page across 2 pages) with later REQUEST_CHANGES!
            if "page=1" in path:
                return 200, {"Content-Type": "application/json", "X-Total-Count": "2"}, json.dumps([
                    {"id": 10, "state": "APPROVED", "user": {"login": "rev"}, "dismissed": False},
                ]).encode("utf-8")
            if "page=2" in path:
                hdr_count = "3" if drift_mode["drift"] else "2"
                return 200, {"Content-Type": "application/json", "X-Total-Count": hdr_count}, json.dumps([
                    {"id": 11, "state": "REQUEST_CHANGES", "user": {"login": "rev"}, "dismissed": False},
                ]).encode("utf-8")
            return _json_resp(200, [])
        if method == "GET" and "/commits/s8/status" in path:
            return _json_resp(200, {"state": "success", "statuses": []})
        if method == "GET" and path.startswith("/api/v1/repos/org/app/pulls?"):
            return _json_resp(200, [
                {"number": 8, "title": "WIP: Work", "state": "open", "merged": False, "draft": False},
            ])
        return _json_resp(404, {})

    srv = _LoopbackServer(_handler)
    try:
        cfg = ResolvedRepoConfig(repo="org/app", protocol="gitea", perspective="author", api_base=srv.base_url)
        tok = ResolvedToken(value="gt-tok", auth_kind="token")
        drv = GiteaProtocolDriver()

        # 1. auto=True without consent label must refuse BEFORE calling immediate merge POST.
        with pytest.raises(ProtocolError, match="consent label"):
            drv.merge_pull("org/app", 8, auto=True, config=cfg, token=tok)
        assert merge_posts == 0

        # 2. Clamped short pages still traverse page 2 and see REQUEST_CHANGES.
        snap = drv.get_snapshot("org/app", 8, config=cfg, token=tok)
        assert snap.review_decision == "CHANGES_REQUESTED"

        # 3. X-Total-Count drift mid-pagination fails closed rather than reducing partial history.
        drift_mode["drift"] = True
        with pytest.raises(ProtocolError, match="changed mid-pagination"):
            drv.get_snapshot("org/app", 8, config=cfg, token=tok)

        # 4. list_pulls detects WIP title prefix as isDraft=True.
        listed = drv.list_pulls("org/app", config=cfg, token=tok)
        assert listed[0]["isDraft"] is True
    finally:
        srv.close()


def test_protocol_token_command_resolves_windows_marker_in_posix_and_refuses_mismatch(
    tmp_path: Path,
) -> None:
    from agent_pull_requests.protocol_token_command import resolve_token_command

    root = tmp_path / ".agent-vault"
    slot = root / "versions" / "1.9.0" / "bin"
    slot.mkdir(parents=True)
    (root / "current-version").write_text("1.9.0\n", encoding="utf-8")

    cmd = (
        'v=$(cat "C:\\Users\\O\'Connor\\.agent-vault\\current-version") && '
        "C:/Users/alice/.agent-vault/versions/$v/Scripts/agent-vault.exe get --entry forge/pr"
    )
    resolved, env = resolve_token_command(
        cmd,
        env={
            "HOME": "/home/synthetic-wsl",
            "AGENT_VAULT_HOME": r"C:\Users\alice\.agent-vault",
            "USERPROFILE": r"C:\Users\alice",
        },
        execution_os="posix",
        home=tmp_path,
    )
    assert f'"{root.as_posix()}/current-version"' in resolved
    assert '"$v"' in resolved and "'$v'" not in resolved
    assert "O'Connor" not in resolved and "C:/Users/alice" not in resolved
    assert "AGENT_VAULT_HOME" not in env and "USERPROFILE" not in env

    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    with pytest.raises(ProtocolError) as exc_info:
        resolve_token_command(
            cmd,
            env={"HOME": empty_home.as_posix()},
            execution_os="posix",
            home=empty_home,
        )
    assert "alice" not in str(exc_info.value) and "Alice Smith" not in str(exc_info.value) and "C:\\" not in str(exc_info.value)

    with pytest.raises(ProtocolError) as ctx_err:
        resolve_token_command(
            "agent-vault get forge/token",
            env={
                "HOME": tmp_path.as_posix(),
                "COPILOT_EXTENSIONS_CONTEXT": r"C:\Users\alice\.copilot-extensions\cell\install.json",
            },
            execution_os="posix",
            home=tmp_path,
        )
    assert "alice" not in str(ctx_err.value) and "C:\\" not in str(ctx_err.value)


def test_standalone_run_create_new_refuses_before_push_when_helper_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse
    from agent_pull_requests import standalone_create_merge as scm

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    pushed: list[Any] = []
    fake_cfg = ResolvedRepoConfig(
        repo="org/app",
        protocol="gitea",
        perspective="author",
        api_base="https://forge.example/gitea",
        token_command="nonexistent-helper-for-test-99999 get token",
        default_branch="main",
    )
    monkeypatch.setattr(scm, "resolve_cwd", lambda _args: repo_dir)
    monkeypatch.setattr(scm, "resolve_project", lambda _args: None)
    monkeypatch.setattr(scm, "resolve_local_worktree_id", lambda *_a, **_k: None)
    monkeypatch.setattr(scm, "resolve_target_with_master", lambda *_a, **_k: ("org/app", None, fake_cfg, None))
    monkeypatch.setattr(scm, "validate_checkout_push_binding", lambda *_a, **_k: None)
    monkeypatch.setattr(scm, "current_git_branch", lambda *_a, **_k: "feature/work")
    monkeypatch.setattr(scm, "current_git_head_sha", lambda *_a, **_k: "a" * 40)
    monkeypatch.setattr(scm, "latest_git_commit_subject", lambda *_a, **_k: "Feature work")
    monkeypatch.setattr(scm, "git_push_branch", lambda *a, **k: pushed.append((a, k)))

    args = argparse.Namespace(
        command="create",
        repo="org/app",
        head=None,
        base=None,
        title="Feature work",
        body="",
        body_file=None,
        draft=False,
        new=True,
        no_open=False,
        no_attribution=True,
        branch="feature/work",
        topic="",
        dry_run=False,
        json=True,
        key="",
        allow_mentions=False,
        confirm_fork=False,
        claimant_dir=None,
        source_workspace=None,
        expected_head=None,
        config=None,
    )
    rc = scm.run_create(args, state_root=tmp_path / "state")
    assert rc != 0
    assert not pushed
    out = capsys.readouterr().out
    assert "token" in out.lower() or "error" in out.lower()

    # A completed create --key receipt must replay cleanly even when the helper is unavailable.
    from agent_pull_requests.cli_idempotency import IdempotencyLedger

    ledger_db = tmp_path / "idempotency.db"

    class _TestLedger(IdempotencyLedger):
        def __init__(self) -> None:
            super().__init__(ledger_db)

    monkeypatch.setattr(scm, "IdempotencyLedger", _TestLedger)
    scope = "create:gitea:https://forge.example/gitea:org/app"
    fp = IdempotencyLedger.fingerprint({
        "repo": "org/app", "api_base": "https://forge.example/gitea",
        "head": "feature/work", "source_head_sha": "a" * 40,
        "base": "main", "title": "Feature work", "body": "", "draft": False,
    })
    seeded = _TestLedger()
    tok_id, _ = seeded.acquire_or_wait(scope, "replay-key-1", fp)
    seeded.complete(scope, "replay-key-1", tok_id, {
        "repo": "org/app", "number": 88, "url": "https://forge.example/gitea/org/app/pulls/88",
    })
    args.key = "replay-key-1"
    assert scm.run_create(args, state_root=tmp_path / "state") == 0
    assert not pushed
    replay_payload = json.loads(capsys.readouterr().out)
    assert replay_payload["number"] == 88


def test_review_fixes_ado_commented_preserves_vote_commit_binding_and_inline_comments() -> None:
    reviewer_puts = 0
    posted_threads: list[dict[str, Any]] = []

    def _handler(
        method: str, path: str, _headers: dict[str, str], raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        nonlocal reviewer_puts
        if method == "GET" and path.endswith("/pullRequests/15?api-version=7.1"):
            return _json_resp(200, {
                "pullRequestId": 15, "status": "active",
                "lastMergeSourceCommit": {"commitId": "live-sha-15"},
                "repository": {"name": "Repo", "project": {"name": "Proj"}},
            })
        if method == "GET" and path == "/_apis/connectionData":
            return _json_resp(200, {"authenticatedUser": {"id": "uid-1"}})
        if method == "PUT" and "/reviewers/" in path:
            reviewer_puts += 1
            return _json_resp(200, {"id": "uid-1", "vote": 10})
        if method == "POST" and "/threads?" in path:
            body = json.loads(raw.decode("utf-8"))
            posted_threads.append(body)
            return _json_resp(201, {"id": len(posted_threads)})
        return _json_resp(404, {})

    srv = _LoopbackServer(_handler)
    try:
        cfg = ResolvedRepoConfig(repo="Proj/Repo", protocol="azure-devops", perspective="reviewer", api_base=srv.base_url)
        tok = ResolvedToken(value="ado-pat", auth_kind="basic-pat")
        drv = AzureDevOpsProtocolDriver()

        # 1. COMMENTED review must NOT PUT vote=0 (preserves existing vote) and publishes inline threads.
        res = drv.submit_review(
            "Proj/Repo", 15, event="comment", body="summary note",
            commit_sha="live-sha-15",
            comments=({"path": "src/a.py", "line": 4, "body": "inline nit"},),
            config=cfg, token=tok,
        )
        assert res["state"] == "COMMENTED" and res["vote"] is None
        assert reviewer_puts == 0
        assert len(posted_threads) == 2
        assert posted_threads[0]["threadContext"]["filePath"] == "/src/a.py"

        # 2. Stale commit_sha fails closed BEFORE any mutation.
        with pytest.raises(ProtocolError, match="head moved"):
            drv.submit_review(
                "Proj/Repo", 15, event="approve", commit_sha="stale-sha", config=cfg, token=tok,
            )
        assert reviewer_puts == 0
    finally:
        srv.close()


def test_review_fixes_wildcard_default_and_host_qualified_github_accounts_and_daemon_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    from agent_pull_requests import __main__ as cli_main

    home = tmp_path / "home"
    wt_home = home / ".agent-worktrees"
    wt_home.mkdir(parents=True)
    (wt_home / "repos.yaml").write_text(
        "\n".join([
            "account_map:",
            "  'github.com:*': wildcard-default",
            "  'ghe.example.test:corp': ghe-owner-acct",
            "repos:",
            "  ghe-repo:",
            "    remote: https://ghe.example.test/corp/app.git",
            "    account: ghe-explicit-acct",
            "  gh-repo:",
            "    remote: https://github.com/corp/app.git",
            "    account: pub-acct",
        ]) + "\n",
        encoding="utf-8",
    )
    # 1. Canonical github.com:* wildcard resolves default account.
    assert resolve_github_account("any/repo", home=home, worktrees_home=wt_home) == ("wildcard-default", True)
    # 2. Host + slug matching distinguishes GHE vs github.com cleanly.
    assert resolve_github_account("corp/app", hostname="ghe.example.test", home=home, worktrees_home=wt_home) == ("ghe-explicit-acct", True)
    assert resolve_github_account("corp/app", hostname="github.com", home=home, worktrees_home=wt_home) == ("pub-acct", True)
    assert resolve_github_account("corp/other", hostname="ghe.example.test", home=home, worktrees_home=wt_home) == ("ghe-owner-acct", True)

    # Conflicting default_account vs account_map['github.com:*'] refuses.
    (wt_home / "repos.yaml").write_text(
        "default_account: legacy-a\naccount_map:\n  'github.com:*': wildcard-b\n",
        encoding="utf-8",
    )
    with pytest.raises(ProtocolError, match="ambiguous"):
        resolve_github_account("any/repo", home=home, worktrees_home=wt_home)

    # 3. Production daemon fetch wiring uses standalone GitHub driver with no agent-worktrees on PATH.
    from agent_pull_requests.master_cli import select_daemon_github_fetch

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    seen: list[tuple[str, int, str, str]] = []

    def _stub_standalone(repo: str, num: int, proto: str, api: str = "") -> PRSnapshot:
        seen.append((repo, num, proto, api))
        return PRSnapshot(pr_state="open", head_sha="direct1", provider=proto)

    monkeypatch.setattr(
        "agent_pull_requests.protocol_drivers.standalone_bound_fetch",
        _stub_standalone,
    )
    daemon_fetch, bound_fallback = select_daemon_github_fetch(
        cli_main._watch_github_snapshot, cli_main._LEGACY_WATCH_GITHUB_SNAPSHOT,
    )
    assert bound_fallback is None
    snap = daemon_fetch("octo/direct", 7)
    assert snap.head_sha == "direct1"
    assert seen == [("octo/direct", 7, "github", "")]


def test_review_round2_fixes_ado_head_guard_guid_pagination_gh_fail_closed_multi_gitea_and_serve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse
    import shutil
    from types import SimpleNamespace

    from agent_pull_requests import __main__ as cli_main
    from agent_pull_requests import (
        master_cli,
        watch_entry,
        watch_transition_active,
        watch_transition_fresh,
    )
    from agent_pull_requests.protocol_base import github_hostname_from_api_base
    from agent_pull_requests.protocol_drivers import clear_binding_caches

    # 1. Enterprise Cloud API URL normalizes to web/auth hostname for credential lookup.
    assert github_hostname_from_api_base("https://api.acme.ghe.com") == "acme.ghe.com"

    # 2. Unmapped repo and malformed repos.yaml refuse ambient gh authentication.
    home = tmp_path / "home"
    wt_home = home / ".agent-worktrees"
    wt_home.mkdir(parents=True)
    (wt_home / "repos.yaml").write_text("repos: {}\n", encoding="utf-8")
    gh_calls: list[tuple[str, str | None]] = []

    def _stub_gh_token(host: str, *, user: str | None = None) -> str:
        gh_calls.append((host, user))
        return "tok-stub"

    monkeypatch.setattr("agent_pull_requests.protocol_base._gh_auth_token", _stub_gh_token)
    with pytest.raises(ProtocolError, match="no mapped GitHub account"):
        resolve_driver_token(
            ResolvedRepoConfig(repo="unmapped/repo", protocol="github", perspective="author"),
            home=home, worktrees_home=wt_home,
        )
    assert gh_calls == []

    (wt_home / "repos.yaml").write_text("repos: [bad: yaml\n", encoding="utf-8")
    with pytest.raises(ProtocolError, match="malformed"):
        resolve_driver_token(
            ResolvedRepoConfig(repo="unmapped/repo", protocol="github", perspective="author"),
            home=home, worktrees_home=wt_home,
        )
    assert gh_calls == []

    # Enterprise Cloud api.acme.ghe.com resolves account mapped under acme.ghe.com.
    (wt_home / "repos.yaml").write_text(
        "account_map:\n  'acme.ghe.com:org': ghe-cloud-user\n", encoding="utf-8",
    )
    verified_identities: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "agent_pull_requests.protocol_base.verify_github_token_identity",
        lambda t, *, expected_login, api_base="": verified_identities.append((t, expected_login, api_base)),
    )
    tok_ghe = resolve_driver_token(
        ResolvedRepoConfig(
            repo="org/app", protocol="github", perspective="author",
            api_base="https://api.acme.ghe.com",
        ),
        home=home, worktrees_home=wt_home,
    )
    assert tok_ghe.account == "ghe-cloud-user"
    assert gh_calls == [("acme.ghe.com", "ghe-cloud-user")]
    assert verified_identities == [("tok-stub", "ghe-cloud-user", "https://api.acme.ghe.com")]

    # 3. ADO: stale expected_head_sha refuses auto-complete with ZERO PATCHes,
    #    GUID targets verify cleanly, and iteration changes paginate nextSkip/nextTop.
    ado_patches = 0
    proj_guid = "11111111-1111-1111-1111-111111111111"
    repo_guid = "22222222-2222-2222-2222-222222222222"

    def _ado_handler(
        method: str, path: str, _headers: dict[str, str], _raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        nonlocal ado_patches
        if method == "PATCH":
            ado_patches += 1
            return _json_resp(200, {"pullRequestId": 21, "status": "active"})
        if method == "GET" and path.endswith("/pullRequests/21?api-version=7.1"):
            return _json_resp(200, {
                "pullRequestId": 21, "status": "active", "mergeStatus": "succeeded",
                "lastMergeSourceCommit": {"commitId": "live-head-21"},
                "repository": {
                    "id": repo_guid, "name": "RepoName",
                    "project": {"id": proj_guid, "name": "ProjName"},
                },
            })
        if method == "GET" and path.endswith("/pullRequests/21/statuses?api-version=7.1"):
            return _json_resp(200, {"value": []})
        if method == "GET" and path.endswith("/pullRequests/21/iterations?api-version=7.1"):
            return _json_resp(200, {"value": [{"id": 2}]})
        if method == "GET" and "/iterations/2/changes?" in path:
            if "$skip=0" in path:
                return _json_resp(200, {
                    "changeEntries": [{"changeType": "edit", "item": {"path": "/p1.py"}}],
                    "nextSkip": 1, "nextTop": 100,
                })
            return _json_resp(200, {
                "changeEntries": [{"changeType": "add", "item": {"path": "/p2.py"}}],
            })
        return _json_resp(404, {})

    ado_srv = _LoopbackServer(_ado_handler)
    try:
        ado_drv = AzureDevOpsProtocolDriver()
        ado_tok = ResolvedToken(value="ado-pat", auth_kind="basic-pat")
        guid_cfg = ResolvedRepoConfig(
            repo=f"{proj_guid}/{repo_guid}", protocol="azure-devops",
            perspective="author", api_base=ado_srv.base_url,
        )
        snap = ado_drv.get_snapshot(f"{proj_guid}/{repo_guid}", 21, config=guid_cfg, token=ado_tok)
        assert snap.head_sha == "live-head-21"
        diff_res = ado_drv.get_diff(f"{proj_guid}/{repo_guid}", 21, config=guid_cfg, token=ado_tok)
        assert [c["path"] for c in diff_res["changed_files"]] == ["/p1.py", "/p2.py"]
        assert diff_res["truncated"] is False
        with pytest.raises(ProtocolError, match="head moved"):
            ado_drv.merge_pull(
                f"{proj_guid}/{repo_guid}", 21, auto=True,
                expected_head_sha="stale-sha", config=guid_cfg, token=ado_tok,
            )
        assert ado_patches == 0
    finally:
        ado_srv.close()

    # 4. Two registered Gitea servers sharing org/same-slug disambiguate cleanly by full binding.
    clear_binding_caches()
    monkeypatch.setenv("TOK_GT_ONE", "secret-one")
    monkeypatch.setenv("TOK_GT_TWO", "secret-two")
    seen_one: list[str] = []
    seen_two: list[str] = []

    def _make_gt(sink: list[str], sha: str) -> Callable[[str, str, dict[str, str], bytes], tuple[int, dict[str, str], bytes]]:
        def _h(_m: str, path: str, headers: dict[str, str], _b: bytes) -> tuple[int, dict[str, str], bytes]:
            sink.append(headers.get("authorization", ""))
            if path.endswith("/pulls/1"):
                return _json_resp(200, {
                    "number": 1, "title": "T", "state": "open", "merged": False,
                    "mergeable": True, "head": {"sha": sha}, "base": {"ref": "main"},
                })
            if "/reviews?" in path:
                return 200, {"Content-Type": "application/json", "X-Total-Count": "0"}, b"[]"
            if "/commits/" in path:
                return _json_resp(200, {"state": "success", "statuses": []})
            return _json_resp(404, {})
        return _h

    gt1 = _LoopbackServer(_make_gt(seen_one, "sha-one"))
    gt2 = _LoopbackServer(_make_gt(seen_two, "sha-two"))
    try:
        mhome = tmp_path / "multi-home"
        mwt = mhome / ".agent-worktrees"
        mwt.mkdir(parents=True)
        (mwt / "repos.yaml").write_text(
            "\n".join([
                "repos:",
                "  app-one:",
                f"    remote: {gt1.base_url}/org/shared.git",
                "  app-two:",
                f"    remote: {gt2.base_url}/org/shared.git",
            ]) + "\n",
            encoding="utf-8",
        )
        (mhome / ".app-one").mkdir(parents=True)
        (mhome / ".app-one" / "config.yaml").write_text(
            f"pr:\n  provider: gitea\n  api_base: {gt1.base_url}\n  token_env: TOK_GT_ONE\n",
            encoding="utf-8",
        )
        (mhome / ".app-two").mkdir(parents=True)
        (mhome / ".app-two" / "config.yaml").write_text(
            f"pr:\n  provider: gitea\n  api_base: {gt2.base_url}\n  token_env: TOK_GT_TWO\n",
            encoding="utf-8",
        )
        s1 = standalone_bound_fetch("org/shared", 1, "gitea", gt1.base_url, home=mhome, worktrees_home=mwt)
        # Running from gt1's own checkout must NOT strip gt2's registered credentials!
        gt1_checkout = tmp_path / "gt1-checkout"
        (gt1_checkout / ".git").mkdir(parents=True)
        (gt1_checkout / ".git" / "config").write_text(
            f'[remote "origin"]\n\turl = {gt1.base_url}/org/shared.git\n',
            encoding="utf-8",
        )
        clear_binding_caches()
        s2 = standalone_bound_fetch(
            "org/shared", 1, "gitea", gt2.base_url,
            cwd=gt1_checkout, home=mhome, worktrees_home=mwt,
        )
        assert s1.head_sha == "sha-one" and s2.head_sha == "sha-two"
        assert seen_one and all(a == gitea_token_auth_header("secret-one") for a in seen_one)
        assert seen_two and all(a == gitea_token_auth_header("secret-two") for a in seen_two)
    finally:
        clear_binding_caches()
        gt1.close()
        gt2.close()

    # 5. Production serve_governed and _serve_legacy wire standalone GitHub driver without agent-worktrees.
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    direct_calls: list[tuple[str, int, str, str]] = []

    def _stub_direct(repo: str, num: int, proto: str, api: str = "") -> PRSnapshot:
        direct_calls.append((repo, num, proto, api))
        return PRSnapshot(pr_state="open", head_sha="prod-direct", provider=proto)

    monkeypatch.setattr("agent_pull_requests.protocol_drivers.standalone_bound_fetch", _stub_direct)

    captured_governed: dict[str, Any] = {}

    def _capture_passive(_inv: Any, _args: Any, **kw: Any) -> int:
        captured_governed.update(kw)
        return 0

    monkeypatch.setattr(watch_entry, "serve_passive", _capture_passive)
    gov_state = tmp_path / "gov-state"
    gov_state.mkdir()
    fake_inv = SimpleNamespace(fresh_installation=lambda: SimpleNamespace(state_root=gov_state))
    rc_gov = master_cli.serve_governed(
        fake_inv,
        argparse.Namespace(passive_instance="inst-1", poll_interval=30.0),
        fetch=None,
        native_fetch=lambda _r, _n, _c: PRSnapshot(),
    )
    assert rc_gov == 0
    assert captured_governed["fetch"]("octo/gov", 1).head_sha == "prod-direct"
    assert captured_governed["bound_fetch"]("octo/gov", 2, "github", "").head_sha == "prod-direct"

    captured_legacy: dict[str, Any] = {}

    def _capture_isolated(_r: Any, **kw: Any) -> int:
        captured_legacy.update(kw)
        return 0

    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(tmp_path / "legacy-state"))
    monkeypatch.setattr(watch_transition_fresh, "bootstrap_fresh_isolated_root", lambda _r: None)
    monkeypatch.setattr(watch_transition_active, "preflight_watch_state", lambda _r: "active")
    monkeypatch.setattr(watch_transition_active, "serve_active_isolated", _capture_isolated)
    rc_leg = cli_main._serve_legacy(argparse.Namespace(poll_interval=30.0))
    assert rc_leg == 0
    assert captured_legacy["fetch"]("octo/leg", 3).head_sha == "prod-direct"
    assert captured_legacy["bound_fetch"]("octo/leg", 4, "github", "").head_sha == "prod-direct"
    assert direct_calls == [
        ("octo/gov", 1, "github", ""),
        ("octo/gov", 2, "github", ""),
        ("octo/leg", 3, "github", ""),
        ("octo/leg", 4, "github", ""),
    ]

    # 6. Ambient Azure DevOps PAT & AAD tokens must NOT reach unmatched or untrusted endpoints.
    monkeypatch.setenv("AZURE_DEVOPS_EXT_PAT", "ambient-host-pat")
    aad_calls = 0

    def _counting_aad() -> str:
        nonlocal aad_calls
        aad_calls += 1
        return "ambient-aad-tok"

    monkeypatch.setattr("agent_pull_requests.protocol_base._az_aad_access_token", _counting_aad)
    with pytest.raises(ProtocolError, match="unmatched or untrusted endpoint"):
        resolve_driver_token(
            ResolvedRepoConfig(
                repo="Proj/Repo", protocol="azure-devops", perspective="author",
                api_base="https://untrusted.example.test/org", source="inrepo",
            ),
        )
    with pytest.raises(ProtocolError, match="unmatched or untrusted endpoint"):
        resolve_driver_token(
            ResolvedRepoConfig(
                repo="Proj/Repo", protocol="azure-devops", perspective="author",
                api_base="https://dev.azure.com/unmatched-org", source="inferred",
            ),
        )
    monkeypatch.delenv("AZURE_DEVOPS_EXT_PAT", raising=False)
    with pytest.raises(ProtocolError, match="unmatched or untrusted endpoint"):
        resolve_driver_token(
            ResolvedRepoConfig(
                repo="Proj/Repo", protocol="azure-devops", perspective="author",
                api_base="https://dev.azure.com/unmatched-org", source="inferred",
            ),
        )
    assert aad_calls == 0
    # Bound ADO repo on trusted dev.azure.com may use AAD fallback cleanly.
    bound_ado_tok = resolve_driver_token(
        ResolvedRepoConfig(
            repo="Proj/Repo", protocol="azure-devops", perspective="author",
            api_base="https://dev.azure.com/trusted-org", source="inrepo",
        ),
    )
    assert bound_ado_tok.value == "ambient-aad-tok" and bound_ado_tok.auth_kind == "bearer"

    # 7. Global Gitea credentials must NOT leak into a GitHub subscription at the same endpoint.
    clear_binding_caches()
    gh_home = tmp_path / "gitea-global-home"
    gh_wt = gh_home / ".agent-worktrees"
    gh_wt.mkdir(parents=True)
    (gh_wt / "config.yaml").write_text(
        "pr:\n  provider: gitea\n  api_base: https://shared.example.test\n  token_env: GITEA_GLOBAL_TOK\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GITEA_GLOBAL_TOK", "gt-global-secret")
    from agent_pull_requests.protocol_drivers import _config_for_binding

    isolated_gh = _config_for_binding(
        "org/unreg", "github", "https://shared.example.test", home=gh_home, worktrees_home=gh_wt,
    )
    assert isolated_gh.token_env == "" and isolated_gh.token_command == ""
    clear_binding_caches()


def test_review_round3_ado_iteration_statuses_and_github_identity_verification() -> None:
    from agent_pull_requests.protocol_base import verify_github_token_identity

    # 1. GitHub /user identity check accepts matching login and refuses mismatched login.
    user_login = {"login": "expected-user"}

    def _gh_user_handler(
        method: str, path: str, _headers: dict[str, str], _raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if method == "GET" and path == "/api/v3/user":
            return _json_resp(200, {"login": user_login["login"]})
        return _json_resp(404, {})

    gh_srv = _LoopbackServer(_gh_user_handler)
    try:
        verify_github_token_identity("tok-ok", expected_login="expected-user", api_base=gh_srv.base_url)
        user_login["login"] = "wrong-user"
        with pytest.raises(ProtocolError, match="identity mismatch"):
            verify_github_token_identity("tok-bad", expected_login="expected-user", api_base=gh_srv.base_url)
    finally:
        gh_srv.close()

    # 2. ADO statuses filter to latest iteration and retain only the latest update per (genre, name).
    iter_mode = {"latest": 2}

    def _ado_iter_handler(
        method: str, path: str, _headers: dict[str, str], _raw: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if method == "GET" and path.endswith("/pullRequests/30?api-version=7.1"):
            return _json_resp(200, {
                "pullRequestId": 30, "status": "active", "mergeStatus": "succeeded",
                "lastMergeSourceCommit": {"commitId": "sha30"},
                "repository": {"name": "Repo", "project": {"name": "Proj"}},
            })
        if method == "GET" and path.endswith("/pullRequests/30/iterations?api-version=7.1"):
            return _json_resp(200, {"value": [{"id": 1}, {"id": iter_mode["latest"]}]})
        if method == "GET" and path.endswith("/pullRequests/30/statuses?api-version=7.1"):
            return _json_resp(200, {"value": [
                # Iteration 1 failure & success should both be ignored once iteration 2 is current.
                {"id": 1, "iterationId": 1, "state": "failed", "creationDate": "2026-12-16T09:00:00Z", "context": {"genre": "ci", "name": "old-only"}},
                # Iteration 2: initial failure superseded by later success for the same context.
                {"id": 2, "iterationId": 2, "state": "failed", "creationDate": "2026-12-16T10:00:00Z", "context": {"genre": "ci", "name": "build"}},
                {"id": 3, "iterationId": 2, "state": "succeeded", "creationDate": "2026-12-16T10:05:00Z", "context": {"genre": "ci", "name": "build"}},
            ]})
        return _json_resp(404, {})

    ado_srv = _LoopbackServer(_ado_iter_handler)
    try:
        cfg = ResolvedRepoConfig(repo="Proj/Repo", protocol="azure-devops", perspective="author", api_base=ado_srv.base_url)
        tok = ResolvedToken(value="ado-pat", auth_kind="basic-pat")
        drv = AzureDevOpsProtocolDriver()

        snap = drv.get_snapshot("Proj/Repo", 30, config=cfg, token=tok)
        assert snap.checks_state == "success"
        checks = drv.get_checks("Proj/Repo", 30, config=cfg, token=tok)
        assert checks["state"] == "success"
        assert [c["name"] for c in checks["checks"]] == ["ci/build"]

        # Head advances to iteration 3 with no iteration-3 statuses yet -> NOT falsely marked success!
        iter_mode["latest"] = 3
        snap_new = drv.get_snapshot("Proj/Repo", 30, config=cfg, token=tok)
        assert snap_new.checks_state == ""
    finally:
        ado_srv.close()
