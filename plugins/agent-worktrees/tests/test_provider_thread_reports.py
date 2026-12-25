"""Complete, paginated, fail-closed L5 thread reports for Gitea and GitHub."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from agent_worktrees.pr_thread_report import thread_report
from agent_worktrees.providers import gitea, github, github_threads
from agent_worktrees.providers.base import ProviderError
from agent_worktrees.providers.gitea_pagination import CountedResponse


def _proc(stdout: str = "", stderr: str = "", rc: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh"], rc, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------------------
# Gitea paginated, fail-closed thread reports
# ---------------------------------------------------------------------------


def test_gitea_thread_report_paginates_reviews_and_preserves_native_identities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = gitea.GiteaProvider()
    calls: list[str] = []

    def fake_curl(
        method: str, url: str, token: Any, *, payload: Any = None,
    ) -> CountedResponse | tuple[int, str]:
        assert method == "GET"
        calls.append(url)
        if "/reviews?limit=50&page=1" in url:
            return CountedResponse(200, json.dumps([
                {"id": 11, "commit_id": "aaa", "submitted_at": "2026-12-01T00:00:00Z"},
            ]), total_count=2)
        if "/reviews?limit=50&page=2" in url:
            return CountedResponse(200, json.dumps([
                {"id": 12, "commit_id": "bbb", "submitted_at": "2026-12-02T00:00:00Z"},
            ]), total_count=2)
        if "/reviews/11/comments" in url:
            return 200, json.dumps([
                {
                    "id": 101,
                    "user": {"login": "reviewer-a"},
                    "body": "Please tighten bounds",
                    "path": "src/a.py",
                    "commit_id": "aaa",
                    "original_commit_id": "aaa",
                    "created_at": "2026-12-01T00:01:00Z",
                    "updated_at": "2026-12-01T00:02:00Z",
                },
            ])
        if "/reviews/12/comments" in url:
            return 200, json.dumps([
                {
                    "id": 102,
                    "user": {"login": "reviewer-b"},
                    "body": "Looks fixed",
                    "path": "src/b.py",
                    "resolver": {"login": "maintainer"},
                },
            ])
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(provider, "_curl_with_retry", fake_curl)
    report = thread_report(provider, "org/repo", 7, api_base="https://gitea.example", token="tok")
    assert report["schema"] == "agent-worktrees.pr-threads"
    assert report["version"] == 1
    assert report["provider"] == "gitea"
    assert report["supported"] is True
    assert report["complete"] is True
    assert report["error"] == ""
    assert len(report["threads"]) == 2
    first, second = report["threads"]
    assert first["id"] == 11 and first["native_id"] == "11"
    assert first["status"] == "active"
    assert first["synthetic_grouping"] == "gitea-review-comments"
    assert first["resolvable"] is False
    assert first["comments"][0]["id"] == "101"
    assert first["comments"][0]["author"] == "reviewer-a"
    assert first["comments"][0]["text"] == "Please tighten bounds"
    assert second["id"] == 12 and second["status"] == "resolved"
    assert second["comments"][0]["resolved_by"] == "maintainer"
    assert len(calls) == 4


def test_gitea_thread_report_fails_closed_on_nested_comment_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = gitea.GiteaProvider()

    def fake_curl(
        method: str, url: str, token: Any, *, payload: Any = None,
    ) -> CountedResponse | tuple[int, str]:
        if "/reviews?limit=50&page=1" in url:
            return CountedResponse(200, json.dumps([{"id": 11}, {"id": 12}]), total_count=2)
        if "/reviews/11/comments" in url:
            return 200, json.dumps([{"id": 101, "user": {"login": "r"}, "body": "ok", "path": "a.py"}])
        if "/reviews/12/comments" in url:
            return 502, "bad gateway"
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(provider, "_curl_with_retry", fake_curl)
    report = thread_report(provider, "org/repo", 7, api_base="https://gitea.example", token="tok")
    assert report["supported"] is True
    assert report["complete"] is False
    assert "#12" in report["error"] and "HTTP 502" in report["error"]
    # Partial diagnostic threads captured before the failure remain visible.
    assert [t["id"] for t in report["threads"]] == [11]


def test_gitea_thread_report_fails_closed_on_nested_provider_error_and_count_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = gitea.GiteaProvider()

    def drift_curl(
        method: str, url: str, token: Any, *, payload: Any = None,
    ) -> CountedResponse:
        if "page=1" in url:
            return CountedResponse(200, json.dumps([{"id": 1}]), total_count=2)
        return CountedResponse(200, json.dumps([{"id": 2}]), total_count=3)

    monkeypatch.setattr(provider, "_curl_with_retry", drift_curl)
    report = thread_report(provider, "org/repo", 7, api_base="https://gitea.example", token="tok")
    assert report["complete"] is False
    assert "count changed" in report["error"]

    def err_curl(
        method: str, url: str, token: Any, *, payload: Any = None,
    ) -> CountedResponse:
        if "/reviews?" in url:
            return CountedResponse(200, json.dumps([{"id": 5}]), total_count=1)
        raise ProviderError("connection reset", transient=True)

    monkeypatch.setattr(provider, "_curl_with_retry", err_curl)
    report2 = thread_report(provider, "org/repo", 7, api_base="https://gitea.example", token="tok")
    assert report2["complete"] is False
    assert "#5" in report2["error"] and "connection reset" in report2["error"]


def test_gitea_thread_report_without_total_count_marks_completeness_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = gitea.GiteaProvider()

    def fake_curl(
        method: str, url: str, token: Any, *, payload: Any = None,
    ) -> tuple[int, str]:
        if "page=1" in url:
            return 200, json.dumps([{"id": 9}])
        if "page=2" in url:
            return 200, json.dumps([])
        if "/reviews/9/comments" in url:
            return 200, json.dumps([{"id": 90, "user": {"login": "u"}, "body": "note", "path": "x.py"}])
        raise AssertionError(url)

    monkeypatch.setattr(provider, "_curl_with_retry", fake_curl)
    report = thread_report(provider, "org/repo", 7, api_base="https://gitea.example", token="tok")
    assert report["error"] == ""
    assert report["complete"] is None
    assert [t["id"] for t in report["threads"]] == [9]


# ---------------------------------------------------------------------------
# GitHub cursor-paginated, fail-closed thread reports
# ---------------------------------------------------------------------------


def _new_github_provider(**kwargs: Any) -> github.GitHubProvider:
    github_cls: Any = github.GitHubProvider
    return github_cls(**kwargs)  # type: ignore[no-any-return]


def test_github_graphql_queries_have_balanced_braces() -> None:
    for query in (github_threads._PAGED_THREADS_QUERY, github_threads._PAGED_COMMENTS_QUERY):
        depth = 0
        opened = False
        for index, char in enumerate(query):
            if char == "{":
                depth += 1
                opened = True
            elif char == "}":
                depth -= 1
                assert depth >= 0, f"unmatched closing brace at {index}: {query}"
                if depth == 0:
                    assert index == len(query) - 1, f"premature outer close at {index}: {query}"
        assert opened and depth == 0, f"unclosed braces (depth={depth}): {query}"


def test_github_thread_report_paginates_threads_and_nested_comments_with_ghes_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _new_github_provider()
    seen_args: list[list[str]] = []

    def fake_run_cli(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_args.append(args)
        assert args[:5] == ["gh", "api", "--hostname", "ghe.example.com", "graphql"]
        joined = " ".join(args)
        if "PullRequestReviewThread" in joined:
            assert "threadId=PRRT_1" in joined and "after=C1" in joined
            return _proc(stdout=json.dumps({
                "data": {
                    "node": {
                        "comments": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                {
                                    "id": "PRRC_2",
                                    "databaseId": 202,
                                    "author": {"login": "author-a"},
                                    "body": "Addressed in follow-up",
                                    "createdAt": "2026-12-01T01:00:00Z",
                                    "updatedAt": "2026-12-01T01:00:00Z",
                                    "commit": {"oid": "222"},
                                    "originalCommit": {"oid": "111"},
                                },
                            ],
                        },
                    },
                },
            }))
        if "after=T1" in joined:
            return _proc(stdout=json.dumps({
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviewThreads": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [
                                    {
                                        "id": "PRRT_2",
                                        "isResolved": True,
                                        "isOutdated": False,
                                        "path": "src/b.py",
                                        "line": 42,
                                        "originalLine": 40,
                                        "comments": {
                                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                                            "nodes": [
                                                {
                                                    "id": "PRRC_3",
                                                    "databaseId": 203,
                                                    "author": {"login": "reviewer-b"},
                                                    "body": "Looks good",
                                                },
                                            ],
                                        },
                                    },
                                ],
                            },
                        },
                    },
                },
            }))
        return _proc(stdout=json.dumps({
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": True, "endCursor": "T1"},
                            "nodes": [
                                {
                                    "id": "PRRT_1",
                                    "isResolved": False,
                                    "isOutdated": False,
                                    "path": "src/a.py",
                                    "line": 10,
                                    "originalLine": 10,
                                    "comments": {
                                        "pageInfo": {"hasNextPage": True, "endCursor": "C1"},
                                        "nodes": [
                                            {
                                                "id": "PRRC_1",
                                                "databaseId": 201,
                                                "author": {"login": "reviewer-a"},
                                                "body": "Check edge case",
                                            },
                                        ],
                                    },
                                },
                            ],
                        },
                    },
                },
            },
        }))

    monkeypatch.setattr(github_threads, "run_cli", fake_run_cli)
    report = thread_report(
        provider, "org/repo", 9, api_base="https://ghe.example.com/api/v3", token="tok",
    )
    assert report["schema"] == "agent-worktrees.pr-threads"
    assert report["provider"] == "github"
    assert report["supported"] is True
    assert report["complete"] is True
    assert report["error"] == ""
    assert len(report["threads"]) == 2
    first, second = report["threads"]
    assert first["id"] == 1 and first["native_id"] == "PRRT_1" and first["resolvable"] is True
    assert [c["id"] for c in first["comments"]] == ["PRRC_1", "PRRC_2"]
    assert first["comments"][1]["database_id"] == 202
    assert first["comments"][1]["commit_id"] == "222"
    assert second["id"] == 2 and second["native_id"] == "PRRT_2" and second["status"] == "resolved"
    assert len(seen_args) == 3


def test_github_thread_report_fails_closed_on_nested_comment_error_and_repeated_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _new_github_provider()

    def failing_nested(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "PullRequestReviewThread" in " ".join(args):
            return _proc(stdout=json.dumps({"errors": [{"message": "rate limited"}]}))
        return _proc(stdout=json.dumps({
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                {
                                    "id": "PRRT_1",
                                    "isResolved": False,
                                    "isOutdated": False,
                                    "path": "a.py",
                                    "comments": {
                                        "pageInfo": {"hasNextPage": True, "endCursor": "C1"},
                                        "nodes": [
                                            {"id": "PRRC_1", "author": {"login": "r"}, "body": "hi"},
                                        ],
                                    },
                                },
                            ],
                        },
                    },
                },
            },
        }))

    monkeypatch.setattr(github_threads, "run_cli", failing_nested)
    report = thread_report(provider, "org/repo", 9, token="tok")
    assert report["supported"] is True
    assert report["complete"] is False
    assert "rate limited" in report["error"]

    def repeating_cursor(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _proc(stdout=json.dumps({
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": True, "endCursor": "SAME"},
                            "nodes": [],
                        },
                    },
                },
            },
        }))

    monkeypatch.setattr(github_threads, "run_cli", repeating_cursor)
    report2 = thread_report(provider, "org/repo", 9, token="tok")
    assert report2["complete"] is False
    assert "repeated pagination cursor" in report2["error"]


def test_github_thread_report_rejects_invalid_api_base_and_sets_enterprise_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _new_github_provider()
    monkeypatch.setattr(
        github_threads, "run_cli",
        lambda *_a, **_k: pytest.fail("invalid api_base must not invoke gh"),
    )
    bad = thread_report(provider, "org/repo", 9, api_base="https://user:pass@evil.example", token="tok")
    assert bad["supported"] is False and bad["complete"] is False
    assert "invalid" in bad["error"].lower()

    captured_env: dict[str, str] = {}

    def capture_cli(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_env.update(kwargs.get("env") or {})
        return _proc(stdout=json.dumps({
            "data": {"repository": {"pullRequest": {"reviewThreads": {
                "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [],
            }}}},
        }))

    monkeypatch.setattr(github_threads, "run_cli", capture_cli)
    ok = thread_report(provider, "org/repo", 9, api_base="https://ghe.example.com/api/v3", token="tok-ghe")
    assert ok["complete"] is True
    assert captured_env["GH_ENTERPRISE_TOKEN"] == "tok-ghe"
    assert captured_env["GH_TOKEN"] == "tok-ghe"
    assert captured_env["GH_HOST"] == "ghe.example.com"


def test_github_scoped_report_capture_paginates_and_preserves_native_identities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_calls: list[list[str]] = []

    def fake_capture(args: list[str]) -> str:
        captured_calls.append(args)
        assert args[:4] == ["api", "--hostname", "github.com", "https://api.github.com/graphql"]
        if "variables[threadId]=PRRT_1" in args:
            assert "variables[after]=C1" in args
            return json.dumps({
                "data": {"node": {"comments": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{"id": "PRRC_2", "databaseId": 302, "author": {"login": "dev"}, "body": "done"}],
                }}},
            })
        if "variables[after]=T1" in args:
            return json.dumps({
                "data": {"repository": {"pullRequest": {"reviewThreads": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{
                        "id": "PRRT_2", "isResolved": True, "isOutdated": False, "path": "b.py",
                        "comments": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [{"id": "PRRC_3", "databaseId": 303, "author": {"login": "rev"}, "body": "lgtm"}],
                        },
                    }],
                }}}},
            })
        return json.dumps({
            "data": {"repository": {"pullRequest": {"reviewThreads": {
                "pageInfo": {"hasNextPage": True, "endCursor": "T1"},
                "nodes": [{
                    "id": "PRRT_1", "isResolved": False, "isOutdated": False, "path": "a.py",
                    "comments": {
                        "pageInfo": {"hasNextPage": True, "endCursor": "C1"},
                        "nodes": [{"id": "PRRC_1", "databaseId": 301, "author": {"login": "rev"}, "body": "fix"}],
                    },
                }],
            }}}},
        })

    monkeypatch.setattr(
        github_threads, "run_cli",
        lambda *_a, **_k: pytest.fail("scoped capture must not invoke raw run_cli"),
    )
    provider = _new_github_provider(report_capture=fake_capture)
    report = thread_report(provider, "org/repo", 7)
    assert report["complete"] is True
    assert report["error"] == ""
    assert [t["native_id"] for t in report["threads"]] == ["PRRT_1", "PRRT_2"]
    assert [c["id"] for c in report["threads"][0]["comments"]] == ["PRRC_1", "PRRC_2"]
    assert len(captured_calls) == 3


def test_gitea_mixed_resolution_stays_active_and_missing_comment_id_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = gitea.GiteaProvider()

    def mixed_curl(
        method: str, url: str, token: Any, *, payload: Any = None,
    ) -> CountedResponse | tuple[int, str]:
        if "/reviews?" in url:
            return CountedResponse(200, json.dumps([{"id": 21}]), total_count=1)
        return 200, json.dumps([
            {"id": 1, "user": {"login": "rev"}, "body": "already fixed", "path": "a.py",
             "resolver": {"login": "maintainer"}},
            {"id": 2, "user": {"login": "rev"}, "body": "still open", "path": "b.py"},
        ])

    monkeypatch.setattr(provider, "_curl_with_retry", mixed_curl)
    report = thread_report(provider, "org/repo", 7, api_base="https://gitea.example", token="tok")
    assert report["complete"] is True
    assert report["threads"][0]["status"] == "active"

    def missing_id_curl(
        method: str, url: str, token: Any, *, payload: Any = None,
    ) -> CountedResponse | tuple[int, str]:
        if "/reviews?" in url:
            return CountedResponse(200, json.dumps([{"id": 22}]), total_count=1)
        return 200, json.dumps([{"body": "finding without id", "user": {"login": "rev"}}])

    monkeypatch.setattr(provider, "_curl_with_retry", missing_id_curl)
    report2 = thread_report(provider, "org/repo", 7, api_base="https://gitea.example", token="tok")
    assert report2["complete"] is False
    assert "native comment id" in report2["error"]


def test_github_public_api_hostname_normalized_and_missing_ids_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _new_github_provider()
    seen_hosts: list[str] = []

    def ok_cli(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert args[:5] == ["gh", "api", "--hostname", "github.com", "graphql"]
        seen_hosts.append(args[3])
        return _proc(stdout=json.dumps({
            "data": {"repository": {"pullRequest": {"reviewThreads": {
                "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [],
            }}}},
        }))

    monkeypatch.setattr(github_threads, "run_cli", ok_cli)
    ok = thread_report(provider, "org/repo", 7, api_base="https://api.github.com", token="tok")
    assert ok["complete"] is True and seen_hosts == ["github.com"]

    # Single-page thread missing native id must fail closed before processing comments.
    def missing_thread_id(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _proc(stdout=json.dumps({
            "data": {"repository": {"pullRequest": {"reviewThreads": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [{
                    "isResolved": False, "path": "a.py",
                    "comments": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [
                        {"id": "PRRC_1", "author": {"login": "rev"}, "body": "finding"},
                    ]},
                }],
            }}}},
        }))

    monkeypatch.setattr(github_threads, "run_cli", missing_thread_id)
    bad_thread = thread_report(provider, "org/repo", 7, token="tok")
    assert bad_thread["complete"] is False
    assert "native node id" in bad_thread["error"]

    # Terminal comment page missing comment id must fail closed.
    def missing_comment_id(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _proc(stdout=json.dumps({
            "data": {"repository": {"pullRequest": {"reviewThreads": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [{
                    "id": "PRRT_1", "isResolved": False, "path": "a.py",
                    "comments": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [
                        {"author": {"login": "rev"}, "body": "finding"},
                    ]},
                }],
            }}}},
        }))

    monkeypatch.setattr(github_threads, "run_cli", missing_comment_id)
    bad_comment = thread_report(provider, "org/repo", 7, token="tok")
    assert bad_comment["complete"] is False
    assert "native comment node id" in bad_comment["error"]



