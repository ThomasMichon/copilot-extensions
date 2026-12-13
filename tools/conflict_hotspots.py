#!/usr/bin/env python3
"""Report the files that most often make pull requests conflict on ``dev``.

Each pull request squash-merged into ``dev`` during the window is replayed
against the commits that landed on ``dev`` while it was open::

    git merge-tree --write-tree --merge-base=<merge parent> <dev at PR creation> <merge commit>

The three-way merge applies the PR's squash diff to ``dev`` as it was when the
PR was opened, so a conflict means the PR and the commits that landed during
its review edited the same lines. The method and the baseline measurement are
in ``efforts/2026/12/13 conflict-free-submissions/README.md``.

Two agents editing the same real source is a legitimate conflict. A
*non-source* file (data, documentation, workflow, manifest: anything without a
code suffix that is not committed executable) that keeps conflicting is usually
a shared list, a pinned digest or a monolithic document that every PR must
edit -- the pattern CONTRIBUTING.md's "Shared files that make PRs conflict"
rules forbid. The report ranks both kinds and calls out non-source files at or
above ``--threshold`` conflicting PRs.

Usage::

    python tools/conflict_hotspots.py                  # 7 complete UTC days before today
    python tools/conflict_hotspots.py --days 14 --until 2026-12-07
    python tools/conflict_hotspots.py --file-issue     # create or update the tracking issue

``--file-issue`` keeps one open ``conflict-hotspot`` issue: it rewrites that
issue's body every run and creates one only when a non-source hotspot exists.
Exit code is nonzero only when creating or editing the issue fails.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import PurePosixPath

DEFAULT_REPO = "ThomasMichon/copilot-extensions"
DEFAULT_DEV_REF = "origin/dev"
ISSUE_LABEL = "conflict-hotspot"
ISSUE_TITLE = "Conflict hotspots on dev"
SEARCH_LIMIT = 1000

SOURCE_SUFFIXES = frozenset({
    ".bash", ".bat", ".c", ".cjs", ".cmd", ".cpp", ".cs", ".go", ".h", ".java",
    ".js", ".jsx", ".mjs", ".ps1", ".psd1", ".psm1", ".py", ".pyi", ".rb", ".rs",
    ".sh", ".ts", ".tsx",
})
SOURCE_NAMES = frozenset({"Dockerfile"})


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[Sequence[str]], CommandResult]


@dataclass(frozen=True)
class MergedPullRequest:
    number: int
    created_at: str
    merge_commit: str


@dataclass(frozen=True)
class Replay:
    number: int
    intervening: int
    conflicts: tuple[str, ...]
    skipped: str | None = None
    executables: frozenset[str] = frozenset()


@dataclass(frozen=True)
class FileStats:
    path: str
    source: bool
    prs: tuple[int, ...]
    sole: int


@dataclass(frozen=True)
class Summary:
    replayed: int
    skipped: Counter[str]
    exposed: int
    conflicted: int
    non_source_only: int
    files: tuple[FileStats, ...]


def run(argv: Sequence[str]) -> CommandResult:
    completed = subprocess.run(list(argv), capture_output=True, text=True, check=False)
    return CommandResult(completed.returncode, completed.stdout, completed.stderr)


def is_source(path: str, executables: frozenset[str] = frozenset()) -> bool:
    """Code: a known code suffix, a Dockerfile, or a file committed executable."""
    name = PurePosixPath(path)
    return name.suffix.lower() in SOURCE_SUFFIXES or name.name in SOURCE_NAMES or path in executables


def window_days(until: date | None, days: int, today: date) -> list[date]:
    """The ``days`` UTC days ending at ``until``, by default the last complete day.

    Ending before ``today`` keeps consecutive weekly runs contiguous: a merge
    later on the day of a run falls into the next run's window.
    """
    last = until or today - timedelta(days=1)
    return [last - timedelta(days=offset) for offset in range(days - 1, -1, -1)]


def parse_merged(payload: str) -> tuple[int, list[MergedPullRequest]]:
    """Parse ``gh pr list --json number,createdAt,mergeCommit`` output.

    Returns the number of rows returned, for the search-cap check, and the rows
    that have a merge commit.
    """
    rows: object = json.loads(payload or "[]")
    if not isinstance(rows, list):
        raise ValueError("gh pr list did not return a JSON array")
    merged: list[MergedPullRequest] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("gh pr list returned a non-object row")
        number = row.get("number")
        created = row.get("createdAt")
        commit = row.get("mergeCommit")
        oid = commit.get("oid") if isinstance(commit, dict) else None
        if isinstance(number, int) and isinstance(created, str) and isinstance(oid, str) and oid:
            merged.append(MergedPullRequest(number, created, oid))
    return len(rows), merged


def merged_pull_requests(repo: str, days: Iterable[date], gh: Runner) -> list[MergedPullRequest]:
    """List PRs merged into ``dev`` on each day; one query per day stays under the search cap."""
    found: dict[int, MergedPullRequest] = {}
    for day in days:
        result = gh([
            "gh", "pr", "list", "--repo", repo, "--base", "dev", "--state", "merged",
            "--search", f"merged:{day.isoformat()}", "--limit", str(SEARCH_LIMIT),
            "--json", "number,createdAt,mergeCommit",
        ])
        if result.returncode != 0:
            raise RuntimeError(f"gh pr list for {day}: {result.stderr.strip()}")
        returned, rows = parse_merged(result.stdout)
        if returned >= SEARCH_LIMIT:
            raise RuntimeError(f"{day} returned {SEARCH_LIMIT} PRs; the search may be truncated")
        for pr in rows:
            found[pr.number] = pr
    return [found[number] for number in sorted(found)]


def replay(pr: MergedPullRequest, dev_ref: str, git: Runner) -> Replay:
    """Three-way merge the PR's squash diff with what landed on ``dev`` while it was open."""
    parent = git(["git", "rev-parse", "--verify", "--quiet", f"{pr.merge_commit}^"])
    if parent.returncode != 0:
        return Replay(pr.number, 0, (), "merge commit outside fetched history")
    base = git(["git", "rev-list", "-1", "--first-parent", f"--before={pr.created_at}", dev_ref])
    if base.returncode != 0 or not base.stdout.strip():
        return Replay(pr.number, 0, (), "created before fetched history")
    parent_oid, base_oid = parent.stdout.strip(), base.stdout.strip()
    if base_oid == parent_oid:
        return Replay(pr.number, 0, ())
    count = git(["git", "rev-list", "--count", "--first-parent", f"{base_oid}..{parent_oid}"])
    intervening = int(count.stdout.strip() or "0") if count.returncode == 0 else 0
    merged = git([
        "git", "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z",
        f"--merge-base={parent_oid}", base_oid, pr.merge_commit,
    ])
    if merged.returncode == 0:
        return Replay(pr.number, intervening, ())
    if merged.returncode != 1:
        return Replay(pr.number, intervening, (), "merge-tree failed")
    paths = sorted({path for path in merged.stdout.split("\0")[1:] if path})
    executables = _executables(paths, (pr.merge_commit, parent_oid), git)
    return Replay(pr.number, intervening, tuple(paths), executables=executables)


