"""Provider terminal-page evidence without extra inventory requests."""

from __future__ import annotations

from collections.abc import Callable
import json
import subprocess
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest

from agent_worktrees.providers import github, observation_inventory
from agent_worktrees.providers.observation_credentials import (
    ObservationCredentialError, with_http_profile,
)
from agent_worktrees.providers.observation_http import read_get
from agent_worktrees.providers.github_pagination import LinkedResponse
from test_pr_observation_credentials import Source

URL = "https://api.github.com/repos/owner/repository/pulls?state=open&page=4&per_page=25"
github_provider = cast(Callable[[], github.GitHubProvider], github.GitHubProvider)


def link(page: int, relation: str) -> str:
    return f'<{URL.replace("page=4", f"page={page}")}>; rel="{relation}"'


def read(headers: str, body: str = "[]", *, max_body_bytes: int = 1048576) -> LinkedResponse:
    response = read_get(
        URL, "synthetic-authorization", github=True, capture_links=True,
        max_body_bytes=max_body_bytes,
        invoke=lambda argv, **_: subprocess.CompletedProcess(
            argv, 0, headers + body + "\n200", "",
        ),
    )
    assert isinstance(response, LinkedResponse)
    return response


@pytest.mark.parametrize("headers,terminal", [
    ("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n", True),
    (f'HTTP/1.1 200 OK\r\nLink: {link(3, "prev")}, {link(1, "first")}\r\n\r\n', True),
    (f'HTTP/1.1 200 OK\r\nLink: {link(5, "next")}\r\n\r\n', False),
    (f'HTTP/1.1 200 OK\r\nLink: {link(3, "prev")}\r\nLink: {link(5, "next")}\r\n\r\n', None),
    ('HTTP/1.1 200 OK\r\nLink: malformed\r\n\r\n', None),
    ('HTTP/1.1 200 OK\r\nLink:\r\n\r\n', None),
    (f'HTTP/1.1 200 OK\r\nLink: {link(3, "prev")},\r\n\r\n', None),
    (f'HTTP/1.1 200 OK\r\nLink: {link(3, "prev")}, {link(2, "prev")}\r\n\r\n', None),
    ('HTTP/1.1 200 OK\r\nLink: <https://other.example/>; rel="prev"\r\n\r\n', None),
    (f'HTTP/1.1 200 OK\r\nLink: {link(3, "prev").replace("state=open", "state=closed")}\r\n\r\n', None),
    (f'HTTP/1.1 200 OK\r\nLink: {link(3, "prev").replace("page=3", "page=0")}\r\n\r\n', None),
    ('HTTP/1.1 200 OK\r\ninvalid header\r\n\r\n', None),
    ("HTTP/1.1 103 Early Hints\r\nLink: malformed\r\n\r\nHTTP/1.1 200 OK\r\n\r\n", True),
    ("HTTP/1.1 200 OK\ncontent-type: application/json\n\n", True),
    ("", None),
])
def test_last_page_requires_unambiguous_final_headers(headers: str, terminal: bool | None) -> None:
    response = read(headers)
    assert response == (200, "[]")
    assert response.last_page is terminal


@pytest.mark.parametrize("headers", [
    "HTTP/1.1 200 OK\r\n", "HTTP/1.1 invalid\r\n\r\n",
    "HTTP/1.1 201 Created\r\n\r\n", "HTTP/1.1 103 Early Hints\r\n\r\n",
    "HTTP/1.1 200 OK\r\nX-Oversized: " + "x" * 32768 + "\r\n\r\n",
])
def test_invalid_framing_never_proves_completion(headers: str) -> None:
    with pytest.raises(ObservationCredentialError):
        read(headers)


def test_headers_share_the_unchanged_response_capture_bound() -> None:
    with pytest.raises(ObservationCredentialError):
        read("HTTP/1.1 200 OK\r\n\r\n", max_body_bytes=20)


@pytest.mark.parametrize("ending,expected", [
    ("terminal", "complete"), ("next", "partial"), ("malformed", "partial"),
    ("legacy", "partial"),
])
def test_ninety_members_finish_within_four_requests_only_with_evidence(
    monkeypatch: pytest.MonkeyPatch, ending: str, expected: str,
) -> None:
    source = Source()
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        url = next(arg for arg in argv if arg.startswith("https://"))
        page = int(parse_qs(urlsplit(url).query)["page"][0])
        rows = [{"number": number, "state": "open"}
                for number in range((page - 1) * 25 + 1, min(page * 25 + 1, 91))]
        metadata = link(page + 1, "next") if page < 4 or ending == "next" else link(3, "prev")
        if page == 4 and ending == "malformed":
            metadata = "malformed"
        headers = f"HTTP/1.1 200 OK\r\nLink: {metadata}\r\n\r\n"
        if ending == "legacy":
            headers = ""
        return subprocess.CompletedProcess(argv, 0, headers + json.dumps(rows) + "\n200", "")

    monkeypatch.setattr(observation_inventory, "run_cli", run)
    result = observation_inventory.inventory(
        github_provider(), "owner/repository", api_base="",
        credential_source=with_http_profile(source, "direct-v1"),
        page_size=25, max_pages=4,
    )
    assert result["numbers"] == list(range(1, 91))
    assert result["outcome"] == expected
    assert result["error"] == ("" if expected == "complete" else "page_limit")
    assert result["pages"] == source.calls == len(calls) == 4
    assert all("--include" in argv and "--location" not in argv for argv, _ in calls)
    assert all(kwargs["max_stdout_bytes"] == 1048584 and "env" not in kwargs
               for _, kwargs in calls)


@pytest.mark.parametrize("rows,limit,expected,error", [
    ([{"number": 7, "state": "open"}], 200, "complete", ""),
    ([{"number": 7, "state": "open"}], 1, "partial", "pull_limit"),
    ([{"number": 7, "state": "closed"}], 200, "unavailable", "read_unavailable"),
    ([{"number": 7, "state": "open"}] * 2, 200, "unavailable", "read_unavailable"),
])
def test_last_page_does_not_bypass_row_or_pull_limits(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, object]], limit: int,
    expected: str, error: str,
) -> None:
    monkeypatch.setattr(observation_inventory, "run_cli", lambda argv, **_: (
        subprocess.CompletedProcess(
            argv, 0, "HTTP/1.1 200 OK\r\n\r\n" + json.dumps(rows) + "\n200", "",
        )
    ))
    result = observation_inventory.inventory(
        github_provider(), "owner/repository", api_base="",
        credential_source=with_http_profile(Source(), "direct-v1"),
        max_pulls=limit,
    )
    assert result["outcome"] == expected and result["error"] == error


def test_empty_page_with_next_link_does_not_prove_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(observation_inventory, "run_cli", lambda argv, **_: (
        subprocess.CompletedProcess(
            argv, 0, f'HTTP/1.1 200 OK\r\nLink: {link(2, "next")}\r\n\r\n[]\n200', "",
        )
    ))
    result = observation_inventory.inventory(
        github_provider(), "owner/repository", api_base="",
        credential_source=with_http_profile(Source(), "direct-v1"), page_size=25, max_pages=1,
    )
    assert result["outcome"] == "partial" and result["error"] == "page_limit"
