"""Candidate-fenced GitHub & Gitea PR comment and review submission tests."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from agent_worktrees import (
    __main__ as cli,
    config as cfg,
    output,
    pr_author_cli,
    pr_author_feedback,
    pr_cli,
    providers,
)
from agent_worktrees.providers import gitea as gitea_mod, gitea_feedback
from agent_worktrees.providers import github as github_mod, github_feedback

GH_REPO = "octo/example"
GITEA_REPO = "owner/facility"
HEAD_SHA = "a" * 40
MOVED_SHA = "b" * 40


def _http(status: int, payload: Any) -> str:
    body = payload if isinstance(payload, str) else json.dumps(payload)
    return f"HTTP/2 {status}\r\nContent-Type: application/json\r\n\r\n{body}"


class _GitHubBackend:
    def __init__(self, *, head_sha: str = HEAD_SHA, state: str = "open", merged: bool = False) -> None:
        self.head_sha = head_sha
        self.state = state
        self.merged = merged
        self.comments: dict[int, dict[str, Any]] = {}
        self.reviews: dict[int, dict[str, Any]] = {}
        self.next_id = 100
        self.writes: list[tuple[str, str, Any]] = []
        self.write_status: int | None = None
        self.write_error: str = "Forbidden"
        self.readback_corrupt: bool = False
        self.readback_fail_once: bool = False
        self.drop_write_response: bool = False

    def runner(
        self, args: list[str], *, env: dict[str, str] | None = None,
        input_text: str | None = None, **_: Any,
    ) -> subprocess.CompletedProcess[str]:
        method = args[args.index("-X") + 1]
        path = args[-1]
        payload = json.loads(input_text) if input_text else None
        if method == "GET" and path == "user":
            return subprocess.CompletedProcess(args, 0, _http(200, {"login": "reviewer-bot"}), "")
        if method == "GET" and path in (f"repos/{GH_REPO}/pulls/7", f"repos/{GH_REPO}/pulls/8"):
            num = int(path.rsplit("/", 1)[1])
            return subprocess.CompletedProcess(args, 0, _http(200, {
                "number": num,
                "state": self.state,
                "merged": self.merged,
                "merged_at": "2026-12-10T00:00:00Z" if self.merged else None,
                "head": {"sha": self.head_sha},
                "base": {"repo": {"id": 42, "full_name": GH_REPO}},
            }), "")
        if method == "POST" and path in (
            f"repos/{GH_REPO}/issues/7/comments",
            f"repos/{GH_REPO}/issues/8/comments",
        ):
            self.writes.append((method, path, payload))
            if self.drop_write_response:
                raise OSError("connection reset after write")
            if self.write_status is not None:
                return subprocess.CompletedProcess(
                    args, 1, _http(self.write_status, {"message": self.write_error}), "",
                )
            cid = self.next_id
            self.next_id += 1
            assert isinstance(payload, dict)
            pr_num = int(path.split("/")[-2])
            row = {
                "id": cid,
                "node_id": f"IC_{cid}",
                "html_url": f"https://github.com/{GH_REPO}/pull/{pr_num}#issuecomment-{cid}",
                "issue_url": f"https://api.github.com/repos/{GH_REPO}/issues/{pr_num}",
                "body": payload["body"],
                "user": {"login": "reviewer-bot"},
                "created_at": "2026-12-10T20:00:00Z",
            }
            self.comments[cid] = row
            return subprocess.CompletedProcess(args, 0, _http(201, row), "")
        if method == "GET" and path.startswith(f"repos/{GH_REPO}/issues/comments/"):
            if self.readback_fail_once:
                self.readback_fail_once = False
                return subprocess.CompletedProcess(args, 1, _http(503, {"message": "temporary outage"}), "")
            cid = int(path.rsplit("/", 1)[1])
            row = dict(self.comments[cid])
            if self.readback_corrupt:
                row["body"] = "tampered"
            return subprocess.CompletedProcess(args, 0, _http(200, row), "")
        if method == "POST" and path == f"repos/{GH_REPO}/pulls/7/reviews":
            self.writes.append((method, path, payload))
            if self.drop_write_response:
                raise OSError("connection reset after write")
            if self.write_status is not None:
                return subprocess.CompletedProcess(
                    args, 1, _http(self.write_status, {"message": self.write_error}), "",
                )
            rid = self.next_id
            self.next_id += 1
            assert isinstance(payload, dict)
            state_map = {
                "APPROVE": "APPROVED",
                "REQUEST_CHANGES": "CHANGES_REQUESTED",
                "COMMENT": "COMMENTED",
            }
            row = {
                "id": rid,
                "node_id": f"PRR_{rid}",
                "html_url": f"https://github.com/{GH_REPO}/pull/7#pullrequestreview-{rid}",
                "commit_id": payload["commit_id"],
                "state": state_map[payload["event"]],
                "body": payload.get("body", ""),
                "user": {"login": "reviewer-bot"},
                "submitted_at": "2026-12-10T20:01:00Z",
            }
            self.reviews[rid] = row
            return subprocess.CompletedProcess(args, 0, _http(200, row), "")
        if method == "GET" and path.startswith(f"repos/{GH_REPO}/pulls/7/reviews/"):
            rid = int(path.rsplit("/", 1)[1])
            row = dict(self.reviews[rid])
            if self.readback_corrupt:
                row["commit_id"] = MOVED_SHA
            return subprocess.CompletedProcess(args, 0, _http(200, row), "")
        raise AssertionError(f"unexpected GitHub REST call: {method} {path}")


class _GiteaBackend:
    def __init__(self, *, head_sha: str = HEAD_SHA, state: str = "open", merged: bool = False) -> None:
        self.head_sha = head_sha
        self.state = state
        self.merged = merged
        self.comments: dict[int, dict[str, Any]] = {}
        self.reviews: dict[int, dict[str, Any]] = {}
        self.next_id = 500
        self.writes: list[tuple[str, str, Any]] = []
        self.write_status: int | None = None
        self.readback_corrupt: bool = False
        self.readback_fail_once: bool = False

    def curl(
        self, method: str, url: str, token: str, *, payload: dict[str, Any] | None = None,
    ) -> tuple[int, str]:
        assert token == "gitea-secret"
        if method == "GET" and url.endswith("/api/v1/user"):
            return 200, json.dumps({"login": "alice"})
        if method == "GET" and (
            url.endswith(f"/api/v1/repos/{GITEA_REPO}/pulls/9")
            or url.endswith(f"/api/v1/repos/{GITEA_REPO}/pulls/10")
        ):
            num = int(url.rsplit("/", 1)[1])
            return 200, json.dumps({
                "number": num,
                "state": self.state,
                "merged": self.merged,
                "head": {"sha": self.head_sha},
                "base": {"repo": {"id": 99, "full_name": GITEA_REPO}},
            })
        if method == "POST" and url.endswith(f"/api/v1/repos/{GITEA_REPO}/issues/9/comments"):
            self.writes.append((method, url, payload))
            if self.write_status is not None:
                return self.write_status, json.dumps({"message": "rejected"})
            cid = self.next_id
            self.next_id += 1
            assert payload is not None
            row = {
                "id": cid,
                "html_url": f"https://gitea.local/{GITEA_REPO}/pulls/9#issuecomment-{cid}",
                "issue_url": f"https://gitea.local/api/v1/repos/{GITEA_REPO}/issues/9",
                "body": payload["body"],
                "user": {"login": "alice"},
                "created_at": "2026-12-10T20:02:00Z",
            }
            self.comments[cid] = row
            return 201, json.dumps(row)
        if method == "GET" and f"/api/v1/repos/{GITEA_REPO}/issues/comments/" in url:
            if self.readback_fail_once:
                self.readback_fail_once = False
                return 503, json.dumps({"message": "temporary outage"})
            cid = int(url.rsplit("/", 1)[1])
            row = dict(self.comments[cid])
            if self.readback_corrupt:
                row["body"] = "mutated"
            return 200, json.dumps(row)
        if method == "POST" and url.endswith(f"/api/v1/repos/{GITEA_REPO}/pulls/9/reviews"):
            self.writes.append((method, url, payload))
            if self.write_status is not None:
                return self.write_status, json.dumps({"message": "rejected"})
            rid = self.next_id
            self.next_id += 1
            assert payload is not None
            row = {
                "id": rid,
                "html_url": f"https://gitea.local/{GITEA_REPO}/pulls/9#pullrequestreview-{rid}",
                "commit_id": payload["commit_id"],
                "state": payload["event"],
                "body": payload["body"],
                "user": {"login": "alice"},
                "submitted_at": "2026-12-10T20:03:00Z",
            }
            self.reviews[rid] = row
            return 200, json.dumps(row)
        if method == "GET" and f"/api/v1/repos/{GITEA_REPO}/pulls/9/reviews/" in url:
            if self.readback_fail_once:
                self.readback_fail_once = False
                return 503, json.dumps({"message": "temporary outage"})
            rid = int(url.rsplit("/", 1)[1])
            row = dict(self.reviews[rid])
            if self.readback_corrupt:
                row["state"] = "PENDING"
            return 200, json.dumps(row)
        raise AssertionError(f"unexpected Gitea curl call: {method} {url}")


def _make_config(provider: str, repo: str, *, enabled: bool = True, api_base: str = "") -> cfg.Config:
    pr = cfg.PRConfig(enabled=enabled, provider=provider, repository=repo, api_base=api_base)
    rc = cfg.RepoConfig(
        anchor="/tmp/demo", worktree_root="/tmp/demo-wt",
        default_branch="main", pr=pr,
    )
    return cfg.Config(
        srcroot="/tmp", machine="host", platform="linux",
        repo_name="demo", repos={"demo": rc},
    )


def test_capabilities_advertise_feedback_for_github_and_gitea_only() -> None:
    gh_caps = pr_author_cli.capabilities(_make_config("github", GH_REPO), GH_REPO)
    assert gh_caps["operations"]["comment-post"] is True
    assert gh_caps["operations"]["review-submit"] is True

    gt_caps = pr_author_cli.capabilities(
        _make_config("gitea", GITEA_REPO, api_base="https://gitea.local"), GITEA_REPO,
    )
    assert gt_caps["operations"]["comment-post"] is True
    assert gt_caps["operations"]["review-submit"] is True

    ado_caps = pr_author_cli.capabilities(
        _make_config("azure-devops", "proj/repo", api_base="https://dev.azure.com/org"), "proj/repo",
    )
    assert ado_caps["operations"]["comment-post"] is False
    assert ado_caps["operations"]["review-submit"] is False


def test_github_comment_posts_verifies_readback_and_reconciles_replay(tmp_path: Path) -> None:
    backend = _GitHubBackend()
    prov = github_mod.GitHubProvider()

    first = github_feedback.post_comment(
        prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="op-c1", body="Looks clean.",
        token="tok", state_dir=tmp_path, runner=backend.runner,
    )
    assert first["ok"] is True
    assert first["schema"] == pr_author_feedback.COMMENT_SCHEMA
    assert first["actions"]["comment"]["status"] == "confirmed"
    assert first["receipt"]["id"] == 100
    assert first["receipt"]["author"] == "reviewer-bot"
    assert len(backend.writes) == 1

    # Identical replay reconciles without a second write.
    replay = github_feedback.post_comment(
        prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="op-c1", body="Looks clean.",
        token="tok", state_dir=tmp_path, runner=backend.runner,
    )
    assert replay["ok"] is True
    assert replay["reconciled"] is True
    assert replay["receipt"]["id"] == 100
    assert len(backend.writes) == 1

    # Conflicting payload under the same operation_id refuses cleanly.
    conflict = github_feedback.post_comment(
        prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="op-c1", body="Different body.",
        token="tok", state_dir=tmp_path, runner=backend.runner,
    )
    assert conflict["ok"] is False
    assert conflict["reason"] == "operation-conflict"
    assert conflict["actions"]["comment"]["status"] == "not-attempted"
    assert len(backend.writes) == 1


def test_github_review_bodyless_approve_and_changed_head_refusal(tmp_path: Path) -> None:
    backend = _GitHubBackend()
    prov = github_mod.GitHubProvider()

    ok = github_feedback.submit_review(
        prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="op-r1", event="APPROVED", body="",
        token="tok", state_dir=tmp_path, runner=backend.runner,
    )
    assert ok["ok"] is True
    assert ok["schema"] == pr_author_feedback.REVIEW_SCHEMA
    assert ok["event"] == "APPROVED"
    assert ok["receipt"]["commit_id"] == HEAD_SHA
    assert ok["receipt"]["state"] == "APPROVED"
    # Bodyless approval omits "body" from the payload.
    assert "body" not in backend.writes[0][2]

    # Head moved: refuses before write with observed_head populated.
    backend.head_sha = MOVED_SHA
    stale = github_feedback.submit_review(
        prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="op-r2", event="CHANGES_REQUESTED", body="Fix tests",
        token="tok", state_dir=tmp_path, runner=backend.runner,
    )
    assert stale["ok"] is False
    assert stale["reason"] == "candidate-changed"
    assert stale["observed_head"] == MOVED_SHA
    assert stale["actions"]["review"]["status"] == "not-attempted"
    assert len(backend.writes) == 1


def test_github_authoritative_4xx_rejection_and_lost_write_no_blind_replay(tmp_path: Path) -> None:
    backend = _GitHubBackend()
    backend.write_status = 422
    backend.write_error = "Pull request review commit_id is stale"
    prov = github_mod.GitHubProvider()

    rejected = github_feedback.submit_review(
        prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="op-r3", event="COMMENTED", body="Note",
        token="tok", state_dir=tmp_path, runner=backend.runner,
    )
    assert rejected["ok"] is False
    assert rejected["actions"]["review"]["status"] == "failed"
    assert rejected["reason"] == "native-rejected"

    # Lost transport response leaves unknown; replay NEVER sends a second write.
    backend.write_status = None
    backend.drop_write_response = True
    uncertain = github_feedback.post_comment(
        prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="op-c2", body="Once only",
        token="tok", state_dir=tmp_path, runner=backend.runner,
    )
    assert uncertain["ok"] is False
    assert uncertain["actions"]["comment"]["status"] == "unknown"
    assert len(backend.writes) == 2

    backend.drop_write_response = False
    replay = github_feedback.post_comment(
        prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="op-c2", body="Once only",
        token="tok", state_dir=tmp_path, runner=backend.runner,
    )
    assert replay["ok"] is False
    assert replay["reconciled"] is True
    assert replay["actions"]["comment"]["status"] == "unknown"
    assert len(backend.writes) == 2


def test_github_readback_mismatch_is_unknown_and_copilot_mention_refused(tmp_path: Path) -> None:
    backend = _GitHubBackend()
    backend.readback_corrupt = True
    prov = github_mod.GitHubProvider()

    mismatch = github_feedback.post_comment(
        prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="op-c3", body="Exact bytes",
        token="tok", state_dir=tmp_path, runner=backend.runner,
    )
    assert mismatch["ok"] is False
    assert mismatch["actions"]["comment"]["status"] == "unknown"

    mention = github_feedback.post_comment(
        prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="op-c4", body="Hey @copilot please fix",
        token="tok", state_dir=tmp_path, runner=backend.runner,
    )
    assert mention["ok"] is False
    assert mention["actions"]["comment"]["status"] == "not-attempted"
    assert len(backend.writes) == 1


def test_gitea_comment_and_review_full_lifecycle(tmp_path: Path) -> None:
    backend = _GiteaBackend()
    prov = gitea_mod.GiteaProvider()

    posted = gitea_feedback.post_comment(
        prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="gt-c1", body="Checked locally.",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=backend.curl,
    )
    assert posted["ok"] is True
    assert posted["provider"] == "gitea"
    assert posted["receipt"]["id"] == 500
    assert posted["receipt"]["author"] == "alice"

    reviewed = gitea_feedback.submit_review(
        prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="gt-r1", event="CHANGES_REQUESTED", body="Fix edge case.",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=backend.curl,
    )
    assert reviewed["ok"] is True
    assert reviewed["event"] == "CHANGES_REQUESTED"
    assert reviewed["receipt"]["state"] == "REQUEST_CHANGES"
    assert reviewed["receipt"]["commit_id"] == HEAD_SHA

    # Terminal merged PR refuses before write.
    backend.merged = True
    terminal = gitea_feedback.post_comment(
        prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="gt-c2", body="Too late",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=backend.curl,
    )
    assert terminal["ok"] is False
    assert terminal["reason"] == "terminal-pr"
    assert terminal["actions"]["comment"]["status"] == "not-attempted"
    assert len(backend.writes) == 2

    # Readback mismatch stays unknown.
    backend.merged = False
    backend.readback_corrupt = True
    corrupt = gitea_feedback.submit_review(
        prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="gt-r2", event="APPROVED", body="",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=backend.curl,
    )
    assert corrupt["ok"] is False
    assert corrupt["actions"]["review"]["status"] == "unknown"


def test_cli_pr_author_comment_and_review_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    body_file = tmp_path / "comment.md"
    body_file.write_text("Review from file.", encoding="utf-8")
    backend = _GiteaBackend()
    config = _make_config("gitea", GITEA_REPO, api_base="https://gitea.local")

    monkeypatch.setattr(cli, "_resolve_active_project", lambda _explicit=None: ("demo", False))
    monkeypatch.setattr(cli, "_cwd_is_inside_project", lambda _p: True)
    monkeypatch.setattr(pr_cli, "require_claimant_worktree", lambda verb: ("wt-1", ""))
    monkeypatch.setattr(pr_author_cli, "load_author_config", lambda path, repo, claimant=False: config)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda repo, prcfg: "gitea-secret")
    monkeypatch.setattr(gitea_mod.GiteaProvider, "_curl", lambda self, m, u, t, payload=None, **k: backend.curl(m, u, t, payload=payload))
    monkeypatch.setattr(
        gitea_feedback, "post_comment",
        lambda prov, repo, number, **kw: gitea_feedback._execute(
            prov, repo, number, kind="comment", state_dir=tmp_path, curl_runner=backend.curl,
            expected_head=kw["expected_head"], operation_id=kw["operation_id"],
            body=kw["body"], api_base=kw["api_base"], token=kw["token"],
        ),
    )

    with output.capture_json_output() as capture:
        rc = cli.main([
            "pr-author-comment", "--repo", GITEA_REPO, "--number", "9",
            "--expected-head", HEAD_SHA, "--operation-id", "cli-c1",
            "--body-file", str(body_file), "--json",
        ])
    assert rc == 0
    payload = json.loads(capture.getvalue())
    assert payload["ok"] is True
    assert payload["receipt"]["id"] == 500

    # Invalid review event (blank body for COMMENTED) refuses cleanly before provider IO.
    with output.capture_json_output() as capture2:
        rc2 = cli.main([
            "pr-author-review", "--repo", GITEA_REPO, "--number", "9",
            "--expected-head", HEAD_SHA, "--operation-id", "cli-r1",
            "--event", "COMMENTED", "--json",
        ])
    assert rc2 == 1
    payload2 = json.loads(capture2.getvalue())
    assert payload2["ok"] is False
    assert payload2["reason"] == "invalid-input"
    assert payload2["actions"]["review"]["status"] == "not-attempted"


def test_operation_id_conflict_across_actions_targets_and_providers(tmp_path: Path) -> None:
    gh_backend = _GitHubBackend()
    gt_backend = _GiteaBackend()
    gh_prov = github_mod.GitHubProvider()
    gt_prov = gitea_mod.GiteaProvider()

    first = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="shared-op-1", body="First comment",
        token="tok", state_dir=tmp_path, runner=gh_backend.runner,
    )
    assert first["ok"] is True
    assert len(gh_backend.writes) == 1

    # Cross-action reuse (comment -> review) on the same PR refuses with operation-conflict.
    cross_action = github_feedback.submit_review(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="shared-op-1", event="APPROVED", body="",
        token="tok", state_dir=tmp_path, runner=gh_backend.runner,
    )
    assert cross_action["ok"] is False
    assert cross_action["reason"] == "operation-conflict"
    assert cross_action["actions"]["review"]["status"] == "not-attempted"

    # Cross-target reuse (PR #7 -> PR #8) on GitHub refuses with operation-conflict.
    cross_target = github_feedback.post_comment(
        gh_prov, GH_REPO, 8,
        expected_head=HEAD_SHA, operation_id="shared-op-1", body="First comment",
        token="tok", state_dir=tmp_path, runner=gh_backend.runner,
    )
    assert cross_target["ok"] is False
    assert cross_target["reason"] == "operation-conflict"
    assert cross_target["actions"]["comment"]["status"] == "not-attempted"

    # Cross-provider reuse (GitHub -> Gitea) refuses with operation-conflict.
    cross_provider = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="shared-op-1", body="First comment",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_backend.curl,
    )
    assert cross_provider["ok"] is False
    assert cross_provider["reason"] == "operation-conflict"
    assert cross_provider["actions"]["comment"]["status"] == "not-attempted"

    # Cross-action and cross-target reuse starting on Gitea also refuses.
    gt_first = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="shared-op-2", body="Gitea comment",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_backend.curl,
    )
    assert gt_first["ok"] is True
    gt_cross_action = gitea_feedback.submit_review(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="shared-op-2", event="APPROVED", body="",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_backend.curl,
    )
    assert gt_cross_action["reason"] == "operation-conflict"
    gt_cross_target = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 10,
        expected_head=HEAD_SHA, operation_id="shared-op-2", body="Gitea comment",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_backend.curl,
    )
    assert gt_cross_target["reason"] == "operation-conflict"
    assert len(gh_backend.writes) == 1
    assert len(gt_backend.writes) == 1


def test_temporary_readback_failure_recovers_read_only_on_replay_for_github_and_gitea(
    tmp_path: Path,
) -> None:
    # GitHub comment: POST returns ID 100, initial GET returns 503 -> unknown with receipt,
    # then replay reconciles read-only to confirmed with ZERO second POST.
    gh_backend = _GitHubBackend()
    gh_backend.readback_fail_once = True
    gh_prov = github_mod.GitHubProvider()

    gh_initial = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="gh-recover-1", body="Recover me",
        token="tok", state_dir=tmp_path, runner=gh_backend.runner,
    )
    assert gh_initial["ok"] is False
    assert gh_initial["actions"]["comment"]["status"] == "unknown"
    assert gh_initial["receipt"]["id"] == 100
    assert len(gh_backend.writes) == 1

    gh_reconciled = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="gh-recover-1", body="Recover me",
        token="tok", state_dir=tmp_path, runner=gh_backend.runner,
    )
    assert gh_reconciled["ok"] is True
    assert gh_reconciled["reconciled"] is True
    assert gh_reconciled["actions"]["comment"]["status"] == "confirmed"
    assert gh_reconciled["receipt"]["id"] == 100
    assert len(gh_backend.writes) == 1

    # Gitea review: POST returns ID 500, initial GET returns 503 -> unknown with receipt,
    # then replay reconciles read-only to confirmed with ZERO second POST.
    gt_backend = _GiteaBackend()
    gt_backend.readback_fail_once = True
    gt_prov = gitea_mod.GiteaProvider()

    gt_initial = gitea_feedback.submit_review(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="gt-recover-1", event="APPROVED", body="",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_backend.curl,
    )
    assert gt_initial["ok"] is False
    assert gt_initial["actions"]["review"]["status"] == "unknown"
    assert gt_initial["receipt"]["id"] == 500
    assert len(gt_backend.writes) == 1

    gt_reconciled = gitea_feedback.submit_review(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="gt-recover-1", event="APPROVED", body="",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_backend.curl,
    )
    assert gt_reconciled["ok"] is True
    assert gt_reconciled["reconciled"] is True
    assert gt_reconciled["actions"]["review"]["status"] == "confirmed"
    assert gt_reconciled["receipt"]["id"] == 500
    assert len(gt_backend.writes) == 1


@pytest.mark.parametrize("mode", ["missing", "error"])
def test_cli_feedback_returns_json_envelope_when_project_unavailable(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    if mode == "missing":
        monkeypatch.setattr(cli, "_resolve_active_project", lambda _explicit=None: (None, False))
    else:
        def _boom(_explicit: Any = None) -> tuple[str | None, bool]:
            raise RuntimeError("project registry unavailable")
        monkeypatch.setattr(cli, "_resolve_active_project", _boom)

    with output.capture_json_output() as cap_c:
        rc_c = cli.main([
            "pr-author-comment", "--repo", GH_REPO, "--number", "7",
            "--expected-head", HEAD_SHA, "--operation-id", "proj-c1",
            "--body", "hello", "--json",
        ])
    assert rc_c == 1
    out_c = json.loads(cap_c.getvalue())
    assert out_c["schema"] == pr_author_feedback.COMMENT_SCHEMA
    assert out_c["ok"] is False
    assert out_c["reason"] == "project-unavailable"
    assert out_c["actions"]["comment"]["status"] == "not-attempted"

    with output.capture_json_output() as cap_r:
        rc_r = cli.main([
            "pr-author-review", "--repo", GH_REPO, "--number", "7",
            "--expected-head", HEAD_SHA, "--operation-id", "proj-r1",
            "--event", "APPROVED", "--json",
        ])
    assert rc_r == 1
    out_r = json.loads(cap_r.getvalue())
    assert out_r["schema"] == pr_author_feedback.REVIEW_SCHEMA
    assert out_r["ok"] is False
    assert out_r["reason"] == "project-unavailable"
    assert out_r["event"] == "APPROVED"
    assert out_r["actions"]["review"]["status"] == "not-attempted"


def test_gitea_preserves_case_sensitive_deployment_path_in_ledger_identity(tmp_path: Path) -> None:
    backend = _GiteaBackend()
    prov = gitea_mod.GiteaProvider()

    first = gitea_feedback.post_comment(
        prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="path-case-op", body="Same body",
        api_base="https://Gitea.Local/Team", token="gitea-secret",
        state_dir=tmp_path, curl_runner=backend.curl,
    )
    assert first["ok"] is True
    assert len(backend.writes) == 1

    # Different scheme/host case with identical path reconciles without another write.
    reconciled = gitea_feedback.post_comment(
        prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="path-case-op", body="Same body",
        api_base="HTTPS://gitea.local/Team/", token="gitea-secret",
        state_dir=tmp_path, curl_runner=backend.curl,
    )
    assert reconciled["ok"] is True
    assert reconciled["reconciled"] is True
    assert len(backend.writes) == 1

    # Different path case (/team vs /Team) must conflict rather than returning /Team's receipt.
    conflict = gitea_feedback.post_comment(
        prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="path-case-op", body="Same body",
        api_base="https://gitea.local/team", token="gitea-secret",
        state_dir=tmp_path, curl_runner=backend.curl,
    )
    assert conflict["ok"] is False
    assert conflict["reason"] == "operation-conflict"
    assert conflict["actions"]["comment"]["status"] == "not-attempted"
    assert len(backend.writes) == 1


def test_failed_original_readback_does_not_overwrite_verified_replay(tmp_path: Path) -> None:
    # GitHub overlapping original + replay race.
    gh_backend = _GitHubBackend()
    gh_prov = github_mod.GitHubProvider()
    triggered_gh = False

    def racing_gh_runner(
        args: list[str], *, env: dict[str, str] | None = None,
        input_text: str | None = None, **kw: Any,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal triggered_gh
        method = args[args.index("-X") + 1]
        path = args[-1]
        if method == "GET" and path.startswith(f"repos/{GH_REPO}/issues/comments/") and not triggered_gh:
            triggered_gh = True
            replay = github_feedback.post_comment(
                gh_prov, GH_REPO, 7,
                expected_head=HEAD_SHA, operation_id="race-gh-1", body="Race body",
                token="tok", state_dir=tmp_path, runner=gh_backend.runner,
            )
            assert replay["ok"] is True
            assert replay["reconciled"] is True
            # Now fail the original caller's readback GET.
            return subprocess.CompletedProcess(args, 1, _http(503, {"message": "late readback failure"}), "")
        return gh_backend.runner(args, env=env, input_text=input_text, **kw)

    gh_orig = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="race-gh-1", body="Race body",
        token="tok", state_dir=tmp_path, runner=racing_gh_runner,
    )
    assert gh_orig["ok"] is True
    assert gh_orig["receipt"]["id"] == 100
    assert len(gh_backend.writes) == 1

    # Gitea overlapping original + replay race.
    gt_backend = _GiteaBackend()
    gt_prov = gitea_mod.GiteaProvider()
    triggered_gt = False

    def racing_gt_curl(
        method: str, url: str, token: str, *, payload: dict[str, Any] | None = None,
    ) -> tuple[int, str]:
        nonlocal triggered_gt
        if method == "GET" and f"/api/v1/repos/{GITEA_REPO}/issues/comments/" in url and not triggered_gt:
            triggered_gt = True
            replay = gitea_feedback.post_comment(
                gt_prov, GITEA_REPO, 9,
                expected_head=HEAD_SHA, operation_id="race-gt-1", body="Race body",
                api_base="https://gitea.local", token="gitea-secret",
                state_dir=tmp_path, curl_runner=gt_backend.curl,
            )
            assert replay["ok"] is True
            assert replay["reconciled"] is True
            return 503, json.dumps({"message": "late readback failure"})
        return gt_backend.curl(method, url, token, payload=payload)

    gt_orig = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="race-gt-1", body="Race body",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=racing_gt_curl,
    )
    assert gt_orig["ok"] is True
    assert gt_orig["receipt"]["id"] == 500
    assert len(gt_backend.writes) == 1


def test_retry_during_preflight_outage_preserves_consumed_uncertainty_and_conflicts(
    tmp_path: Path,
) -> None:
    # GitHub: POST loses response, then /user is down on retry.
    gh_backend = _GitHubBackend()
    gh_backend.drop_write_response = True
    gh_prov = github_mod.GitHubProvider()

    first_gh = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="outage-gh-1", body="Once",
        token="tok", state_dir=tmp_path, runner=gh_backend.runner,
    )
    assert first_gh["actions"]["comment"]["status"] == "unknown"
    assert len(gh_backend.writes) == 1

    def gh_outage(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("github unreachable")

    retry_gh = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="outage-gh-1", body="Once",
        token="tok", state_dir=tmp_path, runner=gh_outage,
    )
    assert retry_gh["ok"] is False
    assert retry_gh["reconciled"] is True
    assert retry_gh["actions"]["comment"]["status"] == "unknown"
    assert retry_gh["reason"] != "preflight-refused"

    conflict_gh = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="outage-gh-1", body="Different",
        token="tok", state_dir=tmp_path, runner=gh_outage,
    )
    assert conflict_gh["reason"] == "operation-conflict"
    assert conflict_gh["actions"]["comment"]["status"] == "not-attempted"

    # Gitea: POST succeeds with failed readback, then /user is down on retry.
    gt_backend = _GiteaBackend()
    gt_backend.readback_fail_once = True
    gt_prov = gitea_mod.GiteaProvider()

    first_gt = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="outage-gt-1", body="Once",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_backend.curl,
    )
    assert first_gt["actions"]["comment"]["status"] == "unknown"
    assert first_gt["receipt"]["id"] == 500

    def gt_outage(
        method: str, url: str, token: str, *, payload: dict[str, Any] | None = None,
    ) -> tuple[int, str]:
        return 503, json.dumps({"message": "gitea down"})

    retry_gt = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="outage-gt-1", body="Once",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_outage,
    )
    assert retry_gt["ok"] is False
    assert retry_gt["reconciled"] is True
    assert retry_gt["actions"]["comment"]["status"] == "unknown"
    assert retry_gt["receipt"]["id"] == 500
    assert retry_gt["reason"] != "preflight-refused"

    conflict_gt = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="outage-gt-1", body="Different",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_outage,
    )
    assert conflict_gt["reason"] == "operation-conflict"
    assert conflict_gt["actions"]["comment"]["status"] == "not-attempted"

    # Confirmed write followed by outage replay preserves ok=True + receipt and attaches refresh error.
    gh_backend2 = _GitHubBackend()
    gh_confirmed = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="confirmed-outage-gh", body="Confirmed body",
        token="tok", state_dir=tmp_path, runner=gh_backend2.runner,
    )
    assert gh_confirmed["ok"] is True
    gh_confirmed_replay = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="confirmed-outage-gh", body="Confirmed body",
        token="tok", state_dir=tmp_path, runner=gh_outage,
    )
    assert gh_confirmed_replay["ok"] is True
    assert gh_confirmed_replay["reconciled"] is True
    assert gh_confirmed_replay["actions"]["comment"]["status"] == "confirmed"
    assert gh_confirmed_replay["receipt"]["id"] == 100
    assert "github unreachable" in gh_confirmed_replay["reconciliation_error"]

    gt_backend2 = _GiteaBackend()
    gt_confirmed = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="confirmed-outage-gt", body="Confirmed body",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_backend2.curl,
    )
    assert gt_confirmed["ok"] is True
    gt_confirmed_replay = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="confirmed-outage-gt", body="Confirmed body",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_outage,
    )
    assert gt_confirmed_replay["ok"] is True
    assert gt_confirmed_replay["reconciled"] is True
    assert gt_confirmed_replay["actions"]["comment"]["status"] == "confirmed"
    assert gt_confirmed_replay["receipt"]["id"] == 500
    assert gt_confirmed_replay["reconciliation_error"]

    # Partial preflight failure: /user resolves a DIFFERENT actor, then PR read fails -> operation-conflict.
    def gh_other_actor_pr_down(
        args: list[str], *, env: dict[str, str] | None = None,
        input_text: str | None = None, **_: Any,
    ) -> subprocess.CompletedProcess[str]:
        if args[-1] == "user":
            return subprocess.CompletedProcess(args, 0, _http(200, {"login": "other-actor"}), "")
        raise OSError("PR read outage")

    gh_actor_conflict = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="confirmed-outage-gh", body="Confirmed body",
        token="tok", state_dir=tmp_path, runner=gh_other_actor_pr_down,
    )
    assert gh_actor_conflict["ok"] is False
    assert gh_actor_conflict["reason"] == "operation-conflict"
    assert gh_actor_conflict["actions"]["comment"]["status"] == "not-attempted"

    def gt_other_actor_pr_down(
        method: str, url: str, token: str, *, payload: dict[str, Any] | None = None,
    ) -> tuple[int, str]:
        if url.endswith("/api/v1/user"):
            return 200, json.dumps({"login": "bob"})
        return 503, json.dumps({"message": "PR read outage"})

    gt_actor_conflict = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="confirmed-outage-gt", body="Confirmed body",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_other_actor_pr_down,
    )
    assert gt_actor_conflict["ok"] is False
    assert gt_actor_conflict["reason"] == "operation-conflict"
    assert gt_actor_conflict["actions"]["comment"]["status"] == "not-attempted"


def test_credential_loss_during_replay_preserves_ledger_state_and_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh_backend = _GitHubBackend()
    gh_prov = github_mod.GitHubProvider()
    gt_backend = _GiteaBackend()
    gt_prov = gitea_mod.GiteaProvider()

    # Record both a confirmed Gitea comment and an unknown GitHub comment.
    gt_ok = gitea_feedback.post_comment(
        gt_prov, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="cred-gt-1", body="Saved Gitea",
        api_base="https://gitea.local", token="gitea-secret",
        state_dir=tmp_path, curl_runner=gt_backend.curl,
    )
    assert gt_ok["ok"] is True

    gh_backend.drop_write_response = True
    gh_unk = github_feedback.post_comment(
        gh_prov, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="cred-gh-1", body="Uncertain GitHub",
        token="tok", state_dir=tmp_path, runner=gh_backend.runner,
    )
    assert gh_unk["actions"]["comment"]["status"] == "unknown"

    # Replay via top-level pr_author_feedback when account_token_for_slug fails or returns None.
    def _cred_boom(_repo: str, _prcfg: Any) -> str | None:
        raise RuntimeError("vault unreachable")

    monkeypatch.setattr(providers, "account_token_for_slug", _cred_boom)

    gt_cfg = _make_config("gitea", GITEA_REPO, api_base="https://gitea.local")
    gt_replay = pr_author_feedback.post_comment(
        gt_cfg, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="cred-gt-1", body="Saved Gitea",
        state_dir=tmp_path,
    )
    assert gt_replay["ok"] is True
    assert gt_replay["reconciled"] is True
    assert gt_replay["receipt"]["id"] == 500
    assert "vault unreachable" in gt_replay["reconciliation_error"]

    gt_conflict = pr_author_feedback.post_comment(
        gt_cfg, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="cred-gt-1", body="Different Gitea",
        state_dir=tmp_path,
    )
    assert gt_conflict["reason"] == "operation-conflict"
    assert gt_conflict["actions"]["comment"]["status"] == "not-attempted"

    gh_cfg = _make_config("github", GH_REPO)
    gh_replay = pr_author_feedback.post_comment(
        gh_cfg, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="cred-gh-1", body="Uncertain GitHub",
        state_dir=tmp_path,
    )
    assert gh_replay["ok"] is False
    assert gh_replay["reconciled"] is True
    assert gh_replay["actions"]["comment"]["status"] == "unknown"
    assert "vault unreachable" in gh_replay["reconciliation_error"]

    # Fresh unconsumed operation with missing credentials still refuses preflight.
    gt_fresh = pr_author_feedback.post_comment(
        gt_cfg, GITEA_REPO, 9,
        expected_head=HEAD_SHA, operation_id="cred-gt-fresh", body="Never sent",
        state_dir=tmp_path,
    )
    assert gt_fresh["ok"] is False
    assert gt_fresh["reason"] == "preflight-refused"
    assert gt_fresh["actions"]["comment"]["status"] == "not-attempted"
