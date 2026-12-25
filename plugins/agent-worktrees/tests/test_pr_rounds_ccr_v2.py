"""Replay Copilot overview v2 summaries against the PR bar and round guard."""

from __future__ import annotations

from typing import Any

import pytest

from agent_worktrees import pr_bar, pr_rounds

REVIEWER = pr_bar.COPILOT_REVIEWER
NO_OPEN = "**No open issues** 🎉"


def _details(title: str, content: str = "") -> str:
    return f"<details open>\n<summary><strong>{title}</strong></summary>\n{content}\n</details>"


def _overview(content: str, verdict: str = "🔵 Needs a closer look") -> str:
    return f"<!-- ccr-overview-v2 -->\n\n### {verdict}\n\n{content}\n\n<sub>Review effort: Balanced</sub>"


def _snapshot(*bodies: str) -> pr_bar.Snapshot:
    reviews: list[dict[str, Any]] = [
        {"author": REVIEWER, "state": "COMMENTED", "commit": f"h{i}", "body": body, "id": i}
        for i, body in enumerate(bodies, 1)
    ]
    return pr_bar.Snapshot(repo="example/widgets", number=1, head=f"h{len(bodies)}", reviews=reviews)


@pytest.mark.parametrize(("body", "expected"), [
    (_overview(_details("6 open issues", "- [Consider this](#discussion_r123) · New"),
               "🟡 Changes recommended"), (6, 0)),
    (_overview(_details("1 open issue")), (1, 0)),
    (_overview(NO_OPEN), (0, 0)),
    (_overview(f"{NO_OPEN}\n{_details('1 resolved since last review')}", "🟢 Approved"), (0, 0)),
    (_overview(f"{NO_OPEN}\n{_details('3 previously missed issues', _details('Consider this'))}"), (0, 3)),
    (_overview(f"{NO_OPEN}\n{_details('1 previously missed issue')}"), (0, 1)),
    (_overview("<strong>No open issues</strong>"), (0, 0)),
    (_overview("No open issues"), (0, 0)),
    ("No open findings", (0, 0)),
    ("1 open finding", (1, 0)),
    (f"**2 open findings**\n{_details('Previously missed (2)')}", (2, 2)),
    (f"0 open findings\n{NO_OPEN}\nPreviously missed (2)\n2 previously missed issues", (0, 2)),
])
def test_finding_counts(body: str, expected: tuple[int, int]) -> None:
    assert pr_bar.finding_counts(body) == expected


@pytest.mark.parametrize("heading", ["What <em>changed</em> in this PR", "1 resolved since last review"])
@pytest.mark.parametrize("echoed", [NO_OPEN, "2 open issues", "3 previously missed issues"])
def test_non_finding_details_cannot_supply_or_change_counts(heading: str, echoed: str) -> None:
    section = _details(heading, f"{echoed}\n{_details(echoed)}\n{echoed}")
    assert pr_bar.finding_counts(_overview(section)) is None
    assert pr_bar.finding_counts(_overview(f"{section}\n{_details('6 open issues')}")) == (6, 0)


def test_finding_descriptions_cannot_supply_or_change_counts() -> None:
    descriptions = f"- {NO_OPEN}\n{_details('2 open issues', '3 previously missed issues')}"
    change_summary = _details("What changed in this PR: No open issues")
    assert pr_bar.finding_counts(_overview(f"{_details('6 open issues', descriptions)}\n{change_summary}")) == (6, 0)


def test_top_level_narrative_prose_cannot_spoof_or_conflict_with_counts() -> None:
    prose = "The parser handles 'No open issues' and '2 open issues' summaries, including 3 previously missed issues."
    assert pr_bar.finding_counts(_overview(prose)) is None
    assert pr_bar.finding_counts(_overview(f"{prose}\n\n{_details('1 open issue')}")) == (1, 0)
    assert pr_bar.finding_counts(_overview(f"{prose}\n\n{NO_OPEN}")) == (0, 0)


