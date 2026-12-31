"""Strict parent-chain commit ancestry in Gitea PR snapshots."""

from __future__ import annotations

import json
from typing import Any

import pytest

from agent_worktrees.pr_snapshot import Review
from agent_worktrees.pr_snapshot_payload import snapshot_payload
from agent_worktrees.providers import gitea

HEAD, BASE, OLD, ORPHAN = "a" * 40, "c" * 40, "b" * 40, "e" * 40


@pytest.mark.parametrize("newest_first", [True, False])
def test_gitea_snapshot_walks_parent_ancestry_only_for_earlier_commit_reviews(
    monkeypatch: pytest.MonkeyPatch, newest_first: bool,
) -> None:
    pr: dict[str, Any] = {
        "state": "open",
        "head": {"sha": HEAD},
        "base": {"sha": BASE, "ref": "main"},
    }
    commits_oldest_first: list[dict[str, Any]] = [
        {"sha": OLD, "parents": None},
        {"sha": HEAD, "parents": [{"sha": OLD}]},
        {"sha": ORPHAN, "parents": [{"sha": HEAD}]},
    ]
    commits_payload = list(reversed(commits_oldest_first)) if newest_first else commits_oldest_first
    selected = gitea.GiteaProvider()
    urls: list[str] = []

    def request(method: str, url: str, token: Any) -> tuple[int, str]:
        urls.append(url)
        if "/commits" in url:
            return 200, json.dumps(commits_payload)
        return 200, json.dumps(pr)

    monkeypatch.setattr(selected, "_curl", request)
    monkeypatch.setattr(selected, "_combined_status_state", lambda *_a, **_kw: "")

    # Steady-state review on head_sha performs ZERO /commits requests.
    monkeypatch.setattr(
        selected, "_all_review_objs",
        lambda *_a, **_kw: (Review(1, "APPROVED", "reviewer", "2026-01-01T00:00:00Z", HEAD),),
    )
    snap_same = selected.get_snapshot(
        "example/repo", 7, api_base="https://forge.example.test", token="synthetic",
    )
    assert snap_same.commit_shas == ()
    assert "commit_shas" not in snapshot_payload(
        snap_same, "example/repo", 7, "gitea", "https://forge.example.test",
    )
    assert not any("/commits" in u for u in urls)

    # Non-dismissed review on an earlier commit triggers one bounded /commits walk.
    urls.clear()
    monkeypatch.setattr(
        selected, "_all_review_objs",
        lambda *_a, **_kw: (Review(1, "REQUEST_CHANGES", "reviewer", "2026-01-01T00:00:00Z", OLD),),
    )
    snap_earlier = selected.get_snapshot(
        "example/repo", 7, api_base="https://forge.example.test", token="synthetic",
    )
    assert snap_earlier.commit_shas == (OLD, HEAD)
    assert ORPHAN not in snap_earlier.commit_shas
    payload = snapshot_payload(
        snap_earlier, "example/repo", 7, "gitea", "https://forge.example.test",
    )
    assert payload["commit_shas"] == [OLD, HEAD]
    assert sum("/commits" in u for u in urls) == 1

    # Same reviewer requested changes on A then approved current head B: ZERO /commits calls.
    urls.clear()
    monkeypatch.setattr(
        selected, "_all_review_objs",
        lambda *_a, **_kw: (
            Review(1, "REQUEST_CHANGES", "reviewer", "2026-01-01T00:00:00Z", OLD),
            Review(2, "APPROVED", "reviewer", "2026-01-01T00:05:00Z", HEAD),
        ),
    )
    snap_resolved = selected.get_snapshot(
        "example/repo", 7, api_base="https://forge.example.test", token="synthetic",
    )
    assert snap_resolved.commit_shas == ()
    assert not any("/commits" in u for u in urls)

    # Another reviewer with an unresolved earlier review still triggers /commits.
    urls.clear()
    monkeypatch.setattr(
        selected, "_all_review_objs",
        lambda *_a, **_kw: (
            Review(1, "REQUEST_CHANGES", "reviewer", "2026-01-01T00:00:00Z", OLD),
            Review(2, "APPROVED", "reviewer", "2026-01-01T00:05:00Z", HEAD),
            Review(3, "REQUEST_CHANGES", "alice", "2026-01-01T00:01:00Z", OLD),
        ),
    )
    snap_other = selected.get_snapshot(
        "example/repo", 7, api_base="https://forge.example.test", token="synthetic",
    )
    assert snap_other.commit_shas == (OLD, HEAD)
    assert sum("/commits" in u for u in urls) == 1

    # Earlier decisive verdict + only COMMENTED on head still preserves author evidence.
    urls.clear()
    monkeypatch.setattr(
        selected, "_all_review_objs",
        lambda *_a, **_kw: (
            Review(1, "REQUEST_CHANGES", "reviewer", "2026-01-01T00:00:00Z", OLD),
            Review(2, "COMMENTED", "reviewer", "2026-01-01T00:05:00Z", HEAD),
        ),
    )
    snap_comment = selected.get_snapshot(
        "example/repo", 7, api_base="https://forge.example.test", token="synthetic",
    )
    assert snap_comment.commit_shas == (OLD, HEAD)
    assert sum("/commits" in u for u in urls) == 1

    # /commits HTTP failure degrades cleanly to empty commit_shas without failing snapshot.
    def request_fail(method: str, url: str, token: Any) -> tuple[int, str]:
        if "/commits" in url:
            return 500, "error"
        return 200, json.dumps(pr)

    monkeypatch.setattr(selected, "_curl", request_fail)
    snap_fail = selected.get_snapshot(
        "example/repo", 7, api_base="https://forge.example.test", token="synthetic",
    )
    assert snap_fail.commit_shas == () and snap_fail.head_sha == HEAD


