"""Conflict-hotspot report: replay classification, ranking and issue upkeep."""
from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date, timedelta

import pytest

import conflict_hotspots as hotspots
from conflict_hotspots import CommandResult, MergedPullRequest, Replay

PR = MergedPullRequest(7, "2026-12-01T10:00:00Z", "m" * 40)


class FakeRunner:
    """Answers each command by its leading words; records every call."""

    def __init__(self, answers: dict[tuple[str, ...], CommandResult]) -> None:
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str]) -> CommandResult:
        self.calls.append(list(argv))
        for prefix, answer in self.answers.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return answer
        raise AssertionError(f"unexpected command {argv}")


def ok(stdout: str = "", code: int = 0) -> CommandResult:
    return CommandResult(code, stdout, "")


def git_runner(base: str, merge_tree: CommandResult, parent_code: int = 0) -> FakeRunner:
    return FakeRunner({
        ("git", "rev-parse"): ok("p\n", parent_code),
        ("git", "rev-list", "-1"): ok(base),
        ("git", "rev-list", "--count"): ok("3\n"),
        ("git", "merge-tree"): merge_tree,
        ("git", "ls-tree"): ok(),
    })


def test_replay_reports_conflicting_paths_against_commits_landed_while_open() -> None:
    runner = git_runner("b\n", ok("tree\0b.json\0tools/run\0b.json\0", 1))
    # The PR deleted the executable script, so only the merge parent has its mode.
    runner.answers = {
        ("git", "ls-tree", "-z", PR.merge_commit): ok("100644 blob y\tb.json\x00"),
        ("git", "ls-tree", "-z", "p"): ok("100755 blob x\ttools/run\x00100644 blob y\tb.json\x00"),
        **runner.answers,
    }

    result = hotspots.replay(PR, "origin/dev", runner)

    assert result == Replay(7, 3, ("b.json", "tools/run"), executables=frozenset({"tools/run"}))
    merge = runner.calls[-3]
    assert merge[-3:] == ["--merge-base=p", "b", PR.merge_commit]
    assert runner.calls[-2:] == [
        ["git", "ls-tree", "-z", commit, "--", "b.json", "tools/run"] for commit in (PR.merge_commit, "p")
    ]
    assert ["git", "rev-list", "-1", "--first-parent", f"--before={PR.created_at}", "origin/dev"] in runner.calls


@pytest.mark.parametrize(
    ("runner", "expected"),
    [
        (git_runner("b\n", ok("tree\0")), Replay(7, 3, ())),
        (git_runner("p\n", ok("unused", 1)), Replay(7, 0, ())),
        (git_runner("", ok()), Replay(7, 0, (), "created before fetched history")),
        (git_runner("b\n", ok(), parent_code=1), Replay(7, 0, (), "merge commit outside fetched history")),
        (git_runner("b\n", ok("", 128)), Replay(7, 3, (), "merge-tree failed")),
    ],
    ids=["clean", "nothing-landed", "base-unfetched", "merge-unfetched", "merge-tree-error"],
)
def test_replay_separates_clean_unexposed_and_unreplayable(runner: FakeRunner, expected: Replay) -> None:
    assert hotspots.replay(PR, "origin/dev", runner) == expected


