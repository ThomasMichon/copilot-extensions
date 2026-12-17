"""Iteration-aware, fail-closed ADO review projection for PRSnapshot."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from ..pr_observation import ApprovalEvent, Vote
from ..pr_snapshot import Review

Row = Mapping[str, Any]
_OID_RE = re.compile(r"^[0-9a-f]{40}$")
_MAX_PROJECTED_REVIEWS = 1000


def extract_vote_events(
    rows: Iterable[Row],
    *,
    property_value: Any,
    identity: Any,
    instant: Any,
) -> tuple[ApprovalEvent, ...]:
    """Extract and validate VoteUpdate events independently of non-vote discussion comments."""
    events: list[ApprovalEvent] = []
    seen_ids: set[int] = set()
    for row in rows:
        if "isDeleted" in row and type(row["isDeleted"]) is not bool:
            raise ValueError("vote thread deletion evidence is invalid")
        if row.get("isDeleted"):
            continue
        props = row.get("properties") or {}
        if property_value(props, "CodeReviewThreadType") != "VoteUpdate":
            continue
        value = property_value(props, "CodeReviewVoteResult")
        actor = property_value(props, "CodeReviewVotedByTfId")
        reference = property_value(props, "CodeReviewVotedByIdentity")
        if "CodeReviewVotedByIdentity" in props:
            identities = row.get("identities")
            native = (
                identities.get(reference)
                if isinstance(reference, str)
                and reference
                and reference == reference.strip()
                and isinstance(identities, dict)
                else None
            )
            resolved = native.get("id") if isinstance(native, dict) else None
            if (
                not isinstance(resolved, str)
                or not resolved.strip()
                or resolved != resolved.strip()
                or (actor is not None and identity(actor) != identity(resolved))
            ):
                raise ValueError("vote event identity reference is unavailable or conflicting")
            actor = resolved
        if type(value) is not int and not (
            isinstance(value, str) and value in ("-10", "-5", "0", "5", "10")
        ):
            raise ValueError("unsupported native vote value")
        vote = int(value)
        thread_id = row.get("id")
        published = row.get("publishedDate")
        if (
            vote not in (-10, -5, 0, 5, 10)
            or not isinstance(actor, str)
            or not actor.strip()
            or actor != actor.strip()
            or type(thread_id) is not int
            or thread_id < 1
            or thread_id in seen_ids
            or not isinstance(published, str)
            or not instant(published)
        ):
            raise ValueError("vote event identity or timestamp is unavailable")
        seen_ids.add(thread_id)
        events.append(ApprovalEvent(str(thread_id), identity(actor), vote, published))
    return tuple(sorted(events, key=lambda ev: (instant(ev.at), int(ev.id))))


def _validate_iterations(
    rows: Sequence[Row], head: str, *, instant: Any,
) -> tuple[tuple[tuple[int, datetime, str, bool], ...], frozenset[str], int]:
    """Validate contiguous 1..N iterations and detect SHA reuse and retarget boundaries."""
    if not rows:
        raise ValueError("iteration history is empty")
    parsed: list[tuple[int, datetime, str, bool]] = []
    seen_ids: set[int] = set()
    for row in rows:
        iter_id = row.get("id")
        if type(iter_id) is not int or iter_id < 1 or iter_id in seen_ids:
            raise ValueError("invalid or duplicate iteration id")
        seen_ids.add(iter_id)
        commit = (row.get("sourceRefCommit") or {}).get("commitId")
        if not isinstance(commit, str) or not _OID_RE.fullmatch(commit.lower()):
            raise ValueError("invalid iteration source commit")
        created_at = instant(row.get("createdDate"))
        if created_at is None:
            raise ValueError("missing iteration createdDate")
        is_retarget = str(row.get("reason") or "").casefold() == "retarget"
        parsed.append((iter_id, created_at, commit.lower(), is_retarget))
    parsed.sort(key=lambda item: item[0])
    # Require contiguous 1..N history so missing iterations cannot hide intermediate source SHAs.
    if [item[0] for item in parsed] != list(range(1, len(parsed) + 1)):
        raise ValueError("iteration history has gaps or does not start at 1")
    for prev, curr in zip(parsed, parsed[1:]):
        if curr[1] < prev[1]:
            raise ValueError("non-monotonic iteration timestamps")
    if parsed[-1][2] != head.lower():
        raise ValueError("latest iteration does not match PR head")
    # Detect non-contiguous SHA reuse (e.g. A -> B -> A) so SHA-keyed Review.commit_id
    # never aliases an earlier iteration's verdict onto a later iteration.
    seen_runs: set[str] = set()
    reused: set[str] = set()
    prev_sha: str | None = None
    last_retarget_id = 0
    for iter_id, _created_at, sha, is_retarget in parsed:
        if is_retarget:
            last_retarget_id = iter_id
        if sha != prev_sha:
            if sha in seen_runs:
                reused.add(sha)
            seen_runs.add(sha)
            prev_sha = sha
    return tuple(parsed), frozenset(reused), last_retarget_id


def _attribute_iteration(
    event_at: datetime, iterations: tuple[tuple[int, datetime, str, bool], ...],
) -> tuple[int, str]:
    if event_at < iterations[0][1]:
        raise ValueError("vote precedes first iteration")
    chosen_id, chosen_sha = iterations[0][0], iterations[0][2]
    for iter_id, created_at, sha, _is_retarget in iterations[1:]:
        if event_at == created_at:
            raise ValueError("vote timestamp coincides ambiguously with iteration boundary")
        if event_at > created_at:
            chosen_id, chosen_sha = iter_id, sha
        else:
            break
    return chosen_id, chosen_sha


def project_ado_reviews(
    *,
    votes: Sequence[Vote],
    votes_known: bool,
    threads_complete: bool,
    thread_rows: Iterable[Row],
    iterations_complete: bool,
    iteration_rows: Sequence[Row],
    head: str,
    config_reviews: bool,
    property_value: Any,
    identity: Any,
    instant: Any,
) -> tuple[tuple[Review, ...], bool | None]:
    """Build normalized reviews + reviews_complete without fabricating ancestry or synthetic resets."""
    fallback = tuple(
        Review(index + 1, "APPROVED" if vote.vote > 0 else "CHANGES_REQUESTED", vote.actor_id)
        for index, vote in enumerate(
            sorted((v for v in votes if v.vote), key=lambda v: (v.vote < 0, v.actor_id))
        )
    )
    if not config_reviews:
        return fallback, None
    if not (votes_known and threads_complete and iterations_complete):
        return fallback, False
    try:
        iterations, reused_shas, last_retarget_id = _validate_iterations(
            iteration_rows, head, instant=instant,
        )
        events = extract_vote_events(
            thread_rows, property_value=property_value, identity=identity, instant=instant,
        )
    except ValueError:
        return fallback, False

    group_ids = {v.actor_id for v in votes if v.is_group}
    human_standing = {v.actor_id: v.vote for v in votes if not v.is_group}
    by_actor: dict[str, list[ApprovalEvent]] = {}
    for ev in events:
        if ev.actor_id in group_ids:
            continue
        by_actor.setdefault(ev.actor_id, []).append(ev)

    projected: list[Review] = []
    head_lower = head.lower()
    all_actors = sorted(set(human_standing) | set(by_actor))
    for actor_id in all_actors:
        actor_events = by_actor.get(actor_id, [])
        # Reject ambiguous same-actor identical-timestamp vote ties.
        seen_instants: set[datetime] = set()
        active: tuple[ApprovalEvent, int, str] | None = None
        try:
            for ev in actor_events:
                ev_at = instant(ev.at)
                if ev_at is None or ev_at in seen_instants:
                    raise ValueError("ambiguous vote timestamp")
                seen_instants.add(ev_at)
                iter_id, iter_sha = _attribute_iteration(ev_at, iterations)
                if ev.vote == 0:
                    # Explicit withdrawal retires prior verdicts without adding a synthetic review.
                    active = None
                else:
                    active = (ev, iter_id, iter_sha)
        except ValueError:
            return fallback, False

        standing = human_standing.get(actor_id, 0)
        if standing != 0:
            if active is None or active[0].vote != standing or active[2] in reused_shas:
                return fallback, False
            ev, iter_id, iter_sha = active
            # A same-SHA retarget after this vote means the old target verdict cannot be
            # represented safely under a SHA-only Review.commit_id schema -> fail closed.
            if iter_sha == head_lower and iter_id < last_retarget_id:
                return fallback, False
            projected.append(
                Review(
                    id=int(ev.id),
                    state="APPROVED" if ev.vote > 0 else "CHANGES_REQUESTED",
                    user=actor_id,
                    submitted_at=ev.at,
                    commit_id=iter_sha,
                    dismissed=False,
                )
            )
        elif active is not None:
            # Standing vote is 0 (or reviewer removed) despite an earlier non-zero VoteUpdate.
            ev, iter_id, iter_sha = active
            if iter_sha in reused_shas:
                return fallback, False
            if iter_sha == head_lower:
                if iter_id < last_retarget_id:
                    return fallback, False
                # Silent reset/removal on the current head fails closed via dismissed_on_head.
                projected.append(
                    Review(
                        id=int(ev.id),
                        state="DISMISSED",
                        user=actor_id,
                        submitted_at=ev.at,
                        commit_id=head_lower,
                        dismissed=True,
                    )
                )
            # Earlier-iteration silent push-reset leaves no standing verdict (no synthetic review).

    if len(projected) > _MAX_PROJECTED_REVIEWS:
        return fallback, False
    return tuple(sorted(projected, key=lambda r: (r.id, r.user))), True