def test_gitea_snapshot_propagates_observation_credential_error_from_commits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.providers.observation_credentials import ObservationCredentialError

    pr: dict[str, Any] = {
        "state": "open",
        "head": {"sha": HEAD},
        "base": {"sha": BASE, "ref": "main"},
    }
    selected = gitea.GiteaProvider()

    def request(method: str, url: str, token: Any) -> tuple[int, str]:
        if "/commits" in url:
            raise ObservationCredentialError("credential exhausted")
        return 200, json.dumps(pr)

    monkeypatch.setattr(selected, "_curl", request)
    monkeypatch.setattr(selected, "_combined_status_state", lambda *_a, **_kw: "")
    monkeypatch.setattr(
        selected, "_all_review_objs",
        lambda *_a, **_kw: (Review(1, "REQUEST_CHANGES", "reviewer", "2026-01-01T00:00:00Z", OLD),),
    )
    with pytest.raises(ObservationCredentialError, match="credential exhausted"):
        selected.get_snapshot(
            "example/repo", 7, api_base="https://forge.example.test", token="synthetic",
        )


@pytest.mark.parametrize(("reviews", "expect_commits_call"), [
    # Fractional seconds: .500Z on HEAD is newer than 00Z on OLD -> 0 /commits calls.
    (
        (
            Review(1, "REQUEST_CHANGES", "reviewer", "2026-01-01T00:00:00Z", OLD),
            Review(2, "APPROVED", "reviewer", "2026-01-01T00:00:00.500Z", HEAD),
        ),
        False,
    ),
    # Reversed fractional seconds: .500Z on OLD is newer than 00Z on HEAD -> 1 /commits call.
    (
        (
            Review(1, "APPROVED", "reviewer", "2026-01-01T00:00:00Z", HEAD),
            Review(2, "REQUEST_CHANGES", "reviewer", "2026-01-01T00:00:00.500Z", OLD),
        ),
        True,
    ),
    # Timezone offset: +02:00 (= 00:00:00Z) on OLD is older than 00:00:01Z on HEAD -> 0 calls.
    (
        (
            Review(1, "REQUEST_CHANGES", "reviewer", "2026-01-01T02:00:00+02:00", OLD),
            Review(2, "APPROVED", "reviewer", "2026-01-01T00:00:01Z", HEAD),
        ),
        False,
    ),
    # Unqualified timestamp on decisive review -> conservatively fetches /commits.
    (
        (
            Review(1, "REQUEST_CHANGES", "reviewer", "", OLD),
            Review(2, "APPROVED", "reviewer", "2026-01-01T00:00:01Z", HEAD),
        ),
        True,
    ),
])
def test_gitea_snapshot_uses_normalized_review_time_for_fractional_offset_and_unqualified(
    monkeypatch: pytest.MonkeyPatch, reviews: tuple[Review, ...], expect_commits_call: bool,
) -> None:
    pr: dict[str, Any] = {
        "state": "open",
        "head": {"sha": HEAD},
        "base": {"sha": BASE, "ref": "main"},
    }
    commits = [
        {"sha": HEAD, "parents": [{"sha": OLD}]},
        {"sha": OLD, "parents": []},
    ]
    selected = gitea.GiteaProvider()
    urls: list[str] = []

    def request(method: str, url: str, token: Any) -> tuple[int, str]:
        urls.append(url)
        if "/commits" in url:
            return 200, json.dumps(commits)
        return 200, json.dumps(pr)

    monkeypatch.setattr(selected, "_curl", request)
    monkeypatch.setattr(selected, "_combined_status_state", lambda *_a, **_kw: "")
    monkeypatch.setattr(selected, "_all_review_objs", lambda *_a, **_kw: reviews)
    snap = selected.get_snapshot(
        "example/repo", 7, api_base="https://forge.example.test", token="synthetic",
    )
    assert any("/commits" in u for u in urls) is expect_commits_call
    assert snap.commit_shas == ((OLD, HEAD) if expect_commits_call else ())


def test_gitea_snapshot_paginates_server_clamped_commit_pages_and_retains_base_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mid = "d" * 40
    pr: dict[str, Any] = {
        "state": "open",
        "head": {"sha": HEAD},
        "base": {"sha": BASE, "ref": "main"},
    }
    # Server clamps to 1 commit per page; OLD is already on base (no PR-commit row of its own).
    pages = {
        "page=1": [{"sha": HEAD, "parents": [{"sha": mid}]}],
        "page=2": [{"sha": mid, "parents": [{"sha": OLD}]}],
        "page=3": [],
    }
    selected = gitea.GiteaProvider()
    commit_urls: list[str] = []

    def request(method: str, url: str, token: Any) -> tuple[int, str]:
        if "/commits" in url:
            commit_urls.append(url)
            for key, payload in pages.items():
                if key in url:
                    return 200, json.dumps(payload)
            return 200, "[]"
        return 200, json.dumps(pr)

    monkeypatch.setattr(selected, "_curl", request)
    monkeypatch.setattr(selected, "_combined_status_state", lambda *_a, **_kw: "")
    monkeypatch.setattr(
        selected, "_all_review_objs",
        lambda *_a, **_kw: (Review(1, "REQUEST_CHANGES", "reviewer", "2026-01-01T00:00:00Z", OLD),),
    )
    snap = selected.get_snapshot(
        "example/repo", 7, api_base="https://forge.example.test", token="synthetic",
    )
    assert snap.commit_shas == (OLD, mid, HEAD)
    assert len(commit_urls) == 2 and "page=1" in commit_urls[0] and "page=2" in commit_urls[1]
