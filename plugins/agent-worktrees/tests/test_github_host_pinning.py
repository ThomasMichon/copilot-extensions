"""Regression coverage for GitHub host and enterprise-token pinning across provider paths."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from agent_worktrees.providers import github as github_mod
from agent_worktrees.providers import github_bar

_GHE_API = "https://ghe.example.com/api/v3"
_GHE_HOST = "ghe.example.com"
_TOKEN = "tok-enterprise-123"


def _proc(stdout: str = "", *, returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh"], returncode, stdout, stderr)


def _assert_ghe_env(env: dict[str, str] | None) -> None:
    assert env is not None
    assert env["GH_HOST"] == _GHE_HOST
    assert env["GH_TOKEN"] == _TOKEN
    assert env["GH_ENTERPRISE_TOKEN"] == _TOKEN


def test_env_sets_enterprise_token_only_for_non_dotcom_hosts() -> None:
    provider = github_mod.GitHubProvider()
    dotcom = provider._env(_TOKEN, host="github.com")
    assert dotcom == {"GH_TOKEN": _TOKEN, "GH_HOST": "github.com"}
    ghe = provider._env(_TOKEN, host=_GHE_HOST)
    assert ghe == {"GH_TOKEN": _TOKEN, "GH_ENTERPRISE_TOKEN": _TOKEN, "GH_HOST": _GHE_HOST}
    no_tok = provider._env(None, host=_GHE_HOST)
    assert no_tok == {"GH_HOST": _GHE_HOST}


def test_mutations_and_label_ops_pin_ghe_host_and_enterprise_token(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run(args: list[str], *, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(args), env))
        return _proc("{}")

    monkeypatch.setattr(github_mod, "run_cli", fake_run)
    provider = github_mod.GitHubProvider()

    assert provider.publish_source_marker("org/repo", 9, "marker", api_base=_GHE_API, token=_TOKEN) == ""
    assert provider.remove_label("org/repo", 9, "hold", api_base=_GHE_API, token=_TOKEN) == ""
    assert provider.mark_ready("org/repo", 9, api_base=_GHE_API, token=_TOKEN) == ""
    assert provider.request_auto_complete(
        "org/repo", 9, api_base=_GHE_API, token=_TOKEN, automerge_label="auto-merge",
    ) == ""
    assert provider.post_comment("org/repo", 9, "hello", api_base=_GHE_API, token=_TOKEN) == ""
    assert provider.submit_review("org/repo", 9, event="APPROVED", body="lgtm", api_base=_GHE_API, token=_TOKEN) == ""

    assert len(calls) == 6
    for _args, env in calls:
        _assert_ghe_env(env)
    # remove_label must also pin --hostname on gh api.
    remove_args = calls[1][0]
    assert remove_args[remove_args.index("--hostname") + 1] == _GHE_HOST


def test_repo_policy_and_forks_pin_ghe_host_and_enterprise_token(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run(args: list[str], *, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(args), env))
        if "user" in args:
            return _proc("alice\n")
        if args[-1].endswith("/forks"):
            return _proc(json.dumps({"clone_url": "https://ghe.example.com/alice/repo.git", "owner": {"login": "alice"}}))
        if "protection" in args[-1]:
            return _proc(json.dumps({"required_pull_request_reviews": None, "required_status_checks": None}))
        return _proc(json.dumps({"allow_squash_merge": True, "permissions": {"push": True}}))

    monkeypatch.setattr(github_mod, "run_cli", fake_run)
    provider = github_mod.GitHubProvider()

    policy = provider.get_repo_policy("org/repo", default_branch="main", api_base=_GHE_API, token=_TOKEN)
    assert policy.supported is True
    fork = provider.ensure_fork("org/repo", api_base=_GHE_API, token=_TOKEN)
    assert fork == ("alice", "https://ghe.example.com/alice/repo.git")

    assert len(calls) == 4
    for _args, env in calls:
        _assert_ghe_env(env)


def test_graphql_threads_and_resolve_pin_ghe_host_and_enterprise_token(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, str] | None]] = []
    threads_payload = {
        "data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [
            {
                "id": "PRRT_1", "isResolved": False, "isOutdated": False, "path": "a.py",
                "comments": {"nodes": [{"author": {"login": "rev"}, "body": "fix"}]},
            },
        ]}}}},
    }

    def fake_run(args: list[str], *, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(args), env))
        if any("resolveReviewThread" in a for a in args):
            return _proc(json.dumps({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}))
        return _proc(json.dumps(threads_payload))

    monkeypatch.setattr(github_mod, "run_cli", fake_run)
    provider = github_mod.GitHubProvider()

    threads = provider.get_comment_threads("org/repo", 7, api_base=_GHE_API, token=_TOKEN)
    assert len(threads.threads) == 1
    assert provider.resolve_threads("org/repo", 7, api_base=_GHE_API, token=_TOKEN) == ""

    assert len(calls) == 3
    for args, env in calls:
        assert args[args.index("--hostname") + 1] == _GHE_HOST
        _assert_ghe_env(env)


def test_snapshot_observe_head_review_gate_and_bar_pin_ghe_host(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, str] | None]] = []
    pr_payload = {
        "number": 5, "state": "open", "draft": False, "title": "t",
        "head": {"sha": "a" * 40, "ref": "feat"}, "base": {"ref": "main"},
        "mergeable": True, "mergeable_state": "clean", "labels": [],
    }

    def fake_run(args: list[str], *, env: dict[str, str] | None = None, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(args), env))
        joined = " ".join(args)
        if "--include" in args:
            return _proc("HTTP/1.1 200 OK\nDate: Thu, 10 Dec 2026 12:00:00 GMT\n\n" + json.dumps(pr_payload))
        if "reviewDecision,baseRefName" in joined:
            return _proc(json.dumps({"reviewDecision": "REVIEW_REQUIRED", "baseRefName": "main"}))
        if "/rules/branches/" in joined:
            return _proc(json.dumps([{"type": "pull_request", "ruleset_id": 42}]))
        if "/rulesets/42" in joined:
            return _proc(json.dumps({"current_user_can_bypass": "always"}))
        if "/reviews" in joined:
            return _proc("[]")
        if "/check-runs" in joined:
            return _proc(json.dumps({"total_count": 0, "check_runs": []}))
        if "/status" in joined:
            return _proc(json.dumps({"state": "success", "statuses": []}))
        return _proc(json.dumps(pr_payload))

    monkeypatch.setattr(github_mod, "run_cli", fake_run)
    provider = github_mod.GitHubProvider()

    snap = provider.get_snapshot("org/repo", 5, api_base=_GHE_API, token=_TOKEN)
    assert snap.pr_state == "open"
    obs = provider.observe_head("org/repo", 5, api_base=_GHE_API, token=_TOKEN)
    assert obs.head_sha == "a" * 40
    required, can_bypass = provider.pull_review_gate("org/repo", 5, api_base=_GHE_API, token=_TOKEN)
    assert (required, can_bypass) == (True, True)

    assert len(calls) >= 7
    for _args, env in calls:
        _assert_ghe_env(env)

    bar_calls: list[dict[str, str] | None] = []

    def fake_bar(args: list[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        bar_calls.append(env)
        return _proc("", returncode=1, stderr="stop")

    bar = github_bar.read_bar("org/repo", 5, host=_GHE_HOST, token=_TOKEN, run=fake_bar)
    assert "pr" in bar.errors
    assert len(bar_calls) == 1
    _assert_ghe_env(bar_calls[0])
