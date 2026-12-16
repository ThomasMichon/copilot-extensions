"""End-to-end tests for standalone in-process GitHub, Gitea, and Azure DevOps drivers."""

from __future__ import annotations

import base64
import json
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
            return _json_resp(200, [
                {"id": 1, "state": "REQUEST_CHANGES", "user": {"login": "rev1"}, "commit_id": "old", "dismissed": False},
                {"id": 2, "state": "APPROVED", "user": {"login": "rev1"}, "commit_id": "gtsha1", "dismissed": False},
            ])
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
        if method == "GET" and path == f"{base_prefix}/15/iterations/1/changes?api-version=7.1":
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
