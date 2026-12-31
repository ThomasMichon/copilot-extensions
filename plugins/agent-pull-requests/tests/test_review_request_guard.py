"""Tests for reviewer login normalization, duplicate same-head review guard, and consent eligibility."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from agent_pull_requests.protocol_base import ResolvedToken
from agent_pull_requests.protocol_gitea import GiteaProtocolDriver
from agent_pull_requests.protocol_github import GitHubProtocolDriver
from agent_pull_requests.repo_config import ResolvedRepoConfig
from agent_pull_requests.review_request_guard import normalize_reviewer_login, reviewer_logins_match
from agent_pull_requests.standalone_create_merge import _check_merge_eligibility


class _LoopbackServer:
    def __init__(self, handler_fn: Any) -> None:
        self.calls: list[tuple[str, str, bytes]] = []
        outer = self

        class _ReqHandler(BaseHTTPRequestHandler):
            def _dispatch(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b""
                outer.calls.append((method, self.path, raw))
                code, body = handler_fn(method, self.path, raw)
                data = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                self._dispatch("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._dispatch("POST")

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _ReqHandler)
        self.base_url = f"http://127.0.0.1:{self._srv.server_address[1]}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


def test_normalize_and_match_reviewer_logins() -> None:
    assert normalize_reviewer_login("agent:reviewer-bot") == "reviewer-bot"
    assert normalize_reviewer_login("AGENT: Reviewer-Bot ") == "Reviewer-Bot"
    assert normalize_reviewer_login("copilot") == "copilot"
    assert reviewer_logins_match("copilot-pull-request-reviewer", "copilot-pull-request-reviewer[bot]")
    assert reviewer_logins_match("agent:reviewer-bot", "reviewer-bot")
    assert not reviewer_logins_match("other-reviewer", "reviewer-bot")


def test_gitea_request_review_strips_agent_prefix_and_blocks_duplicate_same_head() -> None:
    reviews_state: list[dict[str, Any]] = []
    posted_reviewers: list[list[str]] = []

    def _handler(method: str, path: str, raw: bytes) -> tuple[int, Any]:
        if method == "GET" and path == "/api/v1/repos/org/app/pulls/12":
            return 200, {"number": 12, "head": {"sha": "head_sha_current"}}
        if method == "GET" and path.startswith("/api/v1/repos/org/app/pulls/12/reviews"):
            return (200, reviews_state) if "page=1" in path else (200, [])
        if method == "POST" and path == "/api/v1/repos/org/app/pulls/12/requested_reviewers":
            payload = json.loads(raw.decode("utf-8"))
            posted_reviewers.append(list(payload["reviewers"]))
            return 201, {"requested_reviewers": payload["reviewers"]}
        return 404, {"message": f"unexpected {method} {path}"}

    srv = _LoopbackServer(_handler)
    try:
        cfg = ResolvedRepoConfig(
            repo="org/app", protocol="gitea", perspective="author",
            api_base=srv.base_url, reviewer="agent:reviewer-bot",
        )
        tok = ResolvedToken(value="tok", auth_kind="token")
        drv = GiteaProtocolDriver()

        # 1. No review on current head -> strips `agent:` prefix and requests `reviewer-bot`.
        reviews_state[:] = [
            {"id": 1, "state": "REQUEST_CHANGES", "commit_id": "older_sha", "dismissed": False, "stale": True, "user": {"login": "reviewer-bot"}},
        ]
        ok_res = drv.request_review("org/app", 12, config=cfg, token=tok)
        assert ok_res["requested"] is True
        assert ok_res["reviewer"] == "reviewer-bot"
        assert posted_reviewers == [["reviewer-bot"]]

        # 2. Active APPROVED review on current head -> pushes back without POSTing.
        reviews_state[:] = [
            {"id": 2, "state": "APPROVED", "commit_id": "head_sha_current", "official": True, "dismissed": False, "stale": False, "user": {"login": "reviewer-bot"}},
        ]
        blocked = drv.request_review("org/app", 12, reviewer="agent:reviewer-bot", config=cfg, token=tok)
        assert blocked["requested"] is False
        assert blocked["already_reviewed"] is True
        assert blocked["existing_review_state"] == "APPROVED"
        assert "head_sha_cur" in blocked["detail"]
        assert len(posted_reviewers) == 1

        # 3. Dismissed review on current head does NOT block re-requesting.
        reviews_state[:] = [
            {"id": 3, "state": "APPROVED", "commit_id": "head_sha_current", "dismissed": True, "stale": False, "user": {"login": "reviewer-bot"}},
        ]
        re_ok = drv.request_review("org/app", 12, config=cfg, token=tok)
        assert re_ok["requested"] is True
        assert len(posted_reviewers) == 2
    finally:
        srv.close()


def test_github_request_review_blocks_duplicate_same_head() -> None:
    posted_reviewers: list[list[str]] = []

    def _handler(method: str, path: str, raw: bytes) -> tuple[int, Any]:
        if method == "POST" and path == "/api/graphql":
            return 200, {"data": {"repository": {"pullRequest": {
                "headRefOid": "gh_head_abc123",
                "reviews": {"nodes": [{
                    "state": "COMMENTED",
                    "commit": {"oid": "gh_head_abc123"},
                    "author": {"login": "copilot-pull-request-reviewer"},
                }]},
            }}}}
        if method == "POST" and path.endswith("/requested_reviewers"):
            posted_reviewers.append(json.loads(raw.decode("utf-8"))["reviewers"])
            return 201, {"requested_reviewers": []}
        return 404, {"message": f"unexpected {method} {path}"}

    srv = _LoopbackServer(_handler)
    try:
        cfg = ResolvedRepoConfig(
            repo="octo/demo", protocol="github", perspective="author",
            api_base=srv.base_url, reviewer="copilot",
        )
        tok = ResolvedToken(value="gh-tok", auth_kind="bearer")
        drv = GitHubProtocolDriver()

        blocked = drv.request_review("octo/demo", 7, config=cfg, token=tok)
        assert blocked["requested"] is False
        assert blocked["already_reviewed"] is True
        assert blocked["existing_review_state"] == "COMMENTED"
        assert posted_reviewers == []

        # Requesting a *different* reviewer on the same head still succeeds.
        other = drv.request_review("octo/demo", 7, reviewer="human-reviewer", config=cfg, token=tok)
        assert other["requested"] is True
        assert posted_reviewers == [["human-reviewer"]]
    finally:
        srv.close()


def test_github_request_review_paginates_past_first_page_to_detect_existing_review() -> None:
    posted_reviewers: list[list[str]] = []
    seen_cursors: list[str | None] = []

    def _handler(method: str, path: str, raw: bytes) -> tuple[int, Any]:
        if method == "POST" and path == "/api/graphql":
            req = json.loads(raw.decode("utf-8"))
            cursor = (req.get("variables") or {}).get("cursor")
            seen_cursors.append(cursor)
            if cursor is None:
                return 200, {"data": {"repository": {"pullRequest": {
                    "headRefOid": "gh_head_paged",
                    "reviews": {
                        "pageInfo": {"hasNextPage": True, "endCursor": "cursor-page-2"},
                        "nodes": [{
                            "state": "COMMENTED",
                            "commit": {"oid": "gh_head_paged"},
                            "author": {"login": "other-reviewer"},
                        }],
                    },
                }}}}
            return 200, {"data": {"repository": {"pullRequest": {
                "headRefOid": "gh_head_paged",
                "reviews": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{
                        "state": "APPROVED",
                        "commit": {"oid": "gh_head_paged"},
                        "author": {"login": "copilot-pull-request-reviewer"},
                    }],
                },
            }}}}
        if method == "POST" and path.endswith("/requested_reviewers"):
            posted_reviewers.append(json.loads(raw.decode("utf-8"))["reviewers"])
            return 201, {"requested_reviewers": []}
        return 404, {"message": f"unexpected {method} {path}"}

    srv = _LoopbackServer(_handler)
    try:
        cfg = ResolvedRepoConfig(
            repo="octo/demo", protocol="github", perspective="author",
            api_base=srv.base_url, reviewer="copilot",
        )
        tok = ResolvedToken(value="gh-tok", auth_kind="bearer")
        drv = GitHubProtocolDriver()

        blocked = drv.request_review("octo/demo", 8, config=cfg, token=tok)
        assert seen_cursors == [None, "cursor-page-2"]
        assert blocked["requested"] is False
        assert blocked["already_reviewed"] is True
        assert blocked["existing_review_state"] == "APPROVED"
        assert posted_reviewers == []
    finally:
        srv.close()


@pytest.mark.parametrize("decision", ["", "COMMENTED", "CHANGES_REQUESTED", "APPROVED"])
def test_consent_mode_never_requires_approval_or_review_status(decision: str) -> None:
    cfg = ResolvedRepoConfig(
        repo="org/app", protocol="gitea", perspective="author",
        default_branch="master", automerge_label="auto-merge",
        approval_required=True, review_blocking=True,
    )
    status = {
        "state": "OPEN", "isDraft": False, "title": "Fix widget",
        "labels": [], "baseRefName": "master", "mergeable": "MERGEABLE",
        "headRefOid": "abc123", "reviewDecision": decision,
        "approval_stale": True, "approval_head_verified": False,
    }
    eligible, reason, sha = _check_merge_eligibility(
        status, config=cfg, immediate_merge=False, consent_mode=True,
    )
    assert eligible is True, reason
    assert sha == "abc123"

    # Immediate --now merge still requires non-stale head-verified approval.
    imm_ok, _imm_reason, _ = _check_merge_eligibility(
        status, config=cfg, immediate_merge=True, consent_mode=False,
    )
    assert imm_ok is False