def test_summary_ranks_files_and_counts_non_source_only_conflicts() -> None:
    summary = hotspots.summarize([
        Replay(1, 2, ("list.json",)),
        Replay(2, 1, ("list.json", "tool.py")),
        Replay(3, 4, ("list.json", "notes.md")),
        Replay(4, 0, ()),
        Replay(5, 1, ()),
        Replay(6, 0, (), "created before fetched history"),
        Replay(7, 1, ("tools/run", "app.cmd", "Dockerfile"), executables=frozenset({"tools/run"})),
    ])

    assert (summary.replayed, summary.exposed, summary.conflicted, summary.non_source_only) == (6, 5, 4, 2)
    assert summary.skipped == {"created before fetched history": 1}
    assert [(f.path, f.source, f.prs, f.sole) for f in summary.files] == [
        ("list.json", False, (1, 2, 3), 1),
        ("Dockerfile", True, (7,), 0),
        ("app.cmd", True, (7,), 0),
        ("notes.md", False, (3,), 0),
        ("tool.py", True, (2,), 0),
        ("tools/run", True, (7,), 0),
    ]
    assert [f.path for f in hotspots.hotspots(summary, 3)] == ["list.json"]
    assert hotspots.hotspots(summary, 4) == []

    report = hotspots.render(summary, first=date(2026, 12, 1), last=date(2026, 12, 7), threshold=3, top=4)
    assert "- Would have conflicted: 4 (66.7%)." in report
    assert "- Conflicted only on non-source files: 2 (33.3%)." in report
    assert "- `list.json`: 3 PRs, 1 with no other conflict" in report
    assert "| `notes.md` | non-source | 1 | 0 | #3 |" in report
    assert "| `app.cmd` | source | 1 | 0 | #7 |" in report
    assert "tool.py" not in report
    assert "2 more conflicting files are not listed." in report


def test_merged_pull_requests_queries_each_day_and_refuses_a_truncated_search() -> None:
    rows = [
        {"number": 9, "createdAt": "2026-12-01T00:00:00Z", "mergeCommit": {"oid": "a"}},
        {"number": 8, "createdAt": "2026-12-01T00:00:00Z", "mergeCommit": None},
    ]
    runner = FakeRunner({("gh", "pr", "list"): ok(json.dumps(rows))})
    days = hotspots.window_days(date(2026, 12, 7), 2, date(2026, 12, 9))

    assert hotspots.merged_pull_requests("o/r", days, runner) == [MergedPullRequest(9, "2026-12-01T00:00:00Z", "a")]
    assert [call[call.index("--search") + 1] for call in runner.calls] == ["merged:2026-12-06", "merged:2026-12-07"]

    full: list[dict[str, object]] = [{"number": 0, "createdAt": "x", "mergeCommit": None}]
    full += [{"number": n, "createdAt": "x", "mergeCommit": {"oid": "a"}} for n in range(1, hotspots.SEARCH_LIMIT)]
    with pytest.raises(RuntimeError, match="truncated"):
        hotspots.merged_pull_requests("o/r", days, FakeRunner({("gh", "pr", "list"): ok(json.dumps(full))}))


@pytest.mark.parametrize(
    ("listed", "create", "verb", "code"),
    [
        (ok('[{"number": 12}]'), False, "edit", 0),
        (ok("[]"), True, "create", 0),
        (ok("[]"), False, None, 0),
        (ok("", 1), True, None, 0),
    ],
    ids=["rewrites-open-issue", "creates-for-hotspot", "no-hotspot-no-issue", "lookup-failure-files-nothing"],
)
def test_sync_issue_keeps_one_open_issue(listed: CommandResult, create: bool, verb: str | None, code: int) -> None:
    runner = FakeRunner({("gh", "issue", "list"): listed, ("gh", "issue"): ok("url\n")})

    assert hotspots.sync_issue("o/r", "body", create, runner) == code

    writes = [call for call in runner.calls if call[2] != "list"]
    assert [call[2] for call in writes] == ([verb] if verb else [])
    if verb == "edit":
        assert writes[0][3] == "12"
    if verb:
        assert writes[0][-2:] == ["--body", "body"]


def test_sync_issue_fails_when_the_write_fails() -> None:
    runner = FakeRunner({("gh", "issue", "list"): ok("[]"), ("gh", "issue", "create"): ok("", 1)})

    assert hotspots.sync_issue("o/r", "body", True, runner) == 1


def test_default_window_ends_on_the_last_complete_day() -> None:
    monday = date(2026, 12, 14)

    this_run = hotspots.window_days(None, 7, monday)
    next_run = hotspots.window_days(None, 7, monday + timedelta(days=7))

    assert (this_run[0], this_run[-1]) == (date(2026, 12, 7), date(2026, 12, 13))
    assert next_run[0] == this_run[-1] + timedelta(days=1)
