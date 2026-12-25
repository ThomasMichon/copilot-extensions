"""Synthetic GraphQL controls for explicit GitHub draft-only readiness."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from agent_worktrees import __main__ as cli
from agent_worktrees import config as cfg, front_door_cli, output, pr_author_cli, pr_cli, pr_config, pr_readiness
from agent_worktrees.providers import github, github_readiness

REPO = "octo/widget"
PR_ID = "PR_kwDOAA0007"


def _github_provider() -> github.GitHubProvider:
    factory: Any = github.GitHubProvider
    provider: github.GitHubProvider = factory()
    return provider


class GitHubReadyBackend:
    def __init__(self, *, host: str = "github.com", is_draft: bool = True) -> None:
        self.host = host
        self.repo_slug = REPO
        self.pull: dict[str, Any] = {
            "id": PR_ID,
            "number": 7,
            "state": "OPEN",
            "isDraft": is_draft,
        }
        self.calls: list[dict[str, Any]] = []
        self.mutations: list[str] = []
        self.fault = ""

    def run_cli(
        self, args: list[str], *, env: dict[str, str] | None = None, **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        _ = kwargs
        host = args[args.index("--hostname") + 1]
        assert host == self.host
        fields: dict[str, str] = {}
        i = 0
        while i < len(args):
            if args[i] in ("-f", "-F") and i + 1 < len(args):
                key, _, value = args[i + 1].partition("=")
                fields[key] = value
                i += 2
            else:
                i += 1
        query = fields.get("query", "")
        self.calls.append({"host": host, "fields": fields, "env": dict(env or {})})

        if "markPullRequestReadyForReview(" in query:
            pid = fields["pullRequestId"]
            self.mutations.append(pid)
            if self.fault == "reject-forbidden":
                return subprocess.CompletedProcess(
                    args,
                    1,
                    json.dumps({
                        "data": {"markPullRequestReadyForReview": None},
                        "errors": [{"type": "FORBIDDEN", "message": "Resource not accessible"}],
                    }),
                    "",
                )
            if self.fault == "reject-unprocessable":
                return subprocess.CompletedProcess(
                    args,
                    1,
                    json.dumps({
                        "data": {"markPullRequestReadyForReview": None},
                        "errors": [{"type": "UNPROCESSABLE", "message": "Pull request cannot be marked ready"}],
                    }),
                    "",
                )
            if self.fault == "rate-limited":
                return subprocess.CompletedProcess(
                    args,
                    1,
                    json.dumps({
                        "data": {"markPullRequestReadyForReview": None},
                        "errors": [{"type": "RATE_LIMITED", "message": "Rate limit exceeded"}],
                    }),
                    "",
                )
            if self.fault == "timeout":
                raise subprocess.TimeoutExpired(args, 30)
            if self.fault == "transport":
                return subprocess.CompletedProcess(args, 1, "", "connection reset")
            if self.fault == "malformed":
                return subprocess.CompletedProcess(args, 0, "not-json", "")
            if self.fault == "list-data":
                return subprocess.CompletedProcess(args, 0, json.dumps({"data": [1]}), "")
            if self.fault == "list-mutation":
                return subprocess.CompletedProcess(
                    args, 0, json.dumps({"data": {"markPullRequestReadyForReview": [1]}}), "",
                )
            if self.fault != "still-draft":
                self.pull["isDraft"] = False
            mutated = dict(self.pull)
            if self.fault == "wrong-id":
                mutated["id"] = "PR_OTHER"
            return subprocess.CompletedProcess(
                args,
                0,
                json.dumps({"data": {"markPullRequestReadyForReview": {"pullRequest": mutated}}}),
                "",
            )

        if "pullRequest(number:$number)" in query:
            if not self.mutations and self.fault == "preflight-list-data":
                return subprocess.CompletedProcess(args, 0, json.dumps({"data": [1]}), "")
            if self.mutations:
                if self.fault == "readback-error":
                    return subprocess.CompletedProcess(args, 1, "", "readback transport failure")
                if self.fault == "readback-list-data":
                    return subprocess.CompletedProcess(args, 0, json.dumps({"data": [1]}), "")
                if self.fault == "readback-merged":
                    self.pull["state"] = "MERGED"
                if self.fault == "readback-wrong-id":
                    self.pull["id"] = "PR_CHANGED"
            return subprocess.CompletedProcess(
                args,
                0,
                json.dumps({
                    "data": {
                        "repository": {
                            "nameWithOwner": self.repo_slug,
                            "pullRequest": dict(self.pull),
                        }
                    }
                }),
                "",
            )

        raise AssertionError(f"Unexpected GraphQL query: {query}")


def _configure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    backend: GitHubReadyBackend,
    *,
    api_base: str = "",
) -> cfg.Config:
    repo = cfg.RepoConfig(
        anchor=str(tmp_path),
        worktree_root=str(tmp_path / "worktrees"),
        pr=cfg.PRConfig(enabled=True, provider="github", repository=REPO, api_base=api_base),
    )
    config = cfg.Config(
        srcroot=str(tmp_path),
        machine="test",
        platform="linux",
        repo_name="caller",
        repos={"caller": repo},
    )
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    monkeypatch.setattr(front_door_cli, "resolve_invocation_project", lambda *a, **k: True)
    monkeypatch.setattr(pr_cli, "require_claimant_worktree", lambda *a, **k: ("claimant", ""))
    monkeypatch.setattr(
        pr_config,
        "resolve_repo_config_for_slug",
        lambda *a, **k: pr_config.ForeignRepoResolution(repo, REPO),
    )
    from agent_worktrees import providers

    monkeypatch.setattr(providers, "account_token_for_slug", lambda *a, **k: "gh-fixture-token")
    monkeypatch.setattr(github_readiness, "run_cli", backend.run_cli)
    return config


def test_github_readiness_graphql_queries_have_balanced_braces() -> None:
    for query in (github_readiness._READ_QUERY, github_readiness._MARK_READY_MUTATION):
        depth = 0
        for ch in query:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                assert depth >= 0
        assert depth == 0


def test_github_ready_marks_draft_ready_once_and_refuses_when_already_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubReadyBackend(is_draft=True)
    _configure(monkeypatch, tmp_path, backend)

    result = github_readiness.ready(_github_provider(), REPO, 7, token="gh-fixture-token")
    assert result == pr_readiness.outcome(REPO, 7, provider="github", status="confirmed")
    assert backend.pull["isDraft"] is False
    assert backend.mutations == [PR_ID]
    assert len(backend.calls) == 3

    again = github_readiness.ready(_github_provider(), REPO, 7, token="gh-fixture-token")
    assert again["ok"] is False
    assert again["actions"]["draft"]["status"] == "not-attempted"
    assert "already ready" in again["error"]
    assert backend.mutations == [PR_ID]


@pytest.mark.parametrize("damage", [
    {"id": ""},
    {"number": 8},
    {"number": True},
    {"state": "CLOSED"},
    {"state": "MERGED"},
    {"isDraft": None},
    {"isDraft": "true"},
])
def test_github_ready_refuses_invalid_or_terminal_preflight_before_mutation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, damage: dict[str, Any],
) -> None:
    backend = GitHubReadyBackend(is_draft=True)
    backend.pull.update(damage)
    _configure(monkeypatch, tmp_path, backend)

    result = github_readiness.ready(_github_provider(), REPO, 7, token="gh-fixture-token")
    assert result["ok"] is False
    assert result["actions"]["draft"]["status"] == "not-attempted"
    assert not backend.mutations


def test_github_ready_refuses_mismatched_repository_slug(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubReadyBackend(is_draft=True)
    backend.repo_slug = "other/widget"
    _configure(monkeypatch, tmp_path, backend)

    result = github_readiness.ready(_github_provider(), REPO, 7, token="gh-fixture-token")
    assert result["ok"] is False
    assert result["actions"]["draft"]["status"] == "not-attempted"
    assert not backend.mutations


@pytest.mark.parametrize("fault,expected_status", [
    ("reject-forbidden", "failed"),
    ("reject-unprocessable", "failed"),
    ("still-draft", "failed"),
    ("rate-limited", "unknown"),
    ("timeout", "unknown"),
    ("transport", "unknown"),
    ("malformed", "unknown"),
    ("list-data", "unknown"),
    ("list-mutation", "unknown"),
    ("wrong-id", "unknown"),
    ("readback-error", "unknown"),
    ("readback-list-data", "unknown"),
    ("readback-merged", "unknown"),
    ("readback-wrong-id", "unknown"),
])
def test_github_ready_classifies_rejection_vs_unknown_without_replay(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: str, expected_status: str,
) -> None:
    backend = GitHubReadyBackend(is_draft=True)
    backend.fault = fault
    _configure(monkeypatch, tmp_path, backend)

    result = github_readiness.ready(_github_provider(), REPO, 7, token="gh-fixture-token")
    assert result["ok"] is False
    assert result["actions"]["draft"]["status"] == expected_status
    assert result["error"]
    assert backend.mutations == [PR_ID]


def test_github_ready_preflight_list_data_returns_not_attempted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubReadyBackend(is_draft=True)
    backend.fault = "preflight-list-data"
    _configure(monkeypatch, tmp_path, backend)

    result = github_readiness.ready(_github_provider(), REPO, 7, token="gh-fixture-token")
    assert result["ok"] is False
    assert result["actions"]["draft"]["status"] == "not-attempted"
    assert result["error"]
    assert not backend.mutations


def test_github_ready_normalizes_ghes_and_api_github_endpoints(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubReadyBackend(host="github.corp.example", is_draft=True)
    _configure(monkeypatch, tmp_path, backend, api_base="https://github.corp.example")

    result = github_readiness.ready(
        _github_provider(), REPO, 7, api_base="https://github.corp.example", token="ghes-tok",
    )
    assert result["actions"]["draft"]["status"] == "confirmed"
    assert all(call["host"] == "github.corp.example" for call in backend.calls)
    assert any(call["env"].get("GH_ENTERPRISE_TOKEN") == "ghes-tok" for call in backend.calls)

    backend_api = GitHubReadyBackend(host="github.com", is_draft=True)
    _configure(monkeypatch, tmp_path, backend_api, api_base="https://api.github.com")
    res_api = github_readiness.ready(
        _github_provider(), REPO, 7, api_base="https://api.github.com", token="gh-tok",
    )
    assert res_api["actions"]["draft"]["status"] == "confirmed"
    assert all(call["host"] == "github.com" for call in backend_api.calls)


def test_github_capabilities_and_native_frontend_ready_end_to_end(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    backend = GitHubReadyBackend(is_draft=True)
    config = _configure(monkeypatch, tmp_path, backend)
    caps = pr_author_cli.capabilities(config, REPO)
    assert caps["provider"] == "github"
    assert caps["operations"]["draft-ready"] is True

    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "agent-pull-requests" / "src"))
    from agent_pull_requests import __main__ as frontend, native_author

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        _ = kwargs
        with output.capture_json_output() as capture, redirect_stdout(StringIO()):
            code = cli.main(argv[1:])
        return subprocess.CompletedProcess(argv, code, capture.getvalue(), "")

    monkeypatch.setattr(native_author, "run_command", run)
    monkeypatch.setattr(frontend, "_WATCH_INVOCATION", None)
    selector = tmp_path / "worktrees"
    selector.touch()

    assert frontend.main([
        "ready", "--repo", REPO, "--number", "7",
        "--worktrees-command", str(selector), "--json",
    ]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body == pr_readiness.outcome(REPO, 7, provider="github", status="confirmed")
    assert backend.mutations == [PR_ID]
