"""Tests for explicit candidate-fenced, operator-confirmed pr-author-close."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from agent_worktrees import config as cfg, front_door_cli, output, pr_author_cli, pr_author_close
from agent_worktrees.providers import azure_devops as ado_mod
from agent_worktrees.providers import gitea as gitea_mod
from agent_worktrees.providers import github as github_mod
from agent_worktrees.providers import pr_close_exec

HEAD_SHA = "a" * 40
OTHER_SHA = "b" * 40
GH_REPO = "example-org/example-repo"
GT_REPO = "team-org/service-repo"
ADO_REPO = "ExampleProject/ExampleRepo"
ADO_ORG = "https://dev.azure.com/example-org"
GT_BASE = "https://forge.example.test"


def _proc(stdout: str = "", *, returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh"], returncode, stdout, stderr)


def _http(status: int, payload: Any) -> str:
    body = json.dumps(payload) if not isinstance(payload, str) else payload
    return f"HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\n\r\n{body}"


def _make_config(
    *,
    gh: bool = True,
    gt: bool = True,
    ado: bool = True,
) -> cfg.Config:
    repos: dict[str, cfg.RepoConfig] = {}
    if gh:
        repos["gh"] = cfg.RepoConfig(
            anchor="/tmp/gh", worktree_root="/tmp/gh-wt", default_branch="main",
            pr=cfg.PRConfig(enabled=True, provider="github", repository=GH_REPO),
        )
    if gt:
        repos["gt"] = cfg.RepoConfig(
            anchor="/tmp/gt", worktree_root="/tmp/gt-wt", default_branch="main",
            pr=cfg.PRConfig(enabled=True, provider="gitea", repository=GT_REPO, api_base=GT_BASE),
        )
    if ado:
        repos["ado"] = cfg.RepoConfig(
            anchor="/tmp/ado", worktree_root="/tmp/ado-wt", default_branch="main",
            pr=cfg.PRConfig(enabled=True, provider="azure-devops", repository=ADO_REPO, api_base=ADO_ORG),
        )
    return cfg.Config(
        srcroot="/tmp", machine="host", platform="linux",
        repo_name="gh", repos=repos,
    )


def test_capabilities_advertise_pr_close_for_all_three_providers() -> None:
    config = _make_config()
    assert pr_author_cli.capabilities(config, GH_REPO)["operations"]["pr-close"] is True
    assert pr_author_cli.capabilities(config, GT_REPO)["operations"]["pr-close"] is True
    assert pr_author_cli.capabilities(config, ADO_REPO)["operations"]["pr-close"] is True


def test_close_requires_explicit_confirm_and_valid_inputs() -> None:
    config = _make_config()
    no_confirm = pr_author_close.close_pull_request(
        config, GH_REPO, 7, expected_head=HEAD_SHA, operation_id="op-confirm-1", confirm=False,
    )
    assert no_confirm["ok"] is False
    assert no_confirm["reason"] == "confirmation-required"
    assert no_confirm["actions"] == {"comment": {"status": "skipped"}, "close": {"status": "not-attempted"}}

    bad_sha = pr_author_close.close_pull_request(
        config, GH_REPO, 7, expected_head="shortsha", operation_id="op-bad-sha", confirm=True,
    )
    assert bad_sha["reason"] == "invalid-input"

    blank_comment = pr_author_close.close_pull_request(
        config, GH_REPO, 7, expected_head=HEAD_SHA, operation_id="op-blank-c",
        confirm=True, comment="   ",
    )
    assert blank_comment["reason"] == "invalid-input"
    assert blank_comment["actions"]["comment"]["status"] == "not-attempted"

    bad_mention = pr_author_close.close_pull_request(
        config, GH_REPO, 7, expected_head=HEAD_SHA, operation_id="op-mention",
        confirm=True, comment="please review @copilot",
    )
    assert bad_mention["reason"] == "invalid-input"
    assert bad_mention["provider"] == "github"


def test_github_close_with_comment_replay_and_offline_preservation(tmp_path: Path) -> None:
    pr_state = {"state": "open", "merged": False, "head_sha": HEAD_SHA}
    writes: list[str] = []

    def fake_gh(
        args: list[str], *, env: dict[str, str] | None = None, input_text: str | None = None, **_kw: Any,
    ) -> subprocess.CompletedProcess[str]:
        _ = env
        joined = " ".join(args)
        if "graphql" in args:
            return _proc(json.dumps({"data": {"viewer": {"login": "octocat"}}}))
        if "/git/ref/heads/" in joined:
            return _proc(json.dumps({
                "ref": "refs/heads/feat/x",
                "object": {"type": "commit", "sha": pr_state["head_sha"]},
            }))
        if "POST" in args and "/issues/7/comments" in joined:
            writes.append("comment")
            assert json.loads(input_text or "{}") == {"body": "Closing superseded PR."}
            return _proc(_http(201, {"id": 501, "html_url": "https://github.com/example-org/example-repo/pull/7#issuecomment-501"}))
        if "PATCH" in args and "/pulls/7" in joined:
            writes.append("close")
            assert json.loads(input_text or "{}") == {"state": "closed"}
            pr_state["state"] = "closed"
            return _proc(_http(200, {"state": "closed", "html_url": "https://github.com/example-org/example-repo/pull/7"}))
        if "/pulls/7" in joined:
            return _proc(_http(200, {
                "number": 7,
                "state": pr_state["state"],
                "merged": pr_state["merged"],
                "html_url": "https://github.com/example-org/example-repo/pull/7",
                "base": {"repo": {"id": 99, "full_name": GH_REPO}},
                "head": {"sha": pr_state["head_sha"], "ref": "feat/x", "repo": {"full_name": GH_REPO}},
            }))
        raise AssertionError(f"unexpected gh call: {args}")

    provider = github_mod.GitHubProvider()
    res = pr_close_exec.close_github(
        provider, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="op-gh-close-1",
        comment="Closing superseded PR.", token="tok", state_dir=tmp_path, runner=fake_gh,
    )
    assert res["ok"] is True
    assert res["reason"] == "confirmed"
    assert res["actor"] == "octocat"
    assert res["actions"] == {"comment": {"status": "confirmed"}, "close": {"status": "confirmed"}}
    assert res["receipt"]["comment"]["id"] == 501
    assert writes == ["comment", "close"]

    # Replay with same operation_id must perform zero writes.
    replay = pr_close_exec.close_github(
        provider, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="op-gh-close-1",
        comment="Closing superseded PR.", token="tok", state_dir=tmp_path, runner=fake_gh,
    )
    assert replay["ok"] is True
    assert replay["reconciled"] is True
    assert writes == ["comment", "close"]

    # Offline replay after credential loss still preserves the confirmed receipt.
    offline = pr_close_exec.close_github(
        provider, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="op-gh-close-1",
        comment="Closing superseded PR.", token=None, token_error="token expired",
        state_dir=tmp_path, runner=fake_gh,
    )
    assert offline["ok"] is True
    assert offline["reconciled"] is True

    # Reusing the same operation_id for a different comment or target conflicts.
    conflict = pr_close_exec.close_github(
        provider, GH_REPO, 7,
        expected_head=HEAD_SHA, operation_id="op-gh-close-1",
        comment="Different comment", token="tok", state_dir=tmp_path, runner=fake_gh,
    )
    assert conflict["ok"] is False
    assert conflict["reason"] == "operation-conflict"


def test_github_close_fences_stale_source_ref_and_partial_outcomes(tmp_path: Path) -> None:
    provider = github_mod.GitHubProvider()
    writes: list[str] = []

    def stale_branch_gh(args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        joined = " ".join(args)
        if "graphql" in args:
            return _proc(json.dumps({"data": {"viewer": {"login": "octocat"}}}))
        if "/git/ref/heads/" in joined:
            return _proc(json.dumps({"ref": "refs/heads/feat/x", "object": {"type": "commit", "sha": OTHER_SHA}}))
        if "/pulls/7" in joined:
            return _proc(_http(200, {
                "number": 7, "state": "open", "merged": False, "html_url": "https://github.com/example-org/example-repo/pull/7",
                "base": {"repo": {"id": 99, "full_name": GH_REPO}},
                "head": {"sha": HEAD_SHA, "ref": "feat/x", "repo": {"full_name": GH_REPO}},
            }))
        writes.append(joined)
        return _proc(_http(500, {}))

    stale = pr_close_exec.close_github(
        provider, GH_REPO, 7, expected_head=HEAD_SHA, operation_id="op-stale-ref",
        token="tok", state_dir=tmp_path, runner=stale_branch_gh,
    )
    assert stale["ok"] is False
    assert stale["reason"] == "candidate-changed"
    assert stale["observed_head"] == OTHER_SHA
    assert writes == []

    # Comment succeeds, close is 403 rejected -> partial outcome preserved, zero duplicate comment on replay.
    partial_writes: list[str] = []

    def partial_gh(args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        joined = " ".join(args)
        if "graphql" in args:
            return _proc(json.dumps({"data": {"viewer": {"login": "octocat"}}}))
        if "/git/ref/heads/" in joined:
            return _proc(json.dumps({"ref": "refs/heads/feat/x", "object": {"type": "commit", "sha": HEAD_SHA}}))
        if "POST" in args and "/issues/7/comments" in joined:
            partial_writes.append("comment")
            return _proc(_http(201, {"id": 701, "html_url": "https://github.com/example-org/example-repo/pull/7#issuecomment-701"}))
        if "PATCH" in args and "/pulls/7" in joined:
            partial_writes.append("close")
            return _proc(_http(403, {"message": "Forbidden"}))
        return _proc(_http(200, {
            "number": 7, "state": "open", "merged": False, "html_url": "https://github.com/example-org/example-repo/pull/7",
            "base": {"repo": {"id": 99, "full_name": GH_REPO}},
            "head": {"sha": HEAD_SHA, "ref": "feat/x", "repo": {"full_name": GH_REPO}},
        }))

    first = pr_close_exec.close_github(
        provider, GH_REPO, 7, expected_head=HEAD_SHA, operation_id="op-partial-1",
        comment="Closing now", token="tok", state_dir=tmp_path, runner=partial_gh,
    )
    assert first["ok"] is False
    assert first["reason"] == "write-rejected"
    assert first["actions"] == {"comment": {"status": "confirmed"}, "close": {"status": "failed"}}
    assert first["receipt"]["comment"]["id"] == 701

    replay = pr_close_exec.close_github(
        provider, GH_REPO, 7, expected_head=HEAD_SHA, operation_id="op-partial-1",
        comment="Closing now", token="tok", state_dir=tmp_path, runner=partial_gh,
    )
    assert replay["ok"] is False
    assert replay["reconciled"] is True
    assert partial_writes == ["comment", "close"]


def test_gitea_close_and_readback_recovery(tmp_path: Path) -> None:
    provider = gitea_mod.GiteaProvider()
    pr_state = {"state": "open", "merged": False}
    read_count = {"n": 0}
    writes: list[str] = []

    def fake_curl(method: str, url: str, token: str, payload: Any = None) -> tuple[int, str]:
        _ = token
        if method == "GET" and url.endswith("/api/v1/user"):
            return 200, json.dumps({"login": "author-bot"})
        if method == "GET" and "/pulls/12" in url:
            read_count["n"] += 1
            if read_count["n"] == 2:
                # Simulate transient failure on post-write readback during attempt 1.
                return 503, "temporarily unavailable"
            return 200, json.dumps({
                "number": 12, "state": pr_state["state"], "merged": pr_state["merged"],
                "html_url": f"{GT_BASE}/{GT_REPO}/pulls/12",
                "base": {"repo": {"id": 44, "full_name": GT_REPO}},
                "head": {"sha": HEAD_SHA},
            })
        if method == "PATCH" and "/pulls/12" in url:
            writes.append("close")
            assert payload == {"state": "closed"}
            pr_state["state"] = "closed"
            # Gitea returns HTTP 201 Created on successful PR PATCH.
            return 201, json.dumps({"state": "closed", "html_url": f"{GT_BASE}/{GT_REPO}/pulls/12"})
        raise AssertionError(f"unexpected curl: {method} {url}")

    first = pr_close_exec.close_gitea(
        provider, GT_REPO, 12, expected_head=HEAD_SHA, operation_id="op-gt-recover",
        api_base=GT_BASE, token="tok", state_dir=tmp_path, curl_runner=fake_curl,
    )
    assert first["ok"] is False
    assert first["actions"]["close"]["status"] == "unknown"
    assert writes == ["close"]

    # Second call with same operation_id recovers via read-only readback without a second PATCH.
    recovered = pr_close_exec.close_gitea(
        provider, GT_REPO, 12, expected_head=HEAD_SHA, operation_id="op-gt-recover",
        api_base=GT_BASE, token="tok", state_dir=tmp_path, curl_runner=fake_curl,
    )
    assert recovered["ok"] is True
    assert recovered["reconciled"] is True
    assert recovered["actions"] == {"comment": {"status": "skipped"}, "close": {"status": "confirmed"}}
    assert writes == ["close"]


def test_ado_abandon_with_comment_and_terminal_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    provider = ado_mod.AzureDevOpsProvider()
    pr_state = {"status": "active", "head": HEAD_SHA, "actor_id": "ado-user-alice"}
    writes: list[str] = []

    monkeypatch.setattr(provider, "_auth_header", lambda token: ("Basic test", ""))

    def fake_rest(method: str, url: str, auth: str, body: str | None = None) -> tuple[int, str]:
        _ = auth
        if method == "GET" and "/_apis/connectionData" in url:
            return 200, json.dumps({"authorizedUser": {"id": pr_state["actor_id"]}})
        if method == "GET" and "/pullRequests/33" in url:
            return 200, json.dumps({
                "pullRequestId": 33,
                "status": pr_state["status"],
                "url": f"{ADO_ORG}/ExampleProject/_apis/git/repositories/ExampleRepo/pullRequests/33",
                "repository": {"id": "repo-guid", "name": "ExampleRepo", "project": {"id": "proj-guid", "name": "ExampleProject"}},
                "lastMergeSourceCommit": {"commitId": pr_state["head"]},
            })
        if method == "POST" and "/threads" in url:
            writes.append("comment")
            parsed = json.loads(body or "{}")
            assert parsed["comments"][0]["content"] == "Abandoning per operator direction."
            return 200, json.dumps({"id": 88})
        if method == "PATCH" and "/pullRequests/33" in url:
            writes.append("abandon")
            assert json.loads(body or "{}") == {"status": "abandoned"}
            pr_state["status"] = "abandoned"
            return 200, json.dumps({"status": "abandoned", "url": url})
        raise AssertionError(f"unexpected ADO REST call: {method} {url}")

    monkeypatch.setattr(provider, "_rest_call", fake_rest)

    res = pr_close_exec.close_azure_devops(
        provider, ADO_REPO, 33, expected_head=HEAD_SHA, operation_id="op-ado-1",
        comment="Abandoning per operator direction.", api_base=ADO_ORG, token="pat", state_dir=tmp_path,
    )
    assert res["ok"] is True
    assert res["provider"] == "azure-devops"
    assert res["actor"] == "ado-user-alice"
    assert res["actions"] == {"comment": {"status": "confirmed"}, "close": {"status": "confirmed"}}
    assert res["receipt"]["comment"] == {"thread_id": 88}
    assert writes == ["comment", "abandon"]

    # Switching ADO principal on the same operation_id must conflict, not replay Alice's receipt.
    pr_state["actor_id"] = "ado-user-bob"
    switched = pr_close_exec.close_azure_devops(
        provider, ADO_REPO, 33, expected_head=HEAD_SHA, operation_id="op-ado-1",
        comment="Abandoning per operator direction.", api_base=ADO_ORG, token="pat-bob", state_dir=tmp_path,
    )
    assert switched["ok"] is False
    assert switched["reason"] == "operation-conflict"
    pr_state["actor_id"] = "ado-user-alice"

    # Already-abandoned PR refuses with a fresh operation_id without writing.
    already = pr_close_exec.close_azure_devops(
        provider, ADO_REPO, 33, expected_head=HEAD_SHA, operation_id="op-ado-2",
        api_base=ADO_ORG, token="pat", state_dir=tmp_path,
    )
    assert already["ok"] is False
    assert already["reason"] == "already-closed"
    assert writes == ["comment", "abandon"]

    # Completed (merged) PR refuses as already-merged.
    pr_state["status"] = "completed"
    merged = pr_close_exec.close_azure_devops(
        provider, ADO_REPO, 33, expected_head=HEAD_SHA, operation_id="op-ado-3",
        api_base=ADO_ORG, token="pat", state_dir=tmp_path,
    )
    assert merged["ok"] is False
    assert merged["reason"] == "already-merged"


def test_front_door_project_unavailable_envelope_for_pr_author_close() -> None:
    with output.capture_json_output() as cap:
        rc = front_door_cli.unavailable_project_response(
            [
                "pr-author-close", "--repo", GH_REPO, "--number", "7",
                "--expected-head", HEAD_SHA, "--operation-id", "op-unavail",
                "--confirm", "--comment", "Closing", "--json",
            ],
            "no active project",
        )
    assert rc == 1
    payload = json.loads(cap.getvalue())
    assert payload["schema"] == pr_author_close.CLOSE_SCHEMA
    assert payload["ok"] is False
    assert payload["reason"] == "project-unavailable"
    assert payload["actions"] == {"comment": {"status": "not-attempted"}, "close": {"status": "not-attempted"}}


def test_cli_cmd_close_refuses_without_claimant_worktree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import pr_cli

    monkeypatch.setattr(pr_cli, "require_claimant_worktree", lambda verb: (None, f"{verb} needs claimant"))
    parser = argparse.ArgumentParser(allow_abbrev=False)
    pr_author_cli.add_parsers(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args([
        "pr-author-close", "--repo", GH_REPO, "--number", "7",
        "--expected-head", HEAD_SHA, "--operation-id", "op-claim-1", "--confirm", "--json",
    ])
    with output.capture_json_output() as cap:
        rc = pr_author_cli.cmd_close(args)
    assert rc == 1
    payload = json.loads(cap.getvalue())
    assert payload["schema"] == pr_author_close.CLOSE_SCHEMA
    assert payload["ok"] is False
    assert "needs claimant" in payload["error"]


def test_cross_provider_and_actor_mismatch_conflicts(tmp_path: Path) -> None:
    gh_provider = github_mod.GitHubProvider()
    gt_provider = gitea_mod.GiteaProvider()
    state = {"s": "open"}

    def gh_ok(args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        joined = " ".join(args)
        if "graphql" in args:
            return _proc(json.dumps({"data": {"viewer": {"login": "alice"}}}))
        if "/git/ref/heads/" in joined:
            return _proc(json.dumps({"ref": "refs/heads/feat/x", "object": {"type": "commit", "sha": HEAD_SHA}}))
        if "PATCH" in args:
            state["s"] = "closed"
            return _proc(_http(200, {"state": "closed", "html_url": "https://github.com/example-org/example-repo/pull/7"}))
        return _proc(_http(200, {
            "number": 7, "state": state["s"], "merged": False, "html_url": "https://github.com/example-org/example-repo/pull/7",
            "base": {"repo": {"id": 99, "full_name": GH_REPO}},
            "head": {"sha": HEAD_SHA, "ref": "feat/x", "repo": {"full_name": GH_REPO}},
        }))

    ok = pr_close_exec.close_github(
        gh_provider, GH_REPO, 7, expected_head=HEAD_SHA, operation_id="op-shared-1",
        token="tok", state_dir=tmp_path, runner=gh_ok,
    )
    assert ok["ok"] is True

    # Reusing the same operation_id against Gitea must refuse as operation-conflict.
    gt_conflict = pr_close_exec.close_gitea(
        gt_provider, GT_REPO, 7, expected_head=HEAD_SHA, operation_id="op-shared-1",
        api_base=GT_BASE, token="tok", state_dir=tmp_path,
        curl_runner=lambda m, u, t, p=None: (503, "down"),
    )
    assert gt_conflict["ok"] is False
    assert gt_conflict["reason"] == "operation-conflict"

    # Actor B hitting an outage after viewer lookup must NOT receive actor A's replay.
    def bob_outage(args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if "graphql" in args:
            return _proc(json.dumps({"data": {"viewer": {"login": "bob"}}}))
        return _proc(_http(503, {"message": "unavailable"}))

    actor_conflict = pr_close_exec.close_github(
        gh_provider, GH_REPO, 7, expected_head=HEAD_SHA, operation_id="op-shared-1",
        token="tok", state_dir=tmp_path, runner=bob_outage,
    )
    assert actor_conflict["ok"] is False
    assert actor_conflict["reason"] == "operation-conflict"


def test_readback_head_mismatch_refuses_confirmation_and_replay(tmp_path: Path) -> None:
    provider = github_mod.GitHubProvider()
    state = {"s": "open", "head": HEAD_SHA}
    writes: list[str] = []

    def pushed_during_patch(args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        joined = " ".join(args)
        if "graphql" in args:
            return _proc(json.dumps({"data": {"viewer": {"login": "octocat"}}}))
        if "/git/ref/heads/" in joined:
            return _proc(json.dumps({"ref": "refs/heads/feat/x", "object": {"type": "commit", "sha": state["head"]}}))
        if "PATCH" in args:
            writes.append("close")
            state["s"] = "closed"
            state["head"] = OTHER_SHA
            return _proc(_http(200, {"state": "closed", "html_url": "https://github.com/example-org/example-repo/pull/7"}))
        return _proc(_http(200, {
            "number": 7, "state": state["s"], "merged": False, "html_url": "https://github.com/example-org/example-repo/pull/7",
            "base": {"repo": {"id": 99, "full_name": GH_REPO}},
            "head": {"sha": state["head"], "ref": "feat/x", "repo": {"full_name": GH_REPO}},
        }))

    res = pr_close_exec.close_github(
        provider, GH_REPO, 7, expected_head=HEAD_SHA, operation_id="op-rb-mismatch",
        token="tok", state_dir=tmp_path, runner=pushed_during_patch,
    )
    assert res["ok"] is False
    assert res["reason"] == "candidate-changed"
    assert res["actions"]["close"]["status"] == "unknown"
    assert res["receipt"]["closed_head"] == OTHER_SHA

    # Replay must not promote the mismatched head to confirmed.
    replay = pr_close_exec.close_github(
        provider, GH_REPO, 7, expected_head=HEAD_SHA, operation_id="op-rb-mismatch",
        token="tok", state_dir=tmp_path, runner=pushed_during_patch,
    )
    assert replay["ok"] is False
    assert replay["reason"] == "candidate-changed"
    assert writes == ["close"]


def test_revalidation_after_comment_aborts_close_when_head_moves(tmp_path: Path) -> None:
    provider = github_mod.GitHubProvider()
    state = {"head": HEAD_SHA}
    writes: list[str] = []

    def head_moves_during_comment(args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        joined = " ".join(args)
        if "graphql" in args:
            return _proc(json.dumps({"data": {"viewer": {"login": "octocat"}}}))
        if "/git/ref/heads/" in joined:
            return _proc(json.dumps({"ref": "refs/heads/feat/x", "object": {"type": "commit", "sha": state["head"]}}))
        if "POST" in args and "/issues/7/comments" in joined:
            writes.append("comment")
            state["head"] = OTHER_SHA  # concurrent push lands while comment POST runs
            return _proc(_http(201, {"id": 808, "html_url": "https://github.com/example-org/example-repo/pull/7#issuecomment-808"}))
        if "PATCH" in args:
            writes.append("close")
            return _proc(_http(200, {"state": "closed"}))
        return _proc(_http(200, {
            "number": 7, "state": "open", "merged": False, "html_url": "https://github.com/example-org/example-repo/pull/7",
            "base": {"repo": {"id": 99, "full_name": GH_REPO}},
            "head": {"sha": state["head"], "ref": "feat/x", "repo": {"full_name": GH_REPO}},
        }))

    res = pr_close_exec.close_github(
        provider, GH_REPO, 7, expected_head=HEAD_SHA, operation_id="op-reval-comment",
        comment="Closing candidate A", token="tok", state_dir=tmp_path, runner=head_moves_during_comment,
    )
    assert res["ok"] is False
    assert res["reason"] == "candidate-changed"
    assert res["actions"] == {"comment": {"status": "confirmed"}, "close": {"status": "not-attempted"}}
    assert res["receipt"]["comment"]["id"] == 808
    assert writes == ["comment"]


def test_interruption_after_comment_preserves_confirmed_comment_receipt_offline(tmp_path: Path) -> None:
    provider = github_mod.GitHubProvider()

    class _CrashDuringPatch(BaseException):
        pass

    def crash_on_patch(args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        joined = " ".join(args)
        if "graphql" in args:
            return _proc(json.dumps({"data": {"viewer": {"login": "octocat"}}}))
        if "/git/ref/heads/" in joined:
            return _proc(json.dumps({"ref": "refs/heads/feat/x", "object": {"type": "commit", "sha": HEAD_SHA}}))
        if "POST" in args and "/issues/7/comments" in joined:
            return _proc(_http(201, {"id": 909, "html_url": "https://github.com/example-org/example-repo/pull/7#issuecomment-909"}))
        if "PATCH" in args:
            raise _CrashDuringPatch("simulated SIGKILL")
        return _proc(_http(200, {
            "number": 7, "state": "open", "merged": False, "html_url": "https://github.com/example-org/example-repo/pull/7",
            "base": {"repo": {"id": 99, "full_name": GH_REPO}},
            "head": {"sha": HEAD_SHA, "ref": "feat/x", "repo": {"full_name": GH_REPO}},
        }))

    with pytest.raises(_CrashDuringPatch):
        pr_close_exec.close_github(
            provider, GH_REPO, 7, expected_head=HEAD_SHA, operation_id="op-crash-after-comment",
            comment="Closing before crash", token="tok", state_dir=tmp_path, runner=crash_on_patch,
        )

    offline = pr_close_exec.close_github(
        provider, GH_REPO, 7, expected_head=HEAD_SHA, operation_id="op-crash-after-comment",
        comment="Closing before crash", token=None, token_error="offline", state_dir=tmp_path,
        runner=crash_on_patch,
    )
    assert offline["ok"] is False
    assert offline["reconciled"] is True
    assert offline["actions"] == {"comment": {"status": "confirmed"}, "close": {"status": "unknown"}}
    assert offline["receipt"]["comment"]["id"] == 909


def test_cli_cmd_close_rejects_explicit_empty_comment_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import pr_cli

    monkeypatch.setattr(pr_cli, "require_claimant_worktree", lambda _verb: ("wt-1", ""))
    monkeypatch.setattr(pr_author_cli, "load_author_config", lambda *_a, **_kw: _make_config())
    parser = argparse.ArgumentParser(allow_abbrev=False)
    pr_author_cli.add_parsers(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args([
        "pr-author-close", "--repo", GH_REPO, "--number", "7",
        "--expected-head", HEAD_SHA, "--operation-id", "op-empty-file",
        "--confirm", "--comment-file", "", "--json",
    ])
    with output.capture_json_output() as cap:
        rc = pr_author_cli.cmd_close(args)
    assert rc == 1
    payload = json.loads(cap.getvalue())
    assert payload["ok"] is False
    assert payload["actions"] == {"comment": {"status": "not-attempted"}, "close": {"status": "not-attempted"}}
    assert "comment-file" in payload["error"]


def test_gitea_default_curl_uses_payload_stdin_and_accepts_201(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = gitea_mod.GiteaProvider()
    pr_state = {"state": "open"}
    curl_calls: list[tuple[str, bool]] = []

    def fake_provider_curl(
        method: str, url: str, token: str, *, payload: Any = None, payload_stdin: bool = False,
    ) -> tuple[int, str]:
        _ = token
        curl_calls.append((method, payload_stdin))
        if method == "GET" and url.endswith("/api/v1/user"):
            return 200, json.dumps({"login": "author-bot"})
        if method == "GET" and "/pulls/15" in url:
            return 200, json.dumps({
                "number": 15, "state": pr_state["state"], "merged": False,
                "html_url": f"{GT_BASE}/{GT_REPO}/pulls/15",
                "base": {"repo": {"id": 44, "full_name": GT_REPO}},
                "head": {"sha": HEAD_SHA},
            })
        if method == "POST" and "/comments" in url:
            assert payload_stdin is True
            assert isinstance(payload, dict) and payload.get("body")
            return 201, json.dumps({"id": 612, "html_url": f"{GT_BASE}/{GT_REPO}/pulls/15#issuecomment-612"})
        if method == "PATCH" and "/pulls/15" in url:
            assert payload_stdin is True
            pr_state["state"] = "closed"
            return 201, json.dumps({"state": "closed", "html_url": f"{GT_BASE}/{GT_REPO}/pulls/15"})
        raise AssertionError(f"unexpected curl: {method} {url}")

    monkeypatch.setattr(provider, "_curl", fake_provider_curl)
    res = pr_close_exec.close_gitea(
        provider, GT_REPO, 15, expected_head=HEAD_SHA, operation_id="op-gt-stdin-201",
        comment="Large UTF-8 comment " + ("é" * 200),
        api_base=GT_BASE, token="tok", state_dir=tmp_path,
    )
    assert res["ok"] is True
    assert res["actions"] == {"comment": {"status": "confirmed"}, "close": {"status": "confirmed"}}
    assert ("POST", True) in curl_calls
    assert ("PATCH", True) in curl_calls
    assert ("GET", False) in curl_calls



