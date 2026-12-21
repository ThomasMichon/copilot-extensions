"""``pr rounds``: how a PR's review/fix rounds are trending, and whether to stop.

A **round** is a head the reviewer reviewed: its latest review in effect on that head
(dismissed and pending reviews don't count). The round's **metric** is what that
review reported still to do -- open findings plus previously missed ones
(:func:`agent_worktrees.pr_bar.finding_counts`). A current-head Copilot overview
without an open count can use open reviewer threads as evidence of findings.
Otherwise a missing or conflicting count is unmeasured, never read as zero.

The **guard** is pure (:func:`guard`):

- ``done`` -- the latest round measured zero, on the PR's current head: nothing left
  to fix. A clean review of an older head is ``continue`` -- the new head is unreviewed.
- ``plateau`` -- with at least ``plateau_passes + 1`` measured rounds since the last
  clean round, none of the last ``plateau_passes`` improved on the best metric before
  them. Stop and rethink rather than run another round.
- ``round_cap`` -- ``max_rounds`` rounds reported findings. Split or narrow the PR:
  land the converged part and move the remainder to a follow-up PR.
- ``continue`` -- otherwise: "Round N of M", counting only rounds with findings.
- ``unknown`` -- no round could be measured, the latest review on the current head
  is unmeasured, or the read failed or was mixed (as in ``pr bar``). Exits 12.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, TypedDict

from . import pr_bar

DEFAULT_MAX_ROUNDS = 6
DEFAULT_PLATEAU_PASSES = 3
EXIT = {"done": 0, "continue": 0, "plateau": 20, "round_cap": 21, "unknown": 12}


@dataclass
class Round:
    head: str
    at: str
    open: int | None = None
    missed: int | None = None

    @property
    def metric(self) -> int | None:
        return None if self.open is None else self.open + (self.missed or 0)


class _RoundRecord(TypedDict):
    head: str
    at: str
    open: int | None
    missed: int | None
    metric: int | None


@dataclass
class Guard:
    repo: str
    number: int
    round: int
    max_rounds: int
    plateau_passes: int
    verdict: str
    reason: str
    trend: list[int] = field(default_factory=list)  # the measured metrics, oldest first
    rounds: list[_RoundRecord] = field(default_factory=list)  # every round, oldest first

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def rounds_of(snap: pr_bar.Snapshot, reviewer: str) -> list[Round]:
    """The reviewer's rounds, oldest first: one per head, from its latest review in
    effect on that head (ordered by that review)."""
    latest: dict[str, dict[str, Any]] = {}
    for r in sorted(snap.reviews, key=pr_bar._order):
        if ((r.get("author") or "").lower() == reviewer.lower() and r.get("state") in pr_bar._EFFECTIVE
                and r.get("commit")):
            latest[r["commit"]] = r
    out: list[Round] = []
    for head, r in sorted(latest.items(), key=lambda kv: pr_bar._order(kv[1])):
        body: str = r.get("body") or ""
        counts = pr_bar.finding_counts(body)
        if (counts is None and snap.head and head == snap.head and "threads" not in snap.errors
                and body.lstrip().startswith(pr_bar._CCR_OVERVIEW_V2)):
            reviewer_open = pr_bar._reviewer_open(snap, reviewer)
            if reviewer_open:
                opened, missed = pr_bar._finding_signals(body)
                if not opened and len(missed) <= 1:
                    counts = reviewer_open, next(iter(missed), 0)
        out.append(Round(head=head, at=r.get("at") or "", open=counts[0] if counts else None,
                         missed=counts[1] if counts else None))
    return out


def _measured(rounds: list[Round]) -> list[int]:
    return [metric for r in rounds if (metric := r.metric) is not None]


def guard(rounds: list[Round], *, max_rounds: int = DEFAULT_MAX_ROUNDS,
          plateau_passes: int = DEFAULT_PLATEAU_PASSES, head: str = "") -> tuple[str, str]:
    """``(verdict, reason)`` for *rounds* (oldest first); see the module docstring.
    *head*, when given, is the PR's current head: a clean round on an older head
    isn't ``done`` -- the current head hasn't been reviewed yet."""
    n = len(rounds)
    measured = _measured(rounds)
    if not rounds:
        return "unknown", "no effective reviews by the selected reviewer to measure"
    current = next((r for r in reversed(rounds) if r.head == head), None) if head else rounds[-1]
    if current is not None:
        if current.metric is None:
            return "unknown", "could not parse the reviewer's summary for finding counts"
        if current.metric == 0:
            return "done", f"round {n} reported nothing left to fix"
    else:
        if not measured:
            return "unknown", "could not parse the reviewer's summary for finding counts"
        if rounds[-1].metric == 0:
            return "continue", (f"the last review (round {n}, on {pr_bar._short(rounds[-1].head)}) was clean, "
                                f"but the head {pr_bar._short(head)} hasn't been reviewed yet")
    # A clean round ends its fix loop; new findings cannot improve on an earlier zero.
    last_clean = next((i for i in reversed(range(len(measured))) if measured[i] == 0), -1)
    active = measured[last_clean + 1:]
    if plateau_passes > 0 and len(active) >= plateau_passes + 1:
        best_before, recent = min(active[:-plateau_passes]), active[-plateau_passes:]
        if min(recent) >= best_before:
            return "plateau", (f"no improvement in the last {plateau_passes} rounds (best before: "
                               f"{best_before}; since: {', '.join(map(str, recent))}) -- the loop isn't "
                               "converging: look for a lower-level fix, or bring in a person")
    finding_rounds = sum(metric > 0 for metric in measured)
    if finding_rounds >= max_rounds:
        return "round_cap", (f"{finding_rounds} of {max_rounds} allowed rounds reported findings. "
                             "Split or narrow the PR: land the converged part and move the remainder "
                             "to a follow-up PR.")
    trend = f" (findings: {' -> '.join(map(str, measured))})" if measured else ""
    return "continue", f"round {finding_rounds} of {max_rounds}: the stop condition isn't met yet{trend}"


def evaluate(snap: pr_bar.Snapshot, *, reviewer: str = pr_bar.COPILOT_REVIEWER,
             max_rounds: int = DEFAULT_MAX_ROUNDS, plateau_passes: int = DEFAULT_PLATEAU_PASSES) -> Guard:
    """The guard for one read of a PR -- pure, so recorded snapshots replay exactly."""
    if "pr" in snap.errors or "reviews" in snap.errors:
        why = snap.errors.get("reviews") or snap.errors.get("pr")
        return Guard(snap.repo, snap.number, 0, max_rounds, plateau_passes, "unknown", str(why))
    # A mixed read fails closed, as pr_bar.evaluate does: reviews fetched before the head
    # moved (or the PR changed) can't say the loop is done, stuck or out of rounds.
    stale = ("no head read" if not snap.head else
             f"the head moved from {pr_bar._short(snap.head)} to {pr_bar._short(snap.head_after)} during the read"
             if snap.head_after and snap.head_after != snap.head else
             f"the PR changed during the read: {snap.changed}" if snap.changed else "")
    if stale:
        return Guard(snap.repo, snap.number, 0, max_rounds, plateau_passes, "unknown", stale)
    rounds = rounds_of(snap, reviewer)
    verdict, reason = guard(rounds, max_rounds=max_rounds, plateau_passes=plateau_passes, head=snap.head)
    trend = _measured(rounds)
    return Guard(snap.repo, snap.number, sum(metric > 0 for metric in trend), max_rounds, plateau_passes,
                 verdict, reason, trend=trend,
                 rounds=[{"head": r.head, "at": r.at, "open": r.open, "missed": r.missed, "metric": r.metric}
                         for r in rounds])
