"""Synthetic GraphQL transport controls for GitHub selected-thread resolve/reopen."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from agent_worktrees import __main__ as cli, config as cfg, front_door_cli, output, pr_author_cli, pr_cli, pr_config
from agent_worktrees import pr_ado_remediation, pr_thread_resolution
from agent_worktrees.providers import github, github_thread_resolution, github_threads

REPO = "octo/widget"
THREAD_A = "PRRT_kwDOAA0001"
THREAD_B = "PRRT_kwDOAA0002"
REPO_ID = "R_kgDOAA0001"
PR_ID = "PR_kwDOAA0007"
HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40


def _github_provider() -> github.GitHubProvider:
    factory: Any = github.GitHubProvider
    provider: github.GitHubProvider = factory()
    return provider


class GitHubBackend:
    """Deterministic GitHub GraphQL fixture for selected-thread tests."""

    def __init__(self, *, resolved: bool = False, outdated: bool = False, host: str = "github.com") -> None:
        self.host = host
        self.actor = "reviewer-bot"
        self.viewer_permission: str | None = "WRITE"
        self.viewer_can_resolve: bool | None = None
        self.viewer_can_unresolve: bool | None = None
        self.dynamic_capabilities = False
        self.pr_author = "pr-author"
        self.pr_state = "OPEN"
        self.repo_id = REPO_ID
        self.repo_slug = REPO
        self.pr_id = PR_ID
        self.pr_number = 7
        self.source_repo_id = REPO_ID
        self.source_repo_slug = REPO
        self.source_owner = "octo"
        self.head_ref = "feature/selected-threads"
        self.base_ref = "main"
        self.head_sha = HEAD_SHA
        self.base_sha = BASE_SHA
        self.threads: dict[str, dict[str, Any]] = {
            THREAD_A: {
                "id": THREAD_A,
                "isResolved": resolved,
                "isOutdated": outdated,
                "path": "src/app.py",
                "line": 42,
                "originalLine": 40,
                "pullRequest": {
                    "id": PR_ID,
                    "number": 7,
                    "repository": {"id": REPO_ID, "nameWithOwner": REPO},
                },
                "comments": [
                    {
                        "id": "PRRC_kwDO001",
                        "databaseId": 1001,
                        "author": {"login": "reviewer-bot"},
                        "body": "Please tighten this check.",
                        "createdAt": "2026-12-10T01:00:00Z",
                        "updatedAt": "2026-12-10T01:00:00Z",
                        "commit": {"oid": HEAD_SHA},
                        "originalCommit": {"oid": HEAD_SHA},
                    }
                ],
            },
            THREAD_B: {
                "id": THREAD_B,
                "isResolved": False,
                "isOutdated": False,
                "path": "src/other.py",
                "line": 12,
                "originalLine": 12,
                "pullRequest": {
                    "id": PR_ID,
                    "number": 7,
                    "repository": {"id": REPO_ID, "nameWithOwner": REPO},
                },
                "comments": [
                    {
                        "id": "PRRC_kwDO002",
                        "databaseId": 1002,
                        "author": {"login": "reviewer-bot"},
                        "body": "Sibling thread must stay untouched.",
                        "createdAt": "2026-12-10T01:05:00Z",
                        "updatedAt": "2026-12-10T01:05:00Z",
                        "commit": {"oid": HEAD_SHA},
                        "originalCommit": {"oid": HEAD_SHA},
                    }
                ],
            },
        }
        self.calls: list[dict[str, Any]] = []
        self.mutations: list[tuple[str, str]] = []
        self.fault = ""
        self.context_reads = 0
        self.on_context: Any = None
        self.paginated_comments = False

    def _pull_payload(self) -> dict[str, Any]:
        return {
            "id": self.pr_id,
            "number": self.pr_number,
            "state": self.pr_state,
            "headRefName": self.head_ref,
            "baseRefName": self.base_ref,
            "headRefOid": self.head_sha,
            "baseRefOid": self.base_sha,
            "headRepository": (
                {"id": self.source_repo_id, "nameWithOwner": self.source_repo_slug}
                if self.source_repo_id
                else None
            ),
            "headRepositoryOwner": {"login": self.source_owner} if self.source_owner else None,
            "author": {"login": self.pr_author} if self.pr_author else None,
        }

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

        if "resolveReviewThread(" in query or "unresolveReviewThread(" in query:
            reopening = "unresolveReviewThread(" in query
            field_name = "unresolveReviewThread" if reopening else "resolveReviewThread"
            tid = fields["threadId"]
            self.mutations.append((field_name, tid))
            if self.fault == "reject-forbidden":
                payload = {
                    "data": {field_name: None},
                    "errors": [{"type": "FORBIDDEN", "message": "Resource not accessible by integration"}],
                }
                return subprocess.CompletedProcess(args, 1, json.dumps(payload), "")
            if self.fault == "reject-not-found":
                payload = {
                    "data": {field_name: None},
                    "errors": [{"type": "NOT_FOUND", "message": "Could not resolve to a node"}],
                }
                return subprocess.CompletedProcess(args, 1, json.dumps(payload), "")
            if self.fault == "timeout":
                raise subprocess.TimeoutExpired(args, 30)
            if self.fault == "transport-error":
                return subprocess.CompletedProcess(args, 1, "", "connection reset by peer")
            if self.fault == "rate-limited":
                payload = {
                    "data": {field_name: None},
                    "errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}],
                }
                return subprocess.CompletedProcess(args, 1, json.dumps(payload), "")
            target_thread = self.threads[tid]
            target_thread["isResolved"] = not reopening
            if self.fault == "crash-after":
                raise SystemExit(19)
            if self.fault == "lost-after":
                raise OSError("response lost after GraphQL commit")
            if self.fault == "malformed-mutation":
                return subprocess.CompletedProcess(args, 0, "not-json", "")
            if self.fault == "edited-during-dispatch":
                target_thread["comments"][0]["body"] = "Concurrently modified text."
            if self.fault == "candidate-moved-after":
                self.head_sha = "f" * 40
            if self.fault == "wrong-mutation-id":
                return subprocess.CompletedProcess(
                    args,
                    0,
                    json.dumps({
                        "data": {
                            field_name: {
                                "thread": {
                                    "id": THREAD_B,
                                    "isResolved": not reopening,
                                    "isOutdated": target_thread["isOutdated"],
                                    "path": target_thread["path"],
                                    "line": target_thread["line"],
                                    "originalLine": target_thread["originalLine"],
                                }
                            }
                        }
                    }),
                    "",
                )
            return subprocess.CompletedProcess(
                args,
                0,
                json.dumps({
                    "data": {
                        field_name: {
                            "thread": {
                                "id": target_thread["id"],
                                "isResolved": target_thread["isResolved"],
                                "isOutdated": target_thread["isOutdated"],
                                "path": target_thread["path"],
                                "line": target_thread["line"],
                                "originalLine": target_thread["originalLine"],
                            }
                        }
                    }
                }),
                "",
            )

        if "reviewThreads(" in query:
            nodes = []
            for thread in self.threads.values():
                all_comments = thread["comments"]
                if self.paginated_comments and len(all_comments) > 1:
                    first_comments = all_comments[:1]
                    page_info = {"hasNextPage": True, "endCursor": "c1"}
                else:
                    first_comments = all_comments
                    page_info = {"hasNextPage": False, "endCursor": None}
                nodes.append({
                    "id": thread["id"],
                    "isResolved": thread["isResolved"],
                    "isOutdated": thread["isOutdated"],
                    "path": thread["path"],
                    "line": thread["line"],
                    "originalLine": thread["originalLine"],
                    "comments": {"pageInfo": page_info, "nodes": deepcopy(first_comments)},
                })
            return subprocess.CompletedProcess(
                args,
                0,
                json.dumps({
                    "data": {
                        "repository": {
                            "id": self.repo_id,
                            "nameWithOwner": self.repo_slug,
                            "pullRequest": {
                                **self._pull_payload(),
                                "reviewThreads": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": nodes,
                                },
                            },
                        }
                    }
                }),
                "",
            )

        if "viewer{login}" in query:
            if "viewerPermission" in query:
                self.context_reads += 1
                if self.on_context is not None:
                    self.on_context(self)
                return subprocess.CompletedProcess(
                    args,
                    0,
                    json.dumps({
                        "data": {
                            "viewer": {"login": self.actor} if self.actor else None,
                            "repository": {
                                "id": self.repo_id,
                                "nameWithOwner": self.repo_slug,
                                "viewerPermission": self.viewer_permission,
                                "pullRequest": self._pull_payload(),
                            },
                        }
                    }),
                    "",
                )
            return subprocess.CompletedProcess(
                args,
                0,
                json.dumps({
                    "data": {
                        "viewer": {"login": self.actor} if self.actor else None,
                        "repository": {
                            "id": self.repo_id,
                            "nameWithOwner": self.repo_slug,
                            "pullRequest": {"id": self.pr_id, "number": self.pr_number},
                        },
                    }
                }),
                "",
            )

        if "node(id:$threadId)" in query:
            tid = fields["threadId"]
            matched_thread = self.threads.get(tid)
            if matched_thread is None:
                return subprocess.CompletedProcess(args, 0, json.dumps({"data": {"node": None}}), "")
            after = fields.get("after")
            all_comments = matched_thread["comments"]
            if self.paginated_comments and len(all_comments) > 1:
                if after is None:
                    page_comments = all_comments[:1]
                    page_info = {"hasNextPage": True, "endCursor": "c1"}
                else:
                    page_comments = all_comments[1:]
                    page_info = {"hasNextPage": False, "endCursor": None}
            else:
                page_comments = all_comments
                page_info = {"hasNextPage": False, "endCursor": None}
            node_payload: dict[str, Any] = {
                "id": matched_thread["id"],
                "isResolved": matched_thread["isResolved"],
                "isOutdated": matched_thread["isOutdated"],
                "path": matched_thread["path"],
                "line": matched_thread["line"],
                "originalLine": matched_thread["originalLine"],
                "pullRequest": deepcopy(matched_thread["pullRequest"]),
                "comments": {"pageInfo": page_info, "nodes": deepcopy(page_comments)},
            }
            if self.dynamic_capabilities:
                node_payload["viewerCanResolve"] = not matched_thread["isResolved"]
                node_payload["viewerCanUnresolve"] = bool(matched_thread["isResolved"])
            else:
                if self.viewer_can_resolve is not None:
                    node_payload["viewerCanResolve"] = self.viewer_can_resolve
                if self.viewer_can_unresolve is not None:
                    node_payload["viewerCanUnresolve"] = self.viewer_can_unresolve
            return subprocess.CompletedProcess(
                args,
                0,
                json.dumps({"data": {"node": node_payload}}),
                "",
            )

        raise AssertionError(f"Unexpected GraphQL query: {query}")

    def expectations(self, thread_id: str = THREAD_A, op_id: str = "fix:thread-a") -> dict[str, str]:
        report = github_threads.get_report(
            _github_provider(),
            REPO,
            7,
            api_base="" if self.host == "github.com" else f"https://{self.host}",
            token="gh-fixture-token",
        )
        assert report["complete"] is True
        assert report["resolution_candidate"]["available"] is True
        matches = [t for t in report["threads"] if t["native_id"] == thread_id]
        assert len(matches) == 1
        assert matches[0]["fingerprint"].startswith("sha256:")
        return {
            "expected_candidate": report["resolution_candidate"]["candidate"]["fingerprint"],
            "expected_thread": matches[0]["fingerprint"],
            "operation_id": op_id,
        }


def _resolve_gh(
    expected: dict[str, str],
    *,
    thread_id: str = THREAD_A,
    api_base: str = "",
    token: str = "gh-fixture-token",
    reopening: bool = False,
) -> dict[str, Any]:
    return github_thread_resolution.resolve(
        _github_provider(),
        REPO,
        7,
        thread_id,
        operation_id=expected["operation_id"],
        expected_candidate=expected["expected_candidate"],
        expected_thread=expected["expected_thread"],
        api_base=api_base,
        token=token,
        reopening=reopening,
    )


def _configure_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    backend: GitHubBackend,
    *,
    api_base: str = "",
) -> None:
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
    monkeypatch.setattr(
        pr_config,
        "resolve_repo_config_for_slug",
        lambda *a, **k: pr_config.ForeignRepoResolution(repo, REPO),
    )
    monkeypatch.setattr(pr_cli, "require_claimant_worktree", lambda *a, **k: ("claimant", ""))
    monkeypatch.setattr(
        pr_ado_remediation,
        "registry_path",
        lambda name: tmp_path / name,
    )
    from agent_worktrees import providers

    monkeypatch.setattr(providers, "account_token_for_slug", lambda *a, **k: "gh-fixture-token")
    monkeypatch.setattr(github_threads, "run_cli", backend.run_cli)
    monkeypatch.setattr(github_thread_resolution, "run_cli", backend.run_cli)


def test_github_graphql_queries_and_mutations_have_balanced_braces() -> None:
    queries = (
        github_threads._PAGED_THREADS_QUERY,
        github_threads._PAGED_COMMENTS_QUERY,
        github_thread_resolution._IDENTITY_QUERY,
        github_thread_resolution._CONTEXT_QUERY,
        github_thread_resolution._THREAD_NODE_QUERY,
        github_thread_resolution._RESOLVE_MUTATION,
        github_thread_resolution._UNRESOLVE_MUTATION,
    )
    for query in queries:
        depth = 0
        for ch in query:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                assert depth >= 0, f"Unbalanced closing brace in: {query}"
        assert depth == 0, f"Unbalanced braces (depth={depth}) in: {query}"


def test_github_capabilities_advertise_selected_thread_resolve_and_reopen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubBackend()
    _configure_env(monkeypatch, tmp_path, backend)
    caps = pr_author_cli.capabilities(cfg.load_config(), REPO)
    assert caps["provider"] == "github"
    assert caps["operations"]["thread-resolve"] is True
    assert caps["operations"]["thread-reopen"] is True


def test_cli_resolves_only_selected_github_thread_and_reconciles_repeat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubBackend(resolved=False)
    _configure_env(monkeypatch, tmp_path, backend)
    sibling_before = deepcopy(backend.threads[THREAD_B])
    expected = backend.expectations()

    argv = [
        "pr-thread-resolve", "--repo", REPO, "--number", "7", "--thread", THREAD_A, "--json",
        "--expected-candidate", expected["expected_candidate"],
        "--expected-thread", expected["expected_thread"],
        "--operation-id", expected["operation_id"],
    ]
    with output.capture_json_output() as capture:
        assert cli.main(argv) == 0
    result = json.loads(capture.getvalue())
    assert result["ok"] is True
    assert result["provider"] == "github"
    assert result["actor"] == "reviewer-bot"
    assert result["thread"] == THREAD_A
    assert result["actions"]["resolution"]["status"] == "confirmed"
    assert result["observed_thread"]["status"] == "resolved"
    assert backend.threads[THREAD_A]["isResolved"] is True
    assert backend.threads[THREAD_B] == sibling_before
    assert backend.mutations == [("resolveReviewThread", THREAD_A)]

    with output.capture_json_output() as capture2:
        assert cli.main(argv) == 0
    reconciled = json.loads(capture2.getvalue())
    assert reconciled["ok"] is True
    assert reconciled["reconciled"] is True
    assert reconciled["reconciliation_observation"]["thread"]["status"] == "resolved"
    assert len(backend.mutations) == 1


@pytest.mark.parametrize("outdated,expected_status", [(False, "active"), (True, "outdated")])
def test_cli_reopens_selected_github_thread_preserving_outdated_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outdated: bool, expected_status: str,
) -> None:
    backend = GitHubBackend(resolved=True, outdated=outdated)
    _configure_env(monkeypatch, tmp_path, backend)
    expected = backend.expectations(op_id="reopen:thread-a")

    argv = [
        "pr-thread-reopen", "--repo", REPO, "--number", "7", "--thread", THREAD_A, "--json",
        "--expected-candidate", expected["expected_candidate"],
        "--expected-thread", expected["expected_thread"],
        "--operation-id", expected["operation_id"],
    ]
    with output.capture_json_output() as capture:
        assert cli.main(argv) == 0
    result = json.loads(capture.getvalue())
    assert result["ok"] is True
    assert result["schema"] == "agent-worktrees.pr-thread-reopen"
    assert result["actions"]["reopening"]["status"] == "confirmed"
    assert result["observed_thread"]["status"] == expected_status
    assert backend.threads[THREAD_A]["isResolved"] is False
    assert backend.mutations == [("unresolveReviewThread", THREAD_A)]


def test_github_resolve_and_reopen_use_independent_ledger_scopes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubBackend(resolved=False)
    _configure_env(monkeypatch, tmp_path, backend)
    resolve_exp = backend.expectations(op_id="shared:op")
    res1 = _resolve_gh(resolve_exp)
    assert res1["actions"]["resolution"]["status"] == "confirmed"

    reopen_exp = backend.expectations(op_id="shared:op")
    res2 = _resolve_gh(reopen_exp, reopening=True)
    assert res2["actions"]["reopening"]["status"] == "confirmed"
    assert backend.mutations == [
        ("resolveReviewThread", THREAD_A),
        ("unresolveReviewThread", THREAD_A),
    ]


@pytest.mark.parametrize("damage", [
    "head", "base", "source-ref", "target-ref", "source-repo", "comment-edit", "pr-closed",
])
def test_candidate_or_thread_drift_refuses_before_mutation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, damage: str,
) -> None:
    backend = GitHubBackend(resolved=False)
    _configure_env(monkeypatch, tmp_path, backend)
    expected = backend.expectations()
    if damage == "head":
        backend.head_sha = "c" * 40
    elif damage == "base":
        backend.base_sha = "d" * 40
    elif damage == "source-ref":
        backend.head_ref = "feature/moved"
    elif damage == "target-ref":
        backend.base_ref = "release"
    elif damage == "source-repo":
        backend.source_repo_id = "R_kgDOFORK99"
        backend.source_repo_slug = "forker/widget"
    elif damage == "comment-edit":
        backend.threads[THREAD_A]["comments"][0]["body"] = "Edited comment text."
    elif damage == "pr-closed":
        backend.pr_state = "MERGED"

    result = _resolve_gh(expected)
    assert result["actions"]["resolution"]["status"] == "not-attempted"
    assert not backend.mutations


def test_permissions_allow_pr_author_and_refuse_read_only_non_author(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubBackend(resolved=False)
    _configure_env(monkeypatch, tmp_path, backend)
    expected = backend.expectations()

    backend.viewer_permission = "READ"
    backend.actor = "random-reader"
    denied = _resolve_gh(expected)
    assert denied["actions"]["resolution"]["status"] == "not-attempted"
    assert "permission" in denied["error"]
    assert not backend.mutations

    backend.actor = "pr-author"
    allowed = _resolve_gh(expected)
    assert allowed["actions"]["resolution"]["status"] == "confirmed"
    assert allowed["actor"] == "pr-author"
    assert len(backend.mutations) == 1


def test_cross_pr_thread_node_id_is_refused_before_mutation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubBackend(resolved=False)
    _configure_env(monkeypatch, tmp_path, backend)
    expected = backend.expectations()
    backend.threads[THREAD_A]["pullRequest"]["number"] = 99
    result = _resolve_gh(expected)
    assert result["actions"]["resolution"]["status"] == "not-attempted"
    assert "addressed PR" in result["error"]
    assert not backend.mutations


def test_already_resolved_refuses_resolve_and_active_refuses_reopen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubBackend(resolved=True)
    backend.dynamic_capabilities = True
    _configure_env(monkeypatch, tmp_path, backend)
    res = _resolve_gh(backend.expectations())
    assert res["actions"]["resolution"]["status"] == "not-attempted" and not backend.mutations
    assert "Only an unresolved" in res["error"] and res["observed_thread"]["is_resolved"] is True

    backend2 = GitHubBackend(resolved=False)
    backend2.dynamic_capabilities = True
    _configure_env(monkeypatch, tmp_path, backend2)
    res2 = _resolve_gh(backend2.expectations(op_id="reopen:active"), reopening=True)
    assert res2["actions"]["reopening"]["status"] == "not-attempted" and not backend2.mutations
    assert "Only a resolved" in res2["error"] and res2["observed_thread"]["is_resolved"] is False

    stale_exp = backend2.expectations(op_id="resolve:raced")
    backend2.threads[THREAD_A]["isResolved"] = True
    raced = _resolve_gh(stale_exp)
    assert raced["actions"]["resolution"]["status"] == "not-attempted"
    assert "fingerprint changed" in raced["error"] and raced["observed_thread"]["is_resolved"] is True


@pytest.mark.parametrize("fault,expected_status", [
    ("reject-forbidden", "failed"),
    ("reject-not-found", "failed"),
    ("timeout", "unknown"),
    ("transport-error", "unknown"),
    ("rate-limited", "unknown"),
    ("lost-after", "unknown"),
    ("malformed-mutation", "unknown"),
    ("edited-during-dispatch", "unknown"),
    ("candidate-moved-after", "unknown"),
    ("wrong-mutation-id", "unknown"),
])
def test_failure_and_unknown_outcomes_never_replay_or_upgrade(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: str, expected_status: str,
) -> None:
    backend = GitHubBackend(resolved=False)
    _configure_env(monkeypatch, tmp_path, backend)
    expected = backend.expectations(op_id=f"fault:{fault}")
    backend.fault = fault

    original = _resolve_gh(expected)
    assert original["actions"]["resolution"]["status"] == expected_status
    assert original["ok"] is False
    assert len(backend.mutations) == 1

    # Even if the thread is later observed resolved, replaying the same operation ID
    # reconciles read-only and never upgrades the original failed/unknown outcome.
    backend.fault = ""
    backend.threads[THREAD_A]["isResolved"] = True
    recovered = _resolve_gh(expected)
    assert recovered["actions"]["resolution"]["status"] == expected_status
    assert recovered["reconciled"] is True
    assert recovered["reconciliation_observation"]["thread"]["status"] == "resolved"
    assert len(backend.mutations) == 1

    conflict = _resolve_gh({**expected, "expected_thread": "sha256:" + "0" * 64})
    assert conflict["reason"] == "operation-conflict"
    assert conflict["original_operation"] == original
    assert len(backend.mutations) == 1


def test_ghes_endpoint_and_nested_comment_pagination_bracket_candidate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubBackend(resolved=False, host="github.corp.example")
    backend.paginated_comments = True
    backend.threads[THREAD_A]["comments"].append({
        "id": "PRRC_kwDO003",
        "databaseId": 1003,
        "author": {"login": "pr-author"},
        "body": "Addressed in follow-up commit.",
        "createdAt": "2026-12-10T01:10:00Z",
        "updatedAt": "2026-12-10T01:10:00Z",
        "commit": {"oid": HEAD_SHA},
        "originalCommit": {"oid": HEAD_SHA},
    })
    _configure_env(monkeypatch, tmp_path, backend, api_base="https://github.corp.example")

    expected = backend.expectations(op_id="ghes:paged")
    res = _resolve_gh(expected, api_base="https://github.corp.example", token="ghes-tok")
    assert res["actions"]["resolution"]["status"] == "confirmed"
    assert all(call["host"] == "github.corp.example" for call in backend.calls)
    assert any(call["env"].get("GH_ENTERPRISE_TOKEN") == "ghes-tok" for call in backend.calls)


def test_report_marks_candidate_drifted_when_head_moves_during_nested_comment_pagination(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubBackend(resolved=False)
    backend.paginated_comments = True
    backend.threads[THREAD_A]["comments"].append({
        "id": "PRRC_kwDO003",
        "databaseId": 1003,
        "author": {"login": "pr-author"},
        "body": "Second comment page.",
        "createdAt": "2026-12-10T01:10:00Z",
        "updatedAt": "2026-12-10T01:10:00Z",
        "commit": {"oid": HEAD_SHA},
        "originalCommit": {"oid": HEAD_SHA},
    })
    backend.on_context = lambda srv: setattr(srv, "head_sha", "e" * 40)
    _configure_env(monkeypatch, tmp_path, backend)

    report = github_threads.get_report(_github_provider(), REPO, 7, token="gh-fixture-token")
    assert report["complete"] is True
    assert report["resolution_candidate"]["available"] is False
    assert report["resolution_candidate"]["changed"] is True


def test_github_refuses_numeric_display_index_and_ado_refuses_string_node_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubBackend(resolved=False)
    _configure_env(monkeypatch, tmp_path, backend)
    expected = backend.expectations()

    argv = [
        "pr-thread-resolve", "--repo", REPO, "--number", "7", "--thread", "1", "--json",
        "--expected-candidate", expected["expected_candidate"],
        "--expected-thread", expected["expected_thread"],
        "--operation-id", "idx:refused",
    ]
    with output.capture_json_output() as capture:
        assert cli.main(argv) == 1
    body = json.loads(capture.getvalue())
    assert body["actions"]["resolution"]["status"] == "not-attempted"
    assert body["reason"] == "invalid-input"
    assert not backend.mutations

    ado_repo = cfg.RepoConfig(
        anchor=str(tmp_path),
        worktree_root=str(tmp_path / "worktrees"),
        pr=cfg.PRConfig(enabled=True, provider="azure-devops", repository="Project/repo", api_base="https://dev.azure.com/ex"),
    )
    monkeypatch.setattr(
        pr_config,
        "resolve_repo_config_for_slug",
        lambda *a, **k: pr_config.ForeignRepoResolution(ado_repo, "Project/repo"),
    )
    res = pr_thread_resolution.resolve(
        cfg.load_config(),
        "Project/repo",
        7,
        THREAD_A,
        operation_id=expected["operation_id"],
        expected_candidate=expected["expected_candidate"],
        expected_thread=expected["expected_thread"],
    )
    assert res["actions"]["resolution"]["status"] == "not-attempted"
    assert res["reason"] == "invalid-input"


def test_retry_reconciles_stored_outcome_even_when_source_repo_deleted_after_dispatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubBackend(resolved=False)
    _configure_env(monkeypatch, tmp_path, backend)
    expected = backend.expectations(op_id="retry:deleted-fork")
    backend.fault = "lost-after"

    original = _resolve_gh(expected)
    assert original["actions"]["resolution"]["status"] == "unknown"
    assert len(backend.mutations) == 1

    # Simulate fork/owner metadata disappearing after dispatch; retry must still
    # recover the stored unknown outcome from the ledger instead of preflight-refused.
    backend.fault = ""
    backend.source_repo_id = ""
    backend.source_repo_slug = ""
    backend.source_owner = ""
    recovered = _resolve_gh(expected)
    assert recovered["actions"]["resolution"]["status"] == "unknown"
    assert recovered["reconciled"] is True
    assert recovered["reason"] == original["reason"]
    assert len(backend.mutations) == 1


def test_ledger_lock_is_not_held_during_graphql_io(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubBackend(resolved=False)
    _configure_env(monkeypatch, tmp_path, backend)
    expected = backend.expectations(op_id="lock:short")

    lock_depth = 0
    observed_depths: list[int] = []
    original_locked = pr_ado_remediation.Ledger.locked

    from contextlib import contextmanager
    from collections.abc import Iterator

    @contextmanager
    def tracked_locked(self: pr_ado_remediation.Ledger) -> Iterator[pr_ado_remediation.Ledger]:
        nonlocal lock_depth
        with original_locked(self) as ledger:
            lock_depth += 1
            try:
                yield ledger
            finally:
                lock_depth -= 1

    monkeypatch.setattr(pr_ado_remediation.Ledger, "locked", tracked_locked)

    def tracked_runner(
        args: list[str], *, env: dict[str, str] | None = None, **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        observed_depths.append(lock_depth)
        return backend.run_cli(args, env=env, **kwargs)

    monkeypatch.setattr(github_thread_resolution, "run_cli", tracked_runner)
    res = _resolve_gh(expected)
    assert res["actions"]["resolution"]["status"] == "confirmed"
    assert observed_depths and all(depth == 0 for depth in observed_depths)


def test_scoped_capture_rechecks_candidate_after_nested_comment_pagination(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubBackend(resolved=False)
    backend.paginated_comments = True
    backend.threads[THREAD_A]["comments"].append({
        "id": "PRRC_kwDO003",
        "databaseId": 1003,
        "author": {"login": "pr-author"},
        "body": "Second comment page under scoped capture.",
        "createdAt": "2026-12-10T01:10:00Z",
        "updatedAt": "2026-12-10T01:10:00Z",
        "commit": {"oid": HEAD_SHA},
        "originalCommit": {"oid": HEAD_SHA},
    })
    backend.on_context = lambda srv: setattr(srv, "head_sha", "e" * 40)
    _configure_env(monkeypatch, tmp_path, backend)

    def capture(args: list[str]) -> str:
        # Translate github_report_capture args (-f variables[k]=v) to backend.run_cli shape.
        translated = ["gh", "api", "--hostname", "github.com", "graphql"]
        i = 0
        while i < len(args):
            if args[i] in ("-f", "-F") and i + 1 < len(args):
                item = args[i + 1]
                if item.startswith("variables[") and "]=" in item:
                    key, val = item[len("variables["):].split("]=", 1)
                    translated += [args[i], f"{key}={val}"]
                else:
                    translated += [args[i], item]
                i += 2
            else:
                i += 1
        return backend.run_cli(translated).stdout

    provider = _github_provider()
    provider._report_capture = capture
    report = github_threads.get_report(provider, REPO, 7, token="gh-fixture-token")
    assert report["complete"] is True
    assert report["resolution_candidate"]["available"] is False
    assert report["resolution_candidate"]["changed"] is True


def test_app_installation_token_with_null_viewer_permission_uses_thread_capability(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubBackend(resolved=False)
    backend.actor = "my-automation-app[bot]"
    backend.viewer_permission = None
    backend.viewer_can_resolve = True
    backend.viewer_can_unresolve = True
    _configure_env(monkeypatch, tmp_path, backend)

    resolve_exp = backend.expectations(op_id="app:resolve")
    res = _resolve_gh(resolve_exp)
    assert res["actions"]["resolution"]["status"] == "confirmed"
    assert res["actor"] == "my-automation-app[bot]"

    reopen_exp = backend.expectations(op_id="app:reopen")
    res_reopen = _resolve_gh(reopen_exp, reopening=True)
    assert res_reopen["actions"]["reopening"]["status"] == "confirmed"
    assert backend.mutations == [
        ("resolveReviewThread", THREAD_A),
        ("unresolveReviewThread", THREAD_A),
    ]

    # Native false capability refuses even if repository viewerPermission is WRITE.
    backend.viewer_permission = "WRITE"
    backend.viewer_can_resolve = False
    denied_exp = backend.expectations(op_id="app:denied")
    denied = _resolve_gh(denied_exp)
    assert denied["actions"]["resolution"]["status"] == "not-attempted"
    assert "permission" in denied["error"]
    assert denied["observed_thread"]["is_resolved"] is False
    assert len(backend.mutations) == 2


def test_dynamic_github_capability_flags_flipping_after_mutation_still_confirm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Real GitHub flips viewerCanResolve->False on resolve and viewerCanUnresolve->False on reopen."""
    backend = GitHubBackend(resolved=False)
    backend.actor = "my-automation-app[bot]"
    backend.viewer_permission = None
    backend.dynamic_capabilities = True
    _configure_env(monkeypatch, tmp_path, backend)

    resolve_exp = backend.expectations(op_id="dyn:resolve")
    res = _resolve_gh(resolve_exp)
    assert res["actions"]["resolution"]["status"] == "confirmed"
    assert res["observed_thread"]["status"] == "resolved"

    reopen_exp = backend.expectations(op_id="dyn:reopen")
    res2 = _resolve_gh(reopen_exp, reopening=True)
    assert res2["actions"]["reopening"]["status"] == "confirmed"
    assert res2["observed_thread"]["status"] == "active"
    assert backend.mutations == [
        ("resolveReviewThread", THREAD_A),
        ("unresolveReviewThread", THREAD_A),
    ]