def _executables(paths: Sequence[str], commits: Iterable[str], git: Runner) -> frozenset[str]:
    """Paths committed executable on either side, so a deleted script still counts as code."""
    found: set[str] = set()
    for commit in commits:
        modes = git(["git", "ls-tree", "-z", commit, "--", *paths])
        if modes.returncode == 0:
            found.update(
                entry.split("\t", 1)[1]
                for entry in modes.stdout.split("\0")
                if entry.startswith("100755 ") and "\t" in entry
            )
    return frozenset(found)


def summarize(replays: Iterable[Replay]) -> Summary:
    skipped: Counter[str] = Counter()
    by_file: defaultdict[str, list[int]] = defaultdict(list)
    executables: set[str] = set()
    sole: Counter[str] = Counter()
    replayed = exposed = conflicted = non_source_only = 0
    for item in replays:
        if item.skipped is not None:
            skipped[item.skipped] += 1
            continue
        replayed += 1
        exposed += item.intervening > 0
        if not item.conflicts:
            continue
        conflicted += 1
        executables |= item.executables
        non_source_only += not any(is_source(path, item.executables) for path in item.conflicts)
        for path in item.conflicts:
            by_file[path].append(item.number)
        if len(item.conflicts) == 1:
            sole[item.conflicts[0]] += 1
    files = sorted(
        (
            FileStats(path, is_source(path, frozenset(executables)), tuple(sorted(prs)), sole[path])
            for path, prs in by_file.items()
        ),
        key=lambda stats: (-len(stats.prs), -stats.sole, stats.path),
    )
    return Summary(replayed, skipped, exposed, conflicted, non_source_only, tuple(files))


def hotspots(summary: Summary, threshold: int) -> list[FileStats]:
    return [stats for stats in summary.files if not stats.source and len(stats.prs) >= threshold]


