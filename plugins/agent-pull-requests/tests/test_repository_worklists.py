"""Actor grouping preserves cache scope, ranked advice and explicit uncertainty."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import repository_worklists
from test_repository_reviewer import HEAD, observe, request, setup, verdict


def _items(result: dict[str, Any]) -> list[dict[str, Any]]:
    return sorted(
        [row for group in result["actors"] for row in group["items"]],
        key=lambda row: row["position"],
    )


def test_author_groups_keep_whole_scope_next_action_on_later_pages(tmp_path: Path) -> None:
    selected = setup(tmp_path)
    observe(selected, number=7, members=(7, 8), author="Author", mergeable=False)
    observe(selected, number=8, members=(7, 8), author="author", draft=True)
    before = selected[1].path.read_bytes()

    first = request(selected, "worklists", role="author", limit=1)
    second = request(selected, "worklists", role="author", limit=1,
                     after=first["next_after"], cursor=first["cursor"])

    assert first["counts"] == {"actionable": 2, "waiting": 0, "unavailable": 0, "none": 0}
    assert first["next_action"]["pr"] == second["next_action"]["pr"] == 7
    assert _items(first)[0]["action"] == "rebase"
    assert _items(second)[0]["action"] == "mark_ready"
    assert second["actors"][0]["next_action"]["pr"] == 7
    assert first["more"] and not second["more"] and second["next_after"] is None
    assert selected[1].path.read_bytes() == before

    both = request(selected, "worklists", role="author")
    assert len(both["actors"]) == 1
    assert [row["pr"] for row in _items(both)] == [7, 8]


def test_reviewer_worklist_keeps_author_work_out_of_its_action_queue(tmp_path: Path) -> None:
    selected = setup(tmp_path)
    observe(selected, number=7, members=(7, 8, 9))
    observe(selected, number=8, members=(7, 8, 9), mergeable=False)
    observe(selected, number=9, members=(7, 8, 9), reviews=[verdict(commit_id=HEAD)])
    result = request(selected, "worklists", role="reviewer", reviewer="reviewer")
    assert result["next_action"]["pr"] == 7
    assert [(row["pr"], row["action"]) for row in _items(result)] == [
        (7, "initial_verdict"), (8, "await_author"), (9, "unknown"),
    ]
    assert result["counts"] == {"actionable": 1, "waiting": 1, "unavailable": 1, "none": 0}
    assert all(row["actor_role"] == "reviewer" for row in _items(result))
    assert _items(result)[2]["reason"] == "reviewed-base-unknown"

    # Current-head REQUEST_CHANGES waits on the author instead of reporting unavailable.
    observe(
        selected,
        number=9,
        members=(7, 8, 9),
        reviews=[verdict(commit_id=HEAD, state="REQUEST_CHANGES")],
    )
    after_req = request(selected, "worklists", role="reviewer", reviewer="reviewer")
    assert after_req["counts"] == {"actionable": 1, "waiting": 2, "unavailable": 0, "none": 0}
    assert _items(after_req)[2]["status"] == "waiting"
    assert _items(after_req)[2]["action"] == "await_author"
    assert _items(after_req)[2]["reason"] == "changes-requested-on-head"


def test_waiting_and_unavailable_authors_are_not_dispatch_recommendations(tmp_path: Path) -> None:
    selected = setup(tmp_path)
    observe(selected, number=7, members=(7, 8, 9), author="waiting")
    observe(selected, number=8, members=(7, 8, 9), author="missing", reviews_complete=False)
    observe(selected, number=9, members=(7, 8, 9), author="closed", pr_state="closed")
    result = request(selected, "worklists", role="author")
    assert result["next_action"] is None
    assert result["counts"] == {"actionable": 0, "waiting": 1, "unavailable": 1, "none": 1}
    assert all(group["next_action"] is None for group in result["actors"])


@pytest.mark.parametrize(("changes", "status", "reason"), [
    ({}, "waiting", "draft"),
    ({"mergeable": False}, "waiting", "draft"),
    ({"pr_state": "closed"}, "none", "no-review-action"),
    ({"merged": True}, "none", "no-review-action"),
    ({"author": "REVIEWER"}, "none", "no-review-action"),
    ({"author": ""}, "unavailable", "author-unavailable"),
])
def test_reviewer_draft_waiting_preserves_terminal_self_and_unavailable_outcomes(
    tmp_path: Path, changes: dict[str, Any], status: str, reason: str,
) -> None:
    selected = setup(tmp_path)
    observe(selected, draft=True, **changes)
    result = request(selected, "worklists", role="reviewer", reviewer="reviewer")
    row, = _items(result)
    assert (row["status"], row["reason"]) == (status, reason)
    assert result["counts"][status] == 1
    assert result["next_action"] is None and result["actors"][0]["next_action"] is None


def test_stale_draft_is_unavailable_even_with_fresh_complete_inventory(tmp_path: Path) -> None:
    selected = setup(tmp_path)
    observe(selected, number=7, members=(7, 8), draft=True)
    selected[0][0] = 2800
    observe(selected, number=8, members=(7, 8))
    result = request(selected, "worklists", role="reviewer", reviewer="reviewer")
    assert result["coverage"] == "complete"
    stale = next(row for row in _items(result) if row["pr"] == 7)
    assert (stale["status"], stale["reason"]) == ("unavailable", "evidence-incomplete-or-stale")
    assert result["counts"] == {"actionable": 1, "waiting": 0, "unavailable": 1, "none": 0}


def test_unknown_inventory_differs_from_complete_empty_inventory(tmp_path: Path) -> None:
    selected = setup(tmp_path)
    unknown = request(selected, "worklists", role="author")
    assert unknown["coverage"] == "unavailable" and unknown["total"] == 0
    identity, projection = selected[2], selected[3]
    projection.apply(
        {identity.key: {"outcome": "complete", "numbers": [], "pages": 1, "error": ""}},
        {}, expires_at=10000,
    )
    empty = request(selected, "worklists", role="author")
    assert empty["coverage"] == "complete" and empty["total"] == 0
    assert empty["next_action"] is None and empty["actors"] == []


def test_continuation_rejects_changed_or_stale_projection(tmp_path: Path) -> None:
    selected = setup(tmp_path)
    observe(selected, number=7, members=(7, 8), draft=True)
    observe(selected, number=8, members=(7, 8), draft=True)
    first = request(selected, "worklists", role="author", limit=1)
    selected[0][0] = 2800
    stale = request(selected, "worklists", role="author")
    assert stale["coverage"] == "unavailable"
    assert stale["next_action"] is None and stale["counts"]["unavailable"] == 2
    with pytest.raises(ValueError, match="page changed"):
        request(selected, "worklists", role="author", after=1, cursor=first["cursor"])
    selected[0][0] = 1000
    observe(selected, number=8, members=(7, 8), mergeable=False)
    with pytest.raises(ValueError, match="page changed"):
        request(selected, "worklists", role="author", after=1, cursor=first["cursor"])


@pytest.mark.parametrize("payload", [
    {}, {"role": "dispatcher"}, {"role": "reviewer"}, {"role": "author", "reviewer": "reviewer"},
    {"role": "author", "after": 1}, {"role": "author", "limit": 17},
    {"role": "reviewer", "reviewer": "[invalid]"}, {"role": "author", "cursor": True},
])
def test_worklist_rejects_ambiguous_or_unbounded_requests(tmp_path: Path, payload: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        request(setup(tmp_path), "worklists", **payload)


def test_worklist_refuses_unselected_activity_and_oversized_first_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="selected activity"):
        request(setup(tmp_path / "plain", activity=False), "worklists", role="author")
    selected = setup(tmp_path / "active")
    observe(selected, draft=True)
    monkeypatch.setattr(repository_worklists, "RESPONSE_BYTES", 8193)
    with pytest.raises(ValueError, match="response budget"):
        request(selected, "worklists", role="author")


def test_author_ranking_uses_shared_aging_and_preserves_each_actor_next_item(tmp_path: Path) -> None:
    selected = setup(tmp_path)
    selected[0][0] = 0
    observe(selected, number=7, members=(7, 8), author="draft-author", draft=True)
    selected[0][0] = 9300
    observe(selected, number=8, members=(7, 8), author="conflict-author", mergeable=False)
    result = selected[-1].execute(
        selected[2].key, "consumer", "worklists", {"role": "author", "max_age_seconds": 20000},
        expires_at=20000,
    )
    assert [row["pr"] for row in _items(result)] == [7, 8]
    assert [group["next_action"]["pr"] for group in result["actors"]] == [7, 8]


def test_exclude_authors_filters_maintainer_worklists_and_next_actions_fail_closed(
    tmp_path: Path,
) -> None:
    selected = setup(tmp_path)
    observe(selected, number=7, members=(7, 8, 9, 10), author="Contributor-A", draft=True)
    observe(selected, number=8, members=(7, 8, 9, 10), author="Maintainer-B", mergeable=False)
    observe(selected, number=9, members=(7, 8, 9, 10), author="reviewer", mergeable=False)
    observe(selected, number=10, members=(7, 8, 9, 10), author="")

    author_wl = request(
        selected, "worklists", role="author",
        exclude_authors=["maintainer-b", "REVIEWER"],
    )
    assert [row["pr"] for row in _items(author_wl)] == [7, 10]
    assert author_wl["counts"] == {"actionable": 1, "waiting": 0, "unavailable": 1, "none": 0}
    assert author_wl["next_action"]["pr"] == 7

    reviewer_wl = request(
        selected, "worklists", role="reviewer", reviewer="reviewer",
        exclude_authors=["MAINTAINER-B"],
    )
    assert [row["pr"] for row in _items(reviewer_wl)] == [7, 9, 10]
    assert reviewer_wl["counts"] == {"actionable": 0, "waiting": 1, "unavailable": 1, "none": 1}

    next_all = request(selected, "next-actions", reviewer="reviewer")
    next_filtered = request(
        selected, "next-actions", reviewer="reviewer", exclude_authors=["maintainer-b"],
    )
    assert [row["pr"] for row in next_all["next_actions"]] == [8]
    assert next_filtered["next_actions"] == []
    assert next_filtered["cursor"] != next_all["cursor"]

    with pytest.raises(ValueError, match="page changed"):
        request(
            selected, "worklists", role="author", after=1, cursor=author_wl["cursor"],
            exclude_authors=["maintainer-b"],
        )
    with pytest.raises(ValueError, match="duplicate excluded author"):
        request(
            selected, "worklists", role="author",
            exclude_authors=["maintainer-b", "MAINTAINER-B"],
        )
    with pytest.raises(ValueError, match="invalid excluded author"):
        request(selected, "worklists", role="author", exclude_authors=["bad login"])


def test_exclude_authors_omits_known_excluded_author_before_availability_checks(
    tmp_path: Path,
) -> None:
    selected = setup(tmp_path)
    observe(selected, number=7, members=(7, 8), author="Maintainer-B", base_sha="")
    observe(selected, number=8, members=(7, 8), author="")

    unfiltered = request(selected, "next-actions", reviewer="reviewer")
    assert {item["pr"] for item in unfiltered["unavailable"]} == {7, 8}

    filtered = request(
        selected, "next-actions", reviewer="reviewer", exclude_authors=["maintainer-b"],
    )
    assert filtered["unavailable"] == [{"pr": 8, "reason": "author-unavailable"}]
