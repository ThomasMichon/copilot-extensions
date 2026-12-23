"""Tests for PR 4 reviewer writes: inline comments, thread replies, batch
``--comments-file``, all five native ADO votes, ADO thread resolution statuses,
peer-mode flag refusal, refresh hints, and real validating ``--dry-run``."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests import (
    protocol_azure_devops,
    protocol_base,
    standalone_mutations,
)
from agent_pull_requests.protocol_azure_devops import AzureDevOpsProtocolDriver
from agent_pull_requests.protocol_base import (
    SHADOW_ONLY_ENV,
    SHADOW_ONLY_ERROR_CODE,
    ProtocolError,
    ResolvedToken,
    ShadowOnlyMutationBlockedError,
)
from agent_pull_requests.protocol_gitea import GiteaProtocolDriver
from agent_pull_requests.protocol_github import GitHubProtocolDriver
from agent_pull_requests.protocol_review_writes import (
    MAX_COMMENTS_FILE_BYTES,
    MAX_REVIEW_INLINE_COMMENTS,
    load_review_comments_file,
)
from agent_pull_requests.repo_config import ResolvedRepoConfig

HEAD_SHA = "a" * 40
STALE_SHA = "b" * 40


class _LoopbackServer:
    def __init__(self, handler_fn: Any) -> None:
        self._fn = handler_fn

        class _H(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                status, body = handler_fn(self.command, self.path, raw, dict(self.headers))
                encoded = json.dumps(body).encode("utf-8") if isinstance(body, (dict, list)) else body
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            do_GET = _handle
            do_POST = _handle
            do_PUT = _handle
            do_PATCH = _handle
            do_DELETE = _handle

        self._srv = HTTPServer(("127.0.0.1", 0), _H)
        self.base_url = f"http://127.0.0.1:{self._srv.server_port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


def _isolate_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state_root = tmp_path / "state"
    state_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGENT_PULL_REQUESTS_STATE_ROOT", str(state_root))
    monkeypatch.setenv("AGENT_PULL_REQUESTS_DISABLE_WATCH_AUTOSTART", "1")
    monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
    monkeypatch.setattr(cli, "_state_root", lambda: state_root)
    return state_root


def test_ado_inline_comments_thread_replies_all_five_votes_and_thread_statuses() -> None:
    calls: list[tuple[str, str, Any]] = []

    def handler(method: str, path: str, raw: bytes, _headers: dict[str, str]) -> tuple[int, Any]:
        payload = json.loads(raw.decode("utf-8")) if raw else None
        calls.append((method, path, payload))
        if method == "GET" and "/_apis/connectionData" in path:
            return 200, {"authenticatedUser": {"id": "reviewer-guid-1"}}
        if method == "GET" and "/pullRequests/15?" in path:
            return 200, {
                "pullRequestId": 15,
                "status": "active",
                "title": "Sample PR",
                "lastMergeSourceCommit": {"commitId": HEAD_SHA},
                "repository": {"name": "Repo", "project": {"name": "Proj"}},
            }
        if method == "GET" and "/threads/77?" in path:
            return 200, {"id": 77, "status": "active"}
        if method == "POST" and "/threads/77/comments?" in path:
            assert isinstance(payload, dict)
            return 201, {"id": 502, "content": payload["content"]}
        if method == "POST" and "/threads?" in path:
            return 201, {"id": 100 + len(calls)}
        if method == "PUT" and "/reviewers/reviewer-guid-1?" in path:
            assert isinstance(payload, dict)
            return 200, {"id": "reviewer-guid-1", "vote": payload["vote"]}
        if method == "PATCH" and "/threads/77?" in path:
            assert isinstance(payload, dict)
            return 200, {"id": 77, "status": payload["status"]}
        return 404, {"message": f"unexpected {method} {path}"}

    srv = _LoopbackServer(handler)
    try:
        cfg = ResolvedRepoConfig(
            repo="Proj/Repo",
            protocol="azure-devops",
            perspective="reviewer",
            api_base=srv.base_url,
        )
        tok = ResolvedToken(value="ado-pat", auth_kind="basic-pat")
        drv = AzureDevOpsProtocolDriver()

        # 1. Inline comment on RIGHT side (multi-line) and LEFT side (single-line).
        inline_r = drv.post_comment(
            "Proj/Repo", 15, "Check bounds", path="src/app.py", line=10, end_line=14, side="RIGHT",
            config=cfg, token=tok,
        )
        assert inline_r["mode"] == "inline"
        assert inline_r["path"] == "/src/app.py"
        assert inline_r["line"] == 10 and inline_r["end_line"] == 14 and inline_r["side"] == "RIGHT"
        assert calls[-1][2]["threadContext"] == {
            "filePath": "/src/app.py",
            "rightFileStart": {"line": 10, "offset": 1},
            "rightFileEnd": {"line": 14, "offset": 1},
        }

        inline_l = drv.post_comment(
            "Proj/Repo", 15, "Old code issue", path="/src/old.py", line=3, side="LEFT",
            config=cfg, token=tok,
        )
        assert inline_l["side"] == "LEFT"
        assert calls[-1][2]["threadContext"] == {
            "filePath": "/src/old.py",
            "leftFileStart": {"line": 3, "offset": 1},
            "leftFileEnd": {"line": 3, "offset": 1},
        }

        # 2. Thread reply uses POST /threads/{id}/comments with parentCommentId=1.
        reply = drv.post_comment("Proj/Repo", 15, "Addressed!", thread_id="77", config=cfg, token=tok)
        assert reply["mode"] == "reply" and reply["thread_id"] == "77" and reply["comment_id"] == "502"
        assert calls[-1][2] == {"content": "Addressed!", "parentCommentId": 1, "commentType": 1}

        # 3. All 5 native ADO votes + COMMENTED (no vote PUT).
        vote_cases = [
            ("APPROVED", "APPROVED", 10),
            ("APPROVED_WITH_SUGGESTIONS", "APPROVED_WITH_SUGGESTIONS", 5),
            ("NO_VOTE", "NO_VOTE", 0),
            ("WAITING_FOR_AUTHOR", "WAITING_FOR_AUTHOR", -5),
            ("CHANGES_REQUESTED", "CHANGES_REQUESTED", -5),
            ("REJECTED", "REJECTED", -10),
        ]
        for raw_event, expected_state, expected_vote in vote_cases:
            res = drv.submit_review("Proj/Repo", 15, event=raw_event, config=cfg, token=tok)
            assert res["state"] == expected_state and res["vote"] == expected_vote
            assert calls[-1][0] == "PUT" and calls[-1][2] == {"vote": expected_vote}

        put_count_before = sum(1 for m, _, _ in calls if m == "PUT")
        commented = drv.submit_review(
            "Proj/Repo", 15, event="COMMENTED",
            comments=({"path": "src/b.py", "line": 2, "end_line": 5, "side": "LEFT", "body": "note"},),
            config=cfg, token=tok,
        )
        assert commented["state"] == "COMMENTED" and commented["vote"] is None
        assert sum(1 for m, _, _ in calls if m == "PUT") == put_count_before
        assert calls[-1][2]["threadContext"]["leftFileEnd"] == {"line": 5, "offset": 1}

        # 4. All 4 ADO thread resolution statuses + reopen.
        for cli_status, wire_status in (
            (None, "fixed"),
            ("fixed", "fixed"),
            ("closed", "closed"),
            ("wontfix", "wontFix"),
            ("bydesign", "byDesign"),
        ):
            r = drv.set_thread_resolved(
                "Proj/Repo", 15, "77", resolved=True, resolution_status=cli_status, config=cfg, token=tok,
            )
            assert r["status"] == wire_status and r["is_resolved"] is True
            assert calls[-1][2] == {"status": wire_status}

        reopened = drv.set_thread_resolved("Proj/Repo", 15, "77", resolved=False, config=cfg, token=tok)
        assert reopened["status"] == "active" and reopened["is_resolved"] is False
    finally:
        srv.close()


def test_github_and_gitea_inline_comments_replies_and_vote_restrictions() -> None:
    gh_calls: list[tuple[str, str, Any]] = []

    def gh_handler(method: str, path: str, raw: bytes, _headers: dict[str, str]) -> tuple[int, Any]:
        payload = json.loads(raw.decode("utf-8")) if raw else None
        gh_calls.append((method, path, payload))
        if path.endswith("/graphql"):
            query = str((payload or {}).get("query") or "")
            tid = str(((payload or {}).get("variables") or {}).get("threadId") or "")
            if "node(id: $threadId)" in query:
                if tid == "PRRT_FOREIGN":
                    return 200, {"data": {"node": {"id": tid, "pullRequest": {"number": 99, "repository": {"nameWithOwner": "other/repo"}}}}}
                return 200, {"data": {"node": {"id": tid, "pullRequest": {"number": 9, "repository": {"nameWithOwner": "octo/demo"}}}}}
            if "addPullRequestReviewThreadReply" in query:
                return 200, {"data": {"addPullRequestReviewThreadReply": {"comment": {"id": "PRRC_5", "url": "https://github.com/octo/demo/pull/9#r5"}}}}
            if "resolveReviewThread" in query:
                return 200, {"data": {"resolveReviewThread": {"thread": {"id": tid, "isResolved": True}}}}
        if method == "POST" and "/pulls/9/reviews" in path:
            return 200, {"id": 88, "html_url": "https://github.com/octo/demo/pull/9#pullrequestreview-88"}
        return 404, {"message": f"unexpected {method} {path}"}

    gt_calls: list[tuple[str, str, Any]] = []

    def gt_handler(method: str, path: str, raw: bytes, _headers: dict[str, str]) -> tuple[int, Any]:
        payload = json.loads(raw.decode("utf-8")) if raw else None
        gt_calls.append((method, path, payload))
        if method == "POST" and "/pulls/4/reviews" in path:
            return 201, {"id": 301}
        return 404, {"message": f"unexpected {method} {path}"}

    gh_srv = _LoopbackServer(gh_handler)
    gt_srv = _LoopbackServer(gt_handler)
    try:
        gh_cfg = ResolvedRepoConfig(repo="octo/demo", protocol="github", perspective="reviewer", api_base=gh_srv.base_url)
        gh_tok = ResolvedToken(value="gh-tok", auth_kind="bearer")
        gh = GitHubProtocolDriver()

        # Multi-line GitHub inline comment translates to start_line/start_side + line/side.
        res_inline = gh.post_comment(
            "octo/demo", 9, "Consider helper", path="pkg/mod.py", line=12, end_line=18, side="RIGHT",
            commit_sha=HEAD_SHA, config=gh_cfg, token=gh_tok,
        )
        assert res_inline["mode"] == "inline" and res_inline["review_id"] == "88"
        review_req = gh_calls[-1][2]
        assert review_req["event"] == "COMMENT"
        assert review_req["commit_id"] == HEAD_SHA
        assert review_req["comments"] == [{
            "path": "pkg/mod.py",
            "body": "Consider helper",
            "start_line": 12,
            "start_side": "RIGHT",
            "line": 18,
            "side": "RIGHT",
        }]

        # GitHub thread reply checks ownership then calls addPullRequestReviewThreadReply.
        res_reply = gh.post_comment("octo/demo", 9, "Fixed!", thread_id="PRRT_OK", config=gh_cfg, token=gh_tok)
        assert res_reply["mode"] == "reply" and res_reply["comment_id"] == "PRRC_5"

        # Foreign GitHub thread reply is refused before mutating.
        calls_before = len(gh_calls)
        with pytest.raises(ProtocolError, match="does not belong"):
            gh.post_comment("octo/demo", 9, "Oops", thread_id="PRRT_FOREIGN", config=gh_cfg, token=gh_tok)
        assert len(gh_calls) == calls_before + 1  # owner query only, no reply mutation

        # Non-fixed --status on GitHub is refused.
        with pytest.raises(ProtocolError, match="does not support --status"):
            gh.set_thread_resolved("octo/demo", 9, "PRRT_OK", resolved=True, resolution_status="bydesign", config=gh_cfg, token=gh_tok)

        # Gitea single-line inline works (new_position / old_position); multi-line and thread reply fail cleanly.
        gt_cfg = ResolvedRepoConfig(repo="org/app", protocol="gitea", perspective="reviewer", api_base=gt_srv.base_url)
        gt_tok = ResolvedToken(value="gt-tok", auth_kind="token")
        gt = GiteaProtocolDriver()

        gt_res = gt.post_comment("org/app", 4, "Nit", path="a.py", line=7, side="LEFT", config=gt_cfg, token=gt_tok)
        assert gt_res["mode"] == "inline" and gt_res["review_id"] == "301"
        assert gt_calls[-1][2]["comments"] == [{"path": "a.py", "body": "Nit", "old_position": 7}]

        with pytest.raises(ProtocolError, match="multi-line"):
            gt.post_comment("org/app", 4, "Span", path="a.py", line=7, end_line=9, config=gt_cfg, token=gt_tok)
        with pytest.raises(ProtocolError, match="per-thread replies"):
            gt.post_comment("org/app", 4, "Hi", thread_id="12", config=gt_cfg, token=gt_tok)
    finally:
        gh_srv.close()
        gt_srv.close()


def test_comments_file_validation_sanitization_and_bounds(tmp_path: Path) -> None:
    good = tmp_path / "comments.json"
    good.write_text(json.dumps([
        {"path": "src/a.py", "line": 4, "end_line": 6, "side": "left", "body": "Ping @alice on this"},
    ]), encoding="utf-8")
    loaded = load_review_comments_file(str(good), allow_mentions=False)
    assert len(loaded) == 1
    assert loaded[0] == {
        "path": "src/a.py", "line": 4, "end_line": 6, "side": "LEFT", "body": "Ping `@alice` on this",
    }
    loaded_raw = load_review_comments_file(str(good), allow_mentions=True)
    assert loaded_raw[0]["body"] == "Ping @alice on this"

    # @copilot rejected even with allow_mentions=True.
    bad_mention = tmp_path / "copilot.json"
    bad_mention.write_text(json.dumps([{"path": "a.py", "line": 1, "body": "ask @copilot"}]), encoding="utf-8")
    with pytest.raises(ValueError, match="@copilot"):
        load_review_comments_file(str(bad_mention), allow_mentions=True)

    # Path traversal, unknown key, end_line < line, >MAX count, >MAX bytes all fail closed.
    for name, content, pattern in (
        ("trav.json", json.dumps([{"path": "../secret.py", "line": 1, "body": "x"}]), "traversal"),
        ("extra.json", json.dumps([{"path": "a.py", "line": 1, "body": "x", "bogus": 1}]), "unsupported key"),
        ("span.json", json.dumps([{"path": "a.py", "line": 5, "end_line": 3, "body": "x"}]), "end-line"),
        ("notlist.json", json.dumps({"path": "a.py"}), "JSON array"),
        (
            "toomany.json",
            json.dumps([{"path": "a.py", "line": 1, "body": "x"}] * (MAX_REVIEW_INLINE_COMMENTS + 1)),
            "maximum comment count",
        ),
    ):
        p = tmp_path / name
        p.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError, match=pattern):
            load_review_comments_file(str(p))

    huge = tmp_path / "huge.json"
    huge.write_bytes(b" " * (MAX_COMMENTS_FILE_BYTES + 1))
    with pytest.raises(ValueError, match="maximum size"):
        load_review_comments_file(str(huge))


def test_ado_validating_dry_run_and_shadow_only_and_refresh_hints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _isolate_cli(tmp_path, monkeypatch)
    mutating_calls: list[tuple[str, str]] = []
    all_calls: list[tuple[str, str, Any]] = []

    def handler(method: str, path: str, raw: bytes, _headers: dict[str, str]) -> tuple[int, Any]:
        payload = json.loads(raw.decode("utf-8")) if raw else None
        all_calls.append((method, path, payload))
        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            mutating_calls.append((method, path))
        if method == "GET" and "/_apis/connectionData" in path:
            return 200, {"authenticatedUser": {"id": "reviewer-guid-dry"}}
        if method == "GET" and "/pullRequests/15?" in path:
            return 200, {
                "pullRequestId": 15,
                "status": "active",
                "title": "Dry-run PR",
                "lastMergeSourceCommit": {"commitId": HEAD_SHA},
                "lastMergeTargetCommit": {"commitId": "c" * 40},
                "sourceRefName": "refs/heads/feat",
                "targetRefName": "refs/heads/main",
                "repository": {"name": "Repo", "project": {"name": "Proj"}},
            }
        if method == "GET" and "/iterations?" in path:
            return 200, {"value": [{"id": 1, "sourceRefCommit": {"commitId": HEAD_SHA}, "targetRefCommit": {"commitId": "c" * 40}}]}
        if method == "GET" and "/threads/77?" in path:
            return 200, {"id": 77, "status": "active"}
        if method == "POST" and "/threads/77/comments?" in path:
            return 201, {"id": 601}
        if method == "POST" and "/threads?" in path:
            return 201, {"id": 602}
        if method == "PUT" and "/reviewers/" in path:
            assert isinstance(payload, dict)
            return 200, {"id": "reviewer-guid-dry", "vote": payload["vote"]}
        if method == "PATCH" and "/threads/77?" in path:
            assert isinstance(payload, dict)
            return 200, {"id": 77, "status": payload["status"]}
        return 404, {"message": f"unexpected {method} {path}"}

    srv = _LoopbackServer(handler)
    refresh_hints: list[tuple[str, int]] = []
    monkeypatch.setattr(
        standalone_mutations,
        "notify_master_refresh_hint",
        lambda repo, number, **_kw: refresh_hints.append((repo, number)),
    )
    monkeypatch.setattr(
        protocol_azure_devops,
        "resolve_driver_token",
        lambda _cfg: ResolvedToken(value="ado-pat", auth_kind="basic-pat"),
    )
    try:
        base_flags = [
            "--repo", "Proj/Repo", "--number", "15",
            "--protocol", "azure-devops", "--api-base", srv.base_url,
        ]
        comments_file = tmp_path / "batch.json"
        comments_file.write_text(
            json.dumps([{"path": "src/x.py", "line": 10, "end_line": 12, "body": "Fix @owner"}]),
            encoding="utf-8",
        )

        # 1. comment --dry-run (inline + expected-head match) -> exit 0, ZERO mutating HTTP.
        rc = cli.main([
            "comment", *base_flags, "--path", "src/x.py", "--line", "5", "--end-line", "7",
            "--body", "Check @alice", "--expected-head", HEAD_SHA, "--dry-run", "--json",
        ])
        assert rc == 0
        plan = json.loads(capsys.readouterr().out)
        assert plan["dry_run"] is True
        step = plan["steps"][0]
        assert step["mode"] == "inline"
        assert step["prerequisites"]["credentials_verified"] is True
        assert step["prerequisites"]["expected_head_ok"] is True
        assert "`@alice`" in step["planned_payload"]["body"]["comments"][0]["content"]
        assert step["planned_payload"]["body"]["threadContext"]["rightFileEnd"] == {"line": 7, "offset": 1}

        # 2. comment --dry-run with mismatched --expected-head -> exit 2, dry_run error envelope.
        rc = cli.main([
            "comment", *base_flags, "--body", "hi", "--expected-head", STALE_SHA, "--dry-run", "--json",
        ])
        assert rc == 2
        err = json.loads(capsys.readouterr().out)
        assert err["ok"] is False and err["dry_run"] is True and "head SHA mismatch" in err["error"]

        # 3. comment --thread 77 --dry-run verifies thread exists read-only.
        rc = cli.main(["comment", *base_flags, "--thread", "77", "--body", "reply", "--dry-run", "--json"])
        assert rc == 0
        plan = json.loads(capsys.readouterr().out)
        assert plan["steps"][0]["prerequisites"]["thread_verified"] is True
        assert plan["steps"][0]["prerequisites"]["thread_status"] == "active"

        # 4. review --approve-with-suggestions --comments-file --dry-run validates identity & batch comments.
        rc = cli.main([
            "review", *base_flags, "--approve-with-suggestions",
            "--body", "Looks solid", "--comments-file", str(comments_file),
            "--expected-head", HEAD_SHA, "--dry-run", "--json",
        ])
        assert rc == 0
        plan = json.loads(capsys.readouterr().out)
        step = plan["steps"][0]
        assert step["event"] == "APPROVED_WITH_SUGGESTIONS" and step["vote"] == 5
        assert step["inline_comment_count"] == 1
        assert step["prerequisites"]["reviewer_identity_verified"] is True
        assert "`@owner`" in step["planned_payload"]["inline_threads"][0]["comments"][0]["content"]

        # 5. resolve-thread --status wontfix --dry-run & reopen-thread --dry-run.
        rc = cli.main([
            "resolve-thread", *base_flags, "--thread", "77", "--status", "wontfix", "--dry-run", "--json",
        ])
        assert rc == 0
        plan = json.loads(capsys.readouterr().out)
        assert plan["steps"][0]["target_status"] == "wontFix"
        assert plan["steps"][0]["prerequisites"]["current_thread_status"] == "active"

        rc = cli.main(["reopen-thread", *base_flags, "--thread", "77", "--dry-run", "--json"])
        assert rc == 0
        plan = json.loads(capsys.readouterr().out)
        assert plan["steps"][0]["target_status"] == "active"

        assert mutating_calls == []
        assert refresh_hints == []

        # 6. shadow_only=1 fails closed on dry-run BEFORE any token lookup or HTTP!
        monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
        calls_before_shadow = len(all_calls)
        monkeypatch.setattr(
            protocol_azure_devops,
            "resolve_driver_token",
            lambda _cfg: pytest.fail("shadow_only dry-run must never resolve credentials"),
        )
        for sub_argv in (
            ["comment", *base_flags, "--body", "hi", "--dry-run", "--json"],
            ["review", *base_flags, "--reject", "--dry-run", "--json"],
            ["resolve-thread", *base_flags, "--thread", "77", "--status", "bydesign", "--dry-run", "--json"],
        ):
            rc = cli.main(sub_argv)
            assert rc == 1
            err = json.loads(capsys.readouterr().out)
            assert err["ok"] is False and err["dry_run"] is True
            assert SHADOW_ONLY_ERROR_CODE in err["error"]
        assert len(all_calls) == calls_before_shadow

        # 7. Live writes invoke notify_master_refresh_hint once per write.
        monkeypatch.delenv(SHADOW_ONLY_ENV, raising=False)
        monkeypatch.setattr(
            protocol_azure_devops,
            "resolve_driver_token",
            lambda _cfg: ResolvedToken(value="ado-pat", auth_kind="basic-pat"),
        )
        assert cli.main(["comment", *base_flags, "--thread", "77", "--body", "done", "--json"]) == 0
        capsys.readouterr()
        assert cli.main([
            "review", *base_flags, "--wait-for-author", "--comments-file", str(comments_file), "--json",
        ]) == 0
        rev_out = json.loads(capsys.readouterr().out)
        assert rev_out["state"] == "WAITING_FOR_AUTHOR" and rev_out["vote"] == -5
        assert len(rev_out["inline_thread_ids"]) == 1
        assert cli.main(["resolve-thread", *base_flags, "--thread", "77", "--status", "bydesign", "--json"]) == 0
        res_out = json.loads(capsys.readouterr().out)
        assert res_out["status"] == "byDesign"
        assert refresh_hints == [("Proj/Repo", 15), ("Proj/Repo", 15), ("Proj/Repo", 15)]
    finally:
        srv.close()


def test_cli_validation_errors_and_peer_mode_refusals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _isolate_cli(tmp_path, monkeypatch)
    fake_aw = tmp_path / "agent-worktrees"
    fake_aw.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    comments_file = tmp_path / "c.json"
    comments_file.write_text("[]", encoding="utf-8")

    # 1. Peer-mode --worktrees-command refuses standalone-only reviewer write flags (exit 2).
    for argv in (
        ["comment", "--worktrees-command", str(fake_aw), "--repo", "o/r", "--number", "1", "--body", "hi", "--path", "a.py", "--line", "1", "--json"],
        ["comment", "--worktrees-command", str(fake_aw), "--repo", "o/r", "--number", "1", "--body", "hi", "--thread", "7", "--json"],
        ["review", "--worktrees-command", str(fake_aw), "--repo", "o/r", "--number", "1", "--approve", "--comments-file", str(comments_file), "--json"],
        ["review", "--worktrees-command", str(fake_aw), "--repo", "o/r", "--number", "1", "--approve-with-suggestions", "--dry-run", "--json"],
        ["review", "--worktrees-command", str(fake_aw), "--repo", "o/r", "--number", "1", "--reject", "--json"],
        ["resolve-thread", "--worktrees-command", str(fake_aw), "--repo", "o/r", "--number", "1", "--thread", "7", "--status", "closed", "--json"],
    ):
        rc = cli.main(argv)
        assert rc == 2
        payload = json.loads(capsys.readouterr().out)
        assert "standalone overrides" in payload["error"]

    # 2. Blank --thread, mutual exclusivity, and incomplete inline anchor fail closed with exit 2.
    assert cli.main(["comment", "--repo", "o/r", "--number", "1", "--body", "x", "--thread", "", "--dry-run", "--json"]) == 2
    assert "--thread must not be empty" in json.loads(capsys.readouterr().out)["error"]

    assert cli.main(["comment", "--repo", "o/r", "--number", "1", "--body", "x", "--thread", "   ", "--dry-run", "--json"]) == 2
    assert "--thread must not be empty" in json.loads(capsys.readouterr().out)["error"]

    assert cli.main(["comment", "--repo", "o/r", "--number", "1", "--body", "x", "--thread", "7", "--path", "a.py", "--line", "1", "--dry-run", "--json"]) == 2
    assert "cannot be combined" in json.loads(capsys.readouterr().out)["error"]

    assert cli.main(["comment", "--repo", "o/r", "--number", "1", "--body", "x", "--path", "a.py", "--dry-run", "--json"]) == 2
    assert "require both --path and --line" in json.loads(capsys.readouterr().out)["error"]

    # 3. GitHub rejects ADO-only review vote AND CHANGES_REQUESTED without summary body on dry-run.
    rc = cli.main([
        "review", "--repo", "o/r", "--number", "1", "--protocol", "github",
        "--approve-with-suggestions", "--dry-run", "--json",
    ])
    assert rc == 2
    err = json.loads(capsys.readouterr().out)
    assert err["dry_run"] is True and "Azure DevOps native vote" in err["error"]

    nonempty_comments = tmp_path / "one.json"
    nonempty_comments.write_text(json.dumps([{"path": "a.py", "line": 1, "body": "inline only"}]), encoding="utf-8")
    rc = cli.main([
        "review", "--repo", "o/r", "--number", "1", "--protocol", "github",
        "--request-changes", "--comments-file", str(nonempty_comments), "--dry-run", "--json",
    ])
    assert rc == 2
    err = json.loads(capsys.readouterr().out)
    assert err["dry_run"] is True and "requires a non-empty summary" in err["error"]

    # 4. Missing target fails closed on standalone comment --dry-run (outside any git checkout).
    monkeypatch.chdir(tmp_path)
    rc = cli.main(["comment", "--body", "hi", "--dry-run", "--json"])
    assert rc == 2
    err = json.loads(capsys.readouterr().out)
    assert err["ok"] is False and err["dry_run"] is True


def test_github_and_gitea_review_dry_run_emit_provider_wire_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _isolate_cli(tmp_path, monkeypatch)
    from agent_pull_requests import protocol_gitea, protocol_github

    def gh_handler(_method: str, path: str, _raw: bytes, _headers: dict[str, str]) -> tuple[int, Any]:
        if path.endswith("/graphql"):
            return 200, {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "id": "PR_1", "number": 9, "title": "Demo", "body": "", "url": "https://github.com/octo/demo/pull/9",
                            "state": "OPEN", "isDraft": False, "isCrossRepository": False,
                            "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "",
                            "headRefName": "feat", "baseRefName": "main",
                            "headRefOid": HEAD_SHA, "baseRefOid": "c" * 40,
                            "updatedAt": "2026-12-22T00:00:00Z",
                            "headRepository": {"nameWithOwner": "octo/demo"},
                            "author": {"login": "alice"},
                            "labels": {"nodes": []},
                            "reviewRequests": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
                            "latestReviews": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
                        }
                    }
                }
            }
        return 404, {}

    def gt_handler(_method: str, path: str, _raw: bytes, _headers: dict[str, str]) -> tuple[int, Any]:
        if "/pulls/4/reviews" in path:
            return 200, []
        if "/pulls/4" in path:
            return 200, {
                "number": 4, "title": "Gitea PR", "body": "", "state": "open", "draft": False,
                "mergeable": True, "html_url": "https://gitea.example.test/org/app/pulls/4",
                "head": {"ref": "feat", "sha": HEAD_SHA},
                "base": {"ref": "main", "sha": "c" * 40},
                "updated_at": "2026-12-22T00:00:00Z",
            }
        return 404, {}

    gh_srv = _LoopbackServer(gh_handler)
    gt_srv = _LoopbackServer(gt_handler)
    monkeypatch.setattr(protocol_github, "resolve_driver_token", lambda _cfg: ResolvedToken(value="gh-t", auth_kind="bearer"))
    monkeypatch.setattr(protocol_gitea, "resolve_driver_token", lambda _cfg: ResolvedToken(value="gt-t", auth_kind="token"))
    try:
        for flag, expected_canonical, expected_wire in (
            ("--approve", "APPROVED", "APPROVE"),
            ("--request-changes", "CHANGES_REQUESTED", "REQUEST_CHANGES"),
            ("--comment", "COMMENTED", "COMMENT"),
        ):
            rc = cli.main([
                "review", "--repo", "octo/demo", "--number", "9", "--protocol", "github",
                "--api-base", gh_srv.base_url, flag, "--body", "summary", "--dry-run", "--json",
            ])
            assert rc == 0
            step = json.loads(capsys.readouterr().out)["steps"][0]
            assert step["event"] == expected_canonical
            assert step["planned_payload"]["event"] == expected_wire

        for flag, expected_canonical, expected_wire in (
            ("--approve", "APPROVED", "APPROVED"),
            ("--request-changes", "CHANGES_REQUESTED", "REQUEST_CHANGES"),
            ("--comment", "COMMENTED", "COMMENT"),
        ):
            rc = cli.main([
                "review", "--repo", "org/app", "--number", "4", "--protocol", "gitea",
                "--api-base", gt_srv.base_url, flag, "--body", "summary", "--dry-run", "--json",
            ])
            assert rc == 0
            step = json.loads(capsys.readouterr().out)["steps"][0]
            assert step["event"] == expected_canonical
            assert step["planned_payload"]["event"] == expected_wire
    finally:
        gh_srv.close()
        gt_srv.close()


def test_ado_shadow_only_blocks_thread_reply_and_hyphenated_votes_before_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SHADOW_ONLY_ENV, "1")
    monkeypatch.setattr(
        protocol_azure_devops,
        "resolve_driver_token",
        lambda *_a, **_k: pytest.fail("must not resolve credentials in shadow_only"),
    )
    monkeypatch.setattr(
        protocol_base,
        "_az_aad_access_token",
        lambda *_a, **_k: pytest.fail("must not call az in shadow_only"),
    )
    cfg = ResolvedRepoConfig(
        repo="Proj/Repo", protocol="azure-devops", perspective="reviewer",
        api_base="https://dev.azure.com/example",
    )
    drv = AzureDevOpsProtocolDriver()

    with pytest.raises(ShadowOnlyMutationBlockedError) as reply_exc:
        drv.post_comment("Proj/Repo", 15, "reply", thread_id="77", config=cfg)
    assert reply_exc.value.code == SHADOW_ONLY_ERROR_CODE

    for raw_event, expected_vote in (
        ("approve-with-suggestions", 5),
        ("wait-for-author", -5),
        ("reset-vote", 0),
        ("reject", -10),
    ):
        with pytest.raises(ShadowOnlyMutationBlockedError) as rev_exc:
            drv.submit_review("Proj/Repo", 15, event=raw_event, config=cfg)
        assert rev_exc.value.vote == expected_vote