@pytest.mark.parametrize("example", [
    "```markdown\n**No open issues** 🎉\n```",
    "~~~\nNo open issues\n~~~",
    "    No open issues",
    "### Example output\n    No open issues",
    "```\nfoo\n```\n    No open issues",
    "---\n    <details><summary>No open issues</summary></details>",
    "> **No open issues** 🎉",
    "> <details><summary>No open issues</summary></details>",
    "    <details><summary>No open issues</summary></details>",
    "\t<details><summary><strong>No open issues</strong></summary></details>",
    "`No open issues`",
    "<pre><code>No open issues</code></pre>",
    "<code>**No open issues**</code>",
])
def test_code_examples_cannot_spoof_clean_review(example: str) -> None:
    body = _overview(f"Example output:\n\n{example}")
    assert pr_bar.finding_counts(body) is None
    result = pr_rounds.evaluate(_snapshot(body))
    assert result.verdict == "unknown" and pr_rounds.EXIT[result.verdict] == 12


@pytest.mark.parametrize("example", [
    "Avoid matching `<details>` in inline code.",
    "```html\n<details open>\n```\n",
    "Example:\n\n    <details open>",
    "Example:\n\n    <details><summary>No open issues</summary></details>",
    "### Example\n    <details><summary>No open issues</summary></details>",
    "```\nfoo\n```\n    <details><summary>No open issues</summary></details>",
    "<code><details></code>",
    "<pre><code><details><summary>No open issues</summary></code></pre>",
])
def test_code_example_details_tags_do_not_hide_real_counts(example: str) -> None:
    body = _overview(f"{example}\n\n{_details('2 open issues')}")
    assert pr_bar.finding_counts(body) == (2, 0)
    result = pr_rounds.evaluate(_snapshot(body))
    assert (result.verdict, result.trend) == ("continue", [2])


def test_no_effective_reviews_returns_unknown_exit_12() -> None:
    verdict, reason = pr_rounds.guard([])
    assert verdict == "unknown" and pr_rounds.EXIT[verdict] == 12
    assert "no effective reviews" in reason
    snap = pr_bar.Snapshot(repo="example/widgets", number=1, head="h1", reviews=[])
    result = pr_rounds.evaluate(snap)
    assert result.verdict == "unknown" and result.round == 0
    assert pr_rounds.EXIT[result.verdict] == 12


def test_delayed_older_head_review_cannot_hide_unparseable_current_head() -> None:
    reviews: list[dict[str, Any]] = [
        {"author": REVIEWER, "state": "COMMENTED", "commit": "h2", "at": "2026-10-07T01:00:00Z",
         "body": _overview("Summary unavailable"), "id": 1},
        {"author": REVIEWER, "state": "COMMENTED", "commit": "h1", "at": "2026-10-07T02:00:00Z",
         "body": _overview(_details("2 open issues")), "id": 2},
    ]
    snap = pr_bar.Snapshot(repo="example/widgets", number=1, head="h2", reviews=reviews)
    for cap in (1, 6):
        result = pr_rounds.evaluate(snap, max_rounds=cap)
        assert result.verdict == "unknown" and pr_rounds.EXIT[result.verdict] == 12
        assert "could not parse" in result.reason


@pytest.mark.parametrize("content", [
    f"{NO_OPEN}\n{_details('1 open issue')}",
    f"{_details('1 open issue')}\n{_details('2 open issues')}",
    f"Previously missed (2)\n{_details('1 previously missed issue')}",
])
def test_conflicting_markers_cannot_be_overridden_by_threads(content: str) -> None:
    body = _overview(content)
    assert pr_bar.finding_counts(body) is None
    snap = _snapshot(body)
    snap.threads = [{"author": REVIEWER}]
    assert pr_rounds.evaluate(snap).verdict == "unknown"