def test_intermediate_page_candidate_error_keeps_resolution_candidate_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    backend = GitHubBackend(resolved=False)
    _configure_env(monkeypatch, tmp_path, backend)

    def page_payload(
        *,
        thread_id: str,
        comment_id: str,
        has_next: bool,
        end_cursor: str | None,
        include_candidate: bool,
    ) -> dict[str, Any]:
        pr_body: dict[str, Any] = {
            "reviewThreads": {
                "pageInfo": {"hasNextPage": has_next, "endCursor": end_cursor},
                "nodes": [{
                    "id": thread_id,
                    "isResolved": False,
                    "isOutdated": False,
                    "path": "src/a.py",
                    "line": 10,
                    "originalLine": 10,
                    "comments": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [{
                            "id": comment_id,
                            "databaseId": 1,
                            "author": {"login": "reviewer-bot"},
                            "body": "note",
                            "createdAt": "2026-12-10T01:00:00Z",
                            "updatedAt": "2026-12-10T01:00:00Z",
                            "commit": {"oid": HEAD_SHA},
                            "originalCommit": {"oid": HEAD_SHA},
                        }],
                    },
                }],
            },
        }
        if include_candidate:
            pr_body.update(backend._pull_payload())
        return {
            "data": {
                "repository": {
                    "id": REPO_ID,
                    "nameWithOwner": REPO,
                    "pullRequest": pr_body,
                },
            },
        }

    pages = [
        page_payload(thread_id="PRRT_kwDO_p1", comment_id="PRRC_1", has_next=True, end_cursor="p1", include_candidate=True),
        page_payload(thread_id="PRRT_kwDO_p2", comment_id="PRRC_2", has_next=True, end_cursor="p2", include_candidate=False),
        page_payload(thread_id="PRRT_kwDO_p3", comment_id="PRRC_3", has_next=False, end_cursor=None, include_candidate=True),
    ]
    idx = 0

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal idx
        _ = kwargs
        payload = pages[idx]
        idx += 1
        return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

    monkeypatch.setattr(github_threads, "run_cli", fake_run)
    report = github_threads.get_report(_github_provider(), REPO, 7, token="gh-fixture-token")
    assert report["complete"] is True
    assert len(report["threads"]) == 3
    assert report["resolution_candidate"]["available"] is False
    assert report["resolution_candidate"]["error"]