def _percent(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "n/a"


def render(summary: Summary, *, first: date, last: date, threshold: int, top: int) -> str:
    total = summary.replayed
    lines = [
        f"## {ISSUE_TITLE}",
        "",
        f"PRs merged into `dev` from {first.isoformat()} to {last.isoformat()} (UTC), "
        "each replayed against the commits that landed while it was open.",
        "",
        f"- Replayed: {total}; {summary.exposed} had commits land on `dev` while open.",
        f"- Would have conflicted: {summary.conflicted} ({_percent(summary.conflicted, total)}).",
        f"- Conflicted only on non-source files: {summary.non_source_only} "
        f"({_percent(summary.non_source_only, total)}).",
    ]
    if summary.skipped:
        reasons = ", ".join(f"{reason}: {count}" for reason, count in sorted(summary.skipped.items()))
        lines.append(f"- Not replayed: {reasons}.")
    flagged = hotspots(summary, threshold)
    lines += ["", f"### Non-source hotspots ({threshold}+ conflicting PRs)", ""]
    if flagged:
        lines += [f"- `{stats.path}`: {len(stats.prs)} PRs, {stats.sole} with no other conflict" for stats in flagged]
        lines += [
            "",
            "A non-source file that keeps conflicting is usually a shared list, a pinned digest or "
            "a monolithic document. Derive it, split it per directory, or move it to a post-merge "
            "workflow (CONTRIBUTING.md, \"Shared files that make PRs conflict\").",
        ]
    else:
        lines.append("None.")
    if summary.files:
        lines += ["", "### Conflicting files", ""]
        lines += ["| File | Kind | PRs | Only conflict | Examples |", "|---|---|---|---|---|"]
        for stats in summary.files[:top]:
            kind = "source" if stats.source else "non-source"
            examples = ", ".join(f"#{number}" for number in stats.prs[-5:])
            lines.append(f"| `{stats.path}` | {kind} | {len(stats.prs)} | {stats.sole} | {examples} |")
        if len(summary.files) > top:
            lines.append(f"\n{len(summary.files) - top} more conflicting files are not listed.")
    lines += ["", "_Generated by `tools/conflict_hotspots.py`._", ""]
    return "\n".join(lines)


def sync_issue(repo: str, body: str, create: bool, gh: Runner) -> int:
    """Rewrite the open tracking issue, or create one when ``create``. Returns the exit code."""
    lookup = gh([
        "gh", "issue", "list", "--repo", repo, "--label", ISSUE_LABEL, "--state", "open",
        "--json", "number", "--limit", "1",
    ])
    try:
        rows: object = json.loads(lookup.stdout or "[]") if lookup.returncode == 0 else None
    except json.JSONDecodeError:
        rows = None
    if not isinstance(rows, list):
        print(f"[WARN] issue lookup failed, not filing: {lookup.stderr.strip()}", file=sys.stderr)
        return 0
    existing = rows[0].get("number") if rows and isinstance(rows[0], dict) else None
    if isinstance(existing, int):
        argv = ["gh", "issue", "edit", str(existing), "--repo", repo, "--body", body]
    elif create:
        argv = ["gh", "issue", "create", "--repo", repo, "--title", ISSUE_TITLE, "--label", ISSUE_LABEL, "--body", body]
    else:
        print("[OK] no non-source hotspot and no open issue -- nothing to file.")
        return 0
    result = gh(argv)
    if result.returncode != 0:
        print(f"[ERROR] {argv[2]} failed: {result.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"[OK] issue {argv[2]}: {result.stdout.strip() or existing}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--dev-ref", default=DEFAULT_DEV_REF, help="local ref holding dev's history")
    parser.add_argument("--days", type=int, default=7, help="days of merges to replay (default 7)")
    parser.add_argument("--until", type=date.fromisoformat, help="last UTC day of the window (default yesterday)")
    parser.add_argument("--threshold", type=int, default=3, help="conflicting PRs that make a non-source hotspot")
    parser.add_argument("--top", type=int, default=40, help="conflicting files to list")
    parser.add_argument("--file-issue", action="store_true", help="create or update the tracking issue")
    args = parser.parse_args(argv)
    days = window_days(args.until, max(args.days, 1), datetime.now(timezone.utc).date())
    prs = merged_pull_requests(args.repo, days, run)
    summary = summarize(replay(pr, args.dev_ref, run) for pr in prs)
    report = render(summary, first=days[0], last=days[-1], threshold=args.threshold, top=args.top)
    print(report)
    if not args.file_issue:
        return 0
    return sync_issue(args.repo, report, bool(hotspots(summary, args.threshold)), run)


if __name__ == "__main__":
    sys.exit(main())
