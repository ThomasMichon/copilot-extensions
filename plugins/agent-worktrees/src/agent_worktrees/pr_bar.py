"""``pr bar`` -- a PR's merge bar as typed clauses, each with its own evidence.

A PR clears the bar when, **on one head**, every clause is ``met``:

- ``ci_green`` -- every check reported on the head passed (or was skipped/neutral);
- ``review_on_head`` -- the reviewer's (default: Copilot's) latest review is on the head;
- ``review_findings_zero`` -- that review reports no open and no previously missed
  findings, and doesn't disagree with the review threads;
- ``threads_unresolved_zero`` -- no review thread is unresolved;
- ``human_reviews_answered`` -- no human reviewer's latest verdict requests changes;
- ``mergeable`` -- the provider sees no merge conflict;
- ``merge_policy`` -- the repo's own merge policy, through the shared
  ``pr_contract.classify_state`` classifier: no hold label, not a draft or WIP
  title, no provider-level change request, and an approval on the head where the
  policy requires one. For a self-merge repo whose configured reviewer is Copilot,
  a provider-verified Maintainer bypass of the unmet required review plus
  Copilot's review on the head counts as that approval. Without a supplied
  policy it is ``unknown``.

Each clause is ``met`` | ``pending`` (waiting on someone else) | ``failed`` (the
author has something to do) | ``unknown`` (it couldn't be read). The rules that
make it trustworthy rather than merely convenient:

- **Fail closed.** Every list is read to its last page; a page that can't be
  read makes the clauses built on it ``unknown`` -- never ``met`` -- and an empty
  check list is ``unknown``, not passing.
- **Same head.** The head is read before and after everything else; if it moved,
  every clause is ``unknown``: a verdict assembled across two heads describes
  neither.

The read is the provider's own (``PRProvider.get_bar_snapshot``; GitHub's lives in
``providers/github_bar.py``), so this command stays provider-agnostic, and a
provider without one yields :func:`unsupported` -- every clause ``unknown``. The
evaluation is a pure function of the snapshot (:func:`evaluate`), so the same
verdict can be replayed from recorded snapshots.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any

from .pr_bypass_note import BYPASS_APPROVAL_LABEL, is_copilot_login
from .pr_review_policy import latest_effective_reviews, outstanding_change_requests

#: The login GitHub gives Copilot's pull-request reviewer.
COPILOT_REVIEWER = "copilot-pull-request-reviewer"
_CCR_OVERVIEW_V2 = "<!-- ccr-overview-v2 -->"
#: Each clause's evidence is a short tail, never a dump.
EVIDENCE_CAP = 600
CLAUSES = ("ci_green", "review_on_head", "review_findings_zero",
           "threads_unresolved_zero", "human_reviews_answered", "mergeable", "merge_policy")
#: Exit codes of ``pr bar``.
EXIT = {"met": 0, "merged": 0, "pending": 10, "failed": 11, "unknown": 12}

_FAILED_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED",
                       "STARTUP_FAILURE", "STALE"}
_PASSED_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}


@dataclass
class Clause:
    id: str
    status: str
    evidence: str = ""
    error: str = ""

    def __post_init__(self) -> None:
        self.evidence = self.evidence[-EVIDENCE_CAP:]
        self.error = self.error[-EVIDENCE_CAP:]


@dataclass
class Snapshot:
    """What one read of a PR saw. ``errors`` names each part that couldn't be read
    (``pr``, ``checks``, ``reviews``, ``threads``) and why."""

    repo: str
    number: int
    state: str = ""            # OPEN | CLOSED | MERGED
    head: str = ""
    head_after: str = ""       # the head re-read after everything else
    changed: str = ""          # what else about the PR changed between the first and last read
    author: str = ""
    mergeable: str = ""        # MERGEABLE | CONFLICTING | UNKNOWN
    review_decision: str = ""  # the provider's aggregate (APPROVED | CHANGES_REQUESTED | ...), "" if none
    draft: bool = False
    title: str = ""
    labels: list[str] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)    # {name, status, conclusion}
    reviews: list[dict[str, Any]] = field(default_factory=list)   # {author, bot, state, commit, body, at}
    threads: list[dict[str, Any]] = field(default_factory=list)   # {resolved, outdated, path, author}
    errors: dict[str, str] = field(default_factory=dict)


@dataclass
class Bar:
    repo: str
    number: int
    head: str
    state: str
    verdict: str
    clauses: list[Clause]
    observed_at: str

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "clauses": [asdict(c) for c in self.clauses]}


def _short(sha: str) -> str:
    return (sha or "?")[:9]


def _ci(snap: Snapshot) -> Clause:
    if "checks" in snap.errors:
        return Clause("ci_green", "unknown", error=snap.errors["checks"])
    if not snap.checks:
        return Clause("ci_green", "unknown", f"no checks reported on {_short(snap.head)}")
    failed, pending = [], []
    for c in snap.checks:
        conclusion, status = (c.get("conclusion") or "").upper(), (c.get("status") or "").upper()
        if conclusion in _FAILED_CONCLUSIONS or status in ("FAILURE", "ERROR"):
            failed.append(c.get("name") or "?")
        elif conclusion not in _PASSED_CONCLUSIONS and status != "SUCCESS":
            pending.append(c.get("name") or "?")
    if failed:
        return Clause("ci_green", "failed", f"failing on {_short(snap.head)}: {', '.join(failed)}")
    if pending:
        return Clause("ci_green", "pending", f"pending on {_short(snap.head)}: {', '.join(pending)}")
    return Clause("ci_green", "met", f"{len(snap.checks)} checks passed on {_short(snap.head)}")


#: Review states that are in effect: a dismissed or still-pending review isn't.
_EFFECTIVE = ("APPROVED", "CHANGES_REQUESTED", "COMMENTED")
#: Copilot placeholder bodies posted when review execution failed or was rate-limited.
_COPILOT_UNAVAILABLE_PATTERNS = (
    re.compile(
        r"^Copilot was unable to review this pull request due to rate limiting\."
        r"(?: Please try again later\.)?"
        r"(?: (?:See|Learn more(?: at)?)\s+\[[^\]]+\]\(https://docs\.github\.com/[^\s)]+\)(?: for details)?\.)?$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^Copilot encountered an error and was unable to review this pull request\."
        r"(?: You can try again by re-requesting a review\.)?$",
        re.IGNORECASE,
    ),
)


def _matches_reviewer(author: object, reviewer: str) -> bool:
    if is_copilot_login(reviewer):
        return is_copilot_login(author)
    return isinstance(author, str) and author.lower() == reviewer.lower()


def is_copilot_placeholder_review(review: dict[str, Any]) -> bool:
    """True when *review* is a Copilot unavailable/rate-limited placeholder, not a completed review."""
    if not is_copilot_login(review.get("author")):
        return False
    if review.get("state") not in ("COMMENTED", "APPROVED"):
        return False
    raw_body = review.get("body")
    if not isinstance(raw_body, str):
        return False
    body = " ".join(raw_body.split())
    return bool(body) and any(pattern.fullmatch(body) for pattern in _COPILOT_UNAVAILABLE_PATTERNS)


def _is_effective_reviewer_review(review: dict[str, Any], reviewer: str) -> bool:
    return (
        _matches_reviewer(review.get("author"), reviewer)
        and review.get("state") in _EFFECTIVE
        and not is_copilot_placeholder_review(review)
    )


def _order(review: dict[str, Any]) -> tuple[str, int]:
    """Review order: submission time, then the provider's review id (reviews can share
    a second-level timestamp)."""
    rid = review.get("id")
    return (review.get("at") or "", rid if isinstance(rid, int) else 0)


def _latest_by(snap: Snapshot, login: str) -> dict[str, Any] | None:
    mine = [r for r in snap.reviews if _is_effective_reviewer_review(r, login)]
    return max(mine, key=_order) if mine else None


def _latest_placeholder_on_head(snap: Snapshot, reviewer: str) -> dict[str, Any] | None:
    placeholders = [
        r for r in snap.reviews
        if _matches_reviewer(r.get("author"), reviewer)
        and r.get("commit") == snap.head
        and is_copilot_placeholder_review(r)
    ]
    return max(placeholders, key=_order) if placeholders else None


def _review_on_head(snap: Snapshot, reviewer: str) -> Clause:
    if "reviews" in snap.errors:
        return Clause("review_on_head", "unknown", error=snap.errors["reviews"])
    latest = _latest_by(snap, reviewer)
    if latest is not None and latest.get("commit") == snap.head:
        return Clause("review_on_head", "met", f"{reviewer} reviewed {_short(snap.head)} at {latest.get('at')}")
    placeholder = _latest_placeholder_on_head(snap, reviewer)
    if placeholder is not None:
        if latest is None:
            return Clause(
                "review_on_head",
                "pending",
                f"{reviewer} was unable to review {_short(snap.head)} at {placeholder.get('at')} "
                "(placeholder review ignored; request a new review)",
            )
        return Clause(
            "review_on_head",
            "pending",
            f"{reviewer} was unable to review {_short(snap.head)} at {placeholder.get('at')} "
            f"(placeholder review ignored; latest completed review is on {_short(latest.get('commit', ''))}; "
            "request a new review)",
        )
    if latest is None:
        return Clause("review_on_head", "pending", f"no review by {reviewer} yet")
    return Clause("review_on_head", "pending",
                  f"{reviewer}'s latest review ({latest.get('at')}) is on "
                  f"{_short(latest.get('commit', ''))}; the head is {_short(snap.head)}")


_OPEN_COUNT = re.compile(r"\b(?:(\d+)|no)\s+open\s+(?:findings?|issues?)\b", re.IGNORECASE)
_MISSED_COUNT = re.compile(
    r"\b(?:previously\s+missed\s*\((\d+)\)|(\d+)\s+previously\s+missed\s+(?:issues?|findings?)\b)",
    re.IGNORECASE,
)
_BLOCK_TAGS = frozenset({"br", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "p"})
_LITERAL_TAGS = frozenset({"code", "pre", "script", "style", "textarea", "xmp"})
_FENCE_OPEN = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_INDENTED_CODE = re.compile(r"^(?: {4}| {0,3}\t)")
_BLOCK_BOUNDARY = re.compile(
    r"^[ \t]{0,3}(?:"
    r"#{1,6}(?:[ \t]|$)"
    r"|(?:\*[ \t]*){3,}$|(?:-[ \t]*){3,}$|(?:_[ \t]*){3,}$"
    r"|<!--.*-->[ \t]*$"
    r"|</details>[ \t]*$"
    r")",
    re.IGNORECASE,
)
_BLOCKQUOTE = re.compile(r"^[ \t]{0,3}>")


def _strip_markdown_code(body: str) -> str:
    """Remove Markdown fenced, indented, quoted, and inline code before HTML/marker parsing."""
    lines: list[str] = []
    fence_char = ""
    fence_len = 0
    can_start_indented = True
    for line in body.splitlines(keepends=True):
        if fence_char:
            if re.match(rf"^[ \t]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*\r?\n?$", line):
                fence_char = ""
                fence_len = 0
                can_start_indented = True
            lines.append("\n")
            continue
        if not line.strip():
            can_start_indented = True
            lines.append("\n")
            continue
        if can_start_indented and _INDENTED_CODE.match(line):
            lines.append("\n")
            continue
        if _BLOCKQUOTE.match(line):
            can_start_indented = True
            lines.append("\n")
            continue
        if match := _FENCE_OPEN.match(line):
            marker = match.group(1)
            # CommonMark: info strings for backtick fences cannot contain backticks.
            if marker[0] == "`" and "`" in line[match.end():]:
                can_start_indented = False
                lines.append(line)
            else:
                fence_char = marker[0]
                fence_len = len(marker)
                can_start_indented = False
                lines.append("\n")
            continue
        can_start_indented = bool(_BLOCK_BOUNDARY.match(line))
        lines.append(line)
    text = "".join(lines)
    out: list[str] = []
    i = 0
    length = len(text)
    while i < length:
        if text[i] != "`":
            out.append(text[i])
            i += 1
            continue
        run_end = i
        while run_end < length and text[run_end] == "`":
            run_end += 1
        ticks = run_end - i
        close = re.search(rf"(?<!`)`{{{ticks}}}(?!`)", text[run_end:])
        if close is None:
            out.append(text[i:run_end])
            i = run_end
        else:
            span = text[run_end:run_end + close.start()]
            out.append("\n" * span.count("\n") or " ")
            i = run_end + close.end()
    return "".join(out)


def _clean_marker(text: str) -> str:
    collapsed = " ".join(text.split())
    return re.sub(r"[^\w)]+$", "", collapsed).strip(" \t\r\n*_")


class _ReviewSummary(HTMLParser):
    """Keep top-level review lines and count headings, not code examples or descriptions."""

    def __init__(self) -> None:
        super().__init__()
        self.text: list[list[str]] = [[]]
        self.headings: list[str] = []
        self._depth = 0
        self._literal_stack: list[str] = []
        self._summary: list[str] | None = None
        self._has_summary = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _LITERAL_TAGS:
            if not self._depth and not self._literal_stack:
                self.text[-1].append("\n")
            self._literal_stack.append(tag)
            return
        if self._literal_stack:
            return
        if tag == "details":
            if not self._depth:
                self._has_summary = False
            self._depth += 1
        elif tag == "summary" and self._depth == 1 and not self._has_summary:
            self._has_summary = True
            self._summary = []
        elif not self._depth and tag in _BLOCK_TAGS:
            self.text[-1].append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self._literal_stack:
            if tag in self._literal_stack:
                while self._literal_stack:
                    if self._literal_stack.pop() == tag:
                        break
                if not self._depth and not self._literal_stack:
                    self.text[-1].append("\n")
            return
        if tag == "summary" and self._depth == 1 and self._summary is not None:
            heading = _clean_marker(" ".join(self._summary))
            if _OPEN_COUNT.fullmatch(heading) or _MISSED_COUNT.fullmatch(heading):
                self.headings.append(heading)
            self._summary = None
        elif tag == "details" and self._depth:
            self._depth -= 1
            if not self._depth:
                self._summary = None
                self.text.append([])
        elif not self._depth and tag in _BLOCK_TAGS:
            self.text[-1].append("\n")

    def handle_data(self, data: str) -> None:
        if self._literal_stack:
            return
        if not self._depth:
            self.text[-1].append(data)
        elif self._depth == 1 and self._summary is not None:
            self._summary.append(data)


def _finding_signals(body: str) -> tuple[set[int], set[int]]:
    summary = _ReviewSummary()
    summary.feed(_strip_markdown_code(body or ""))
    summary.close()
    candidates = [
        _clean_marker(line)
        for part in summary.text
        for line in "".join(part).splitlines()
    ] + summary.headings
    opened: set[int] = set()
    missed: set[int] = set()
    for candidate in candidates:
        if open_match := _OPEN_COUNT.fullmatch(candidate):
            opened.add(int(open_match.group(1) or 0))
        elif missed_match := _MISSED_COUNT.fullmatch(candidate):
            missed.add(int(missed_match.group(1) or missed_match.group(2)))
    return opened, missed


def finding_counts(body: str) -> tuple[int, int] | None:
    """``(open, previously_missed)`` from a Copilot review summary, or ``None``
    when the open count is absent or the findings signals conflict."""
    opened, missed = _finding_signals(body)
    if len(opened) != 1 or len(missed) > 1:
        return None
    return next(iter(opened)), next(iter(missed), 0)


def _findings(snap: Snapshot, reviewer: str) -> Clause:
    if "reviews" in snap.errors or "threads" in snap.errors:
        return Clause("review_findings_zero", "unknown",
                      error=snap.errors.get("reviews") or snap.errors.get("threads", ""))
    latest = _latest_by(snap, reviewer)
    if latest is None or latest.get("commit") != snap.head:
        return Clause("review_findings_zero", "pending", f"waiting for {reviewer}'s review of {_short(snap.head)}")
    counts = finding_counts(latest.get("body", ""))
    if counts is None:
        return Clause("review_findings_zero", "unknown",
                      f"{reviewer}'s review of {_short(snap.head)} has missing or conflicting finding counts")
    open_count, missed = counts
    reviewer_open = _reviewer_open(snap, reviewer)
    if open_count != reviewer_open:
        return Clause("review_findings_zero", "unknown",
                      f"the summary reports {open_count} open findings but {reviewer_open} "
                      f"thread(s) by {reviewer} are unresolved")
    if open_count or missed:
        return Clause("review_findings_zero", "failed",
                      f"{open_count} open, {missed} previously missed on {_short(snap.head)}")
    return Clause("review_findings_zero", "met", f"0 open, 0 previously missed on {_short(snap.head)}")


def _threads(snap: Snapshot) -> Clause:
    if "threads" in snap.errors:
        return Clause("threads_unresolved_zero", "unknown", error=snap.errors["threads"])
    unresolved = [t for t in snap.threads if _open(t)]
    if unresolved:
        where = ", ".join(sorted({t.get("path") or "(PR)" for t in unresolved}))
        return Clause("threads_unresolved_zero", "failed", f"{len(unresolved)} unresolved: {where}")
    return Clause("threads_unresolved_zero", "met", f"0 unresolved of {len(snap.threads)}")


def _is_human(review: dict[str, Any], snap: Snapshot, reviewer: str) -> bool:
    """A reviewer who is a person: not an app (GraphQL's ``Bot``; a REST login's
    ``[bot]`` suffix, Copilot's reviewer), not the PR's author. A person named as the
    reviewer of record still counts: their change request is a human one."""
    low = (review.get("author") or "").lower()
    return bool(low) and not review.get("bot") and not low.endswith("[bot]") \
        and not is_copilot_login(low) and low != (snap.author or "").lower()


def _humans(snap: Snapshot, reviewer: str) -> Clause:
    if "reviews" in snap.errors:
        return Clause("human_reviews_answered", "unknown", error=snap.errors["reviews"])
    human_reviews = [r for r in snap.reviews if _is_human(r, snap, reviewer)]
    verdicts = latest_effective_reviews(human_reviews, snap.author)
    asking = sorted(
        (r.reviewer for r in verdicts.values() if r.state == "CHANGES_REQUESTED"),
        key=str.casefold,
    )
    if asking:
        return Clause("human_reviews_answered", "failed", f"changes requested by {', '.join(asking)}")
    humans = {r.get("author") for r in snap.reviews if _is_human(r, snap, reviewer)}
    return Clause("human_reviews_answered", "met",
                  f"no outstanding change request ({len(humans)} human reviewer(s))")


def _mergeable(snap: Snapshot) -> Clause:
    if snap.state == "CLOSED":
        return Clause("mergeable", "failed", "the PR is closed without being merged")
    value = (snap.mergeable or "").upper()
    if value == "MERGEABLE":
        return Clause("mergeable", "met", "no merge conflict")
    if value == "CONFLICTING":
        return Clause("mergeable", "failed", "merge conflict with the base")
    return Clause("mergeable", "pending", f"the provider hasn't computed mergeability ({value or 'unset'})")


def _open(thread: dict[str, Any]) -> bool:
    """Still open: neither resolved nor outdated (outdated is terminal in the shared
    thread contract, ``pr_contract.CommentThread``)."""
    return not thread.get("resolved") and not thread.get("outdated")


def _reviewer_open(snap: Snapshot, reviewer: str) -> int:
    return sum(1 for t in snap.threads if _open(t) and _matches_reviewer(t.get("author"), reviewer))


def _outstanding_change_requests(snap: Snapshot) -> list[str]:
    """Reviewers whose latest verdict (approve, request changes, dismissed) requests
    changes: a later review by someone else doesn't answer it."""
    return list(outstanding_change_requests(snap.reviews, snap.author))


def _policy(snap: Snapshot, policy: dict[str, Any] | None) -> Clause:
    """The repo's merge policy (``approval_required``, ``hold_labels``,
    ``wip_title_prefixes``, ``review_blocking``) through the shared classifier."""
    if policy is None:
        return Clause("merge_policy", "unknown", "no merge policy was supplied")
    if "reviews" in snap.errors:
        return Clause("merge_policy", "unknown", error=snap.errors["reviews"])
    from .pr_contract import PRSnapshot, Review, classify_state
    reviews = tuple(
        Review(id=int(r.get("id") or i + 1), state=r.get("state") or "", user=r.get("author") or "",
               submitted_at=r.get("at") or "", commit_id=r.get("commit") or "",
               dismissed=r.get("state") == "DISMISSED")
        for i, r in enumerate(snap.reviews)
        if not is_copilot_placeholder_review(r))
    state = classify_state(
        PRSnapshot(pr_state="closed" if snap.state in ("CLOSED", "MERGED") else "open",
                   merged=snap.state == "MERGED", head_sha=snap.head, reviews=reviews,
                   author=snap.author, labels=tuple(snap.labels), title=snap.title, draft=snap.draft,
                   mergeable={"MERGEABLE": True, "CONFLICTING": False}.get((snap.mergeable or "").upper())),
        hold_labels=policy.get("hold_labels") or (),
        wip_title_prefixes=policy.get("wip_title_prefixes") or (),
        approval_required=bool(policy.get("approval_required", True)),
        review_blocking=bool(policy.get("review_blocking", True)),
    )
    if state.held:
        return Clause("merge_policy", "failed", f"hold label: {', '.join(state.held)}")
    if state.wip:
        return Clause("merge_policy", "failed", "a draft, or a WIP title")
    asking = _outstanding_change_requests(snap)
    if asking:  # any reviewer's latest verdict -- an app's too: the provider blocks on it
        return Clause("merge_policy", "failed", f"changes requested by {', '.join(asking)} (their latest verdict)")
    if snap.review_decision == "CHANGES_REQUESTED":
        return Clause("merge_policy", "failed", "the provider reports an outstanding change request")
    if snap.review_decision == "REVIEW_REQUIRED" and policy.get("review_bypass") is not True:
        # A required-review rule still blocks, unless the provider affirms this actor
        # may bypass it (unknown is not yes) -- the same rule the merge path uses.
        return Clause("merge_policy", "pending", "the provider still requires a review "
                      "(this actor isn't shown to be able to bypass it)")
    if state.verdict == "CHANGES_REQUESTED":
        return Clause("merge_policy", "failed", "the provider's review verdict is changes requested")
    if policy.get("human_approval_required"):
        humans = {}
        for r in sorted(snap.reviews, key=_order):
            if _is_human(r, snap, "") and r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                humans[r["author"]] = r
        if not any(r.get("state") == "APPROVED" and r.get("commit") == snap.head for r in humans.values()):
            return Clause("merge_policy", "pending", "this actor needs a person's approval on "
                          f"{_short(snap.head)} (a reviewer app's doesn't count)")
    if policy.get("approval_required", True) and state.verdict != "APPROVED":
        basis = _bypass_review_basis(snap, policy)
        if basis:
            return Clause("merge_policy", "met", f"no hold, not a draft or WIP, {basis}")
        return Clause("merge_policy", "pending", f"the repo's policy requires an approval on "
                      f"{_short(snap.head)} (verdict: {state.verdict or 'none'})")
    required = "approved" if policy.get("approval_required", True) else "no approval required"
    return Clause("merge_policy", "met", f"no hold, not a draft or WIP, {required}")


def _bypass_review_basis(snap: Snapshot, policy: dict[str, Any]) -> str:
    """The self-merge approval basis: the provider affirmed this actor may bypass
    the unmet required review, the repo's configured reviewer is Copilot, and
    Copilot's latest review is on the head. Never for a demoted actor."""
    if policy.get("review_bypass") is not True or policy.get("human_approval_required"):
        return ""
    reviewer = policy.get("bypass_reviewer") or ""
    if not is_copilot_login(reviewer):
        return ""
    latest = _latest_by(snap, COPILOT_REVIEWER)
    if latest is None or latest.get("commit") != snap.head:
        return ""
    if latest.get("state") not in ("APPROVED", "COMMENTED"):
        return ""
    return f"{BYPASS_APPROVAL_LABEL} ({_short(snap.head)})"


def evaluate(snap: Snapshot, *, reviewer: str = COPILOT_REVIEWER, now: str = "",
             policy: dict[str, Any] | None = None) -> Bar:
    """The bar for one snapshot -- pure, so recorded snapshots replay exactly. *policy*
    is the repo's merge policy (see :func:`_policy`); without it ``merge_policy``
    is ``unknown``, so the bar can't be met by default."""
    observed = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    if "pr" in snap.errors or not snap.head:
        clauses = [Clause(c, "unknown", error=snap.errors.get("pr", "no head read")) for c in CLAUSES]
        return Bar(snap.repo, snap.number, snap.head, snap.state, "unknown", clauses, observed)
    if snap.head_after and snap.head_after != snap.head:
        moved = f"the head moved from {_short(snap.head)} to {_short(snap.head_after)} during the read"
        clauses = [Clause(c, "unknown", moved) for c in CLAUSES]
        return Bar(snap.repo, snap.number, snap.head_after, snap.state, "unknown", clauses, observed)
    if snap.changed:
        clauses = [Clause(c, "unknown", f"the PR changed during the read: {snap.changed}") for c in CLAUSES]
        return Bar(snap.repo, snap.number, snap.head, snap.state, "unknown", clauses, observed)
    clauses = [_ci(snap), _review_on_head(snap, reviewer), _findings(snap, reviewer),
               _threads(snap), _humans(snap, reviewer), _mergeable(snap), _policy(snap, policy)]
    if snap.state == "MERGED":
        verdict = "merged"
    else:
        statuses = {c.status for c in clauses}
        verdict = next((s for s in ("failed", "unknown", "pending") if s in statuses), "met")
    return Bar(snap.repo, snap.number, snap.head, snap.state, verdict, clauses, observed)


def unsupported(repo: str, number: int, provider: str) -> Snapshot:
    """What a provider without a merge-bar read returns: every clause reads ``unknown``."""
    return Snapshot(repo=repo, number=int(number),
                    errors={"pr": f"the {provider} provider has no merge-bar read"})