@pytest.mark.parametrize(("content", "threads", "status"), [
    (NO_OPEN, 0, "met"),
    (f"{NO_OPEN}\n{_details('3 previously missed issues')}", 0, "failed"),
    (_details("3 open issues"), 3, "failed"),
    (_details("3 open issues"), 2, "unknown"),
])
def test_pr_bar_requires_explicit_counts_that_agree_with_threads(
    content: str, threads: int, status: str,
) -> None:
    snap = _snapshot(_overview(content))
    snap.threads = [{"author": REVIEWER} for _ in range(threads)]
    clause = next(c for c in pr_bar.evaluate(snap).clauses if c.id == "review_findings_zero")
    assert clause.status == status


def test_commented_review_finishes_after_previously_missed_issues_are_fixed() -> None:
    first = _overview(_details("6 open issues"), "🟡 Changes recommended")
    second = _overview(f"{NO_OPEN}\n{_details('3 previously missed issues')}")
    third = _overview(NO_OPEN)
    before = pr_rounds.evaluate(_snapshot(first, second))
    assert (before.verdict, before.trend) == ("continue", [6, 3])
    after = pr_rounds.evaluate(_snapshot(first, second, third))
    assert (after.verdict, after.trend, after.round) == ("done", [6, 3, 0], 2)
    assert pr_rounds.EXIT[after.verdict] == 0


def test_clean_re_reviews_do_not_consume_the_cap_or_stall_a_new_fix_loop() -> None:
    bodies = tuple(_overview(f"{n} open issues") for n in (3, 0, 0, 0, 0, 0, 2))
    result = pr_rounds.evaluate(_snapshot(*bodies), max_rounds=6)
    assert (result.verdict, result.round) == ("continue", 2)
    assert "round 2 of 6" in result.reason


@pytest.mark.parametrize("metrics", [(None,) * 10, (3, None)])
def test_unmeasured_current_review_is_unknown_even_if_the_cap_would_apply(metrics: tuple[int | None, ...]) -> None:
    rounds = [pr_rounds.Round(f"h{i}", "", open=metric) for i, metric in enumerate(metrics)]
    verdict, reason = pr_rounds.guard(rounds, max_rounds=1, head=rounds[-1].head)
    assert verdict == "unknown" and pr_rounds.EXIT[verdict] == 12
    assert "could not parse" in reason and "findings remain" not in reason
    bodies = tuple(_overview("Summary unavailable" if m is None else f"{m} open issues") for m in metrics)
    assert pr_rounds.evaluate(_snapshot(*bodies), max_rounds=1).verdict == "unknown"


@pytest.mark.parametrize("missed", [0, 3])
def test_current_head_overview_can_use_open_reviewer_threads(missed: int) -> None:
    body = _overview(_details(f"{missed} previously missed issues") if missed else "Summary unavailable")
    snap = _snapshot(body, body)
    snap.threads = [
        {"author": REVIEWER.upper()},
        {"author": REVIEWER, "resolved": True},
        {"author": REVIEWER, "outdated": True},
        {"author": "other-reviewer"},
    ]
    old, current = pr_rounds.rounds_of(snap, REVIEWER)
    assert old.metric is None
    assert (current.open, current.missed, current.metric) == (1, missed, 1 + missed)
    assert pr_rounds.evaluate(snap).verdict == "continue"
    snap.errors["threads"] = "Read failed"
    assert pr_rounds.evaluate(snap).verdict == "unknown"
    snap.errors.clear()
    snap.threads.clear()
    assert pr_rounds.evaluate(snap).verdict == "unknown"


def test_non_overview_review_does_not_infer_finding_counts_from_threads() -> None:
    snap = _snapshot("A review without a count")
    snap.threads = [{"author": REVIEWER}]
    assert pr_rounds.evaluate(snap).verdict == "unknown"


def test_round_cap_guides_the_author_to_land_a_narrower_pr() -> None:
    result = pr_rounds.evaluate(_snapshot(_overview("3 open issues"), _overview(NO_OPEN),
                                         _overview("2 open issues")), max_rounds=2)
    assert (result.verdict, result.round) == ("round_cap", 2)
    assert "2 of 2 allowed rounds reported findings" in result.reason
    assert "Split or narrow the PR" in result.reason
    assert "land the converged part and move the remainder to a follow-up PR" in result.reason
