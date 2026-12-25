"""Orthogonal activity metadata in the existing repository-cache envelope."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

_VERDICTS = frozenset(("APPROVED", "COMMENT", "COMMENTED", "REQUEST_CHANGES", "CHANGES_REQUESTED"))
_OID = re.compile(r"[a-f0-9]{40}(?:[a-f0-9]{24})?")


@dataclass(frozen=True)
class ReviewEvidence:
    submitted_at: float
    review_id: int
    signature: str


def review_evidence(row: dict[str, Any], observed_at: int) -> ReviewEvidence | None:
    """Bind actual submitted metadata, not request/draft or inferred head ordering."""
    if (
        row.get("state") not in _VERDICTS or row.get("dismissed") is not False
        or type(row.get("id")) is not int or row["id"] < 1
        or not isinstance(row.get("user"), str) or not row["user"].strip()
        or not isinstance(row.get("commit_id"), str) or not _OID.fullmatch(row["commit_id"])
        or not isinstance(row.get("submitted_at"), str)
    ):
        return None
    try:
        submitted = datetime.fromisoformat(row["submitted_at"].replace("Z", "+00:00"))
        timestamp = submitted.timestamp()
        if submitted.tzinfo is None or not 0 <= timestamp <= observed_at:
            return None
    except (ValueError, TypeError, OSError, OverflowError):
        return None
    selected = {name: row[name] for name in (
        "id", "state", "user", "commit_id", "dismissed", "submitted_at",
    )}
    signature = hashlib.sha256(json.dumps(
        selected, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode()).hexdigest()
    return ReviewEvidence(timestamp, row["id"], signature)


def validate_commit_shas(value: object) -> list[str]:
    """Validate optional bounded PR commit OIDs before uniqueness checks."""
    if not isinstance(value, list) or not 1 <= len(value) <= 250:
        raise ValueError("invalid commit history")
    for oid in value:
        if not isinstance(oid, str) or _OID.fullmatch(oid) is None:
            raise ValueError("invalid commit history")
    if len(set(value)) != len(value):
        raise ValueError("invalid commit history")
    return list(value)


def commit_precedes_head(head_sha: object, commit_shas: object, commit_id: str) -> bool:
    """True only when verified PR commit order proves ``commit_id`` strictly precedes ``head_sha``."""
    if (
        not isinstance(head_sha, str) or not _OID.fullmatch(head_sha)
        or not isinstance(commit_id, str) or not _OID.fullmatch(commit_id)
        or commit_id == head_sha
        or not isinstance(commit_shas, list) or len(commit_shas) < 2
        or commit_shas[-1] != head_sha
        or any(not isinstance(oid, str) or not _OID.fullmatch(oid) for oid in commit_shas)
    ):
        return False
    return commit_id in commit_shas[:-1]


def extend_facts(value: dict[str, Any]) -> None:
    """Preserve prior facts without inventing their missing activity coverage."""
    value.update(reviews_complete=None, updated_at=None)
    for review in value["reviews"]:
        review["submitted_at"] = None


def adopt(
    store: Any, *, lifecycle_checkpoint: Callable[[], None], expires_at: int,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, str]:
    """Upgrade a valid continuing envelope while its existing owner excludes old readers."""
    if not store.repository_activity or not callable(lifecycle_checkpoint):
        raise ValueError("selected activity owner and reader lifecycle required")
    store.check_current(expires_at, checkpoint)
    with store._lock() as lock:
        store.check_current(expires_at, checkpoint)
        lifecycle_checkpoint()
        document = store._read_document()
        if "repository_activity_version" in document:
            store._validate_owner(document)
            return {"status": "already_adopted"}
        prior = copy.copy(store)
        prior.repository_activity = False
        prior._validate_owner(document)
        selected = copy.deepcopy(document)
        state = selected["repository_cache"]
        for repository in state["repositories"]:
            for pull in repository["pulls"]:
                pull["activity"] = None
                if pull["facts"] is not None:
                    extend_facts(pull["facts"])
        for event in state["events"]:
            if event["facts"] is not None and event["kind"] != "coverage":
                extend_facts(event["facts"])
        selected["repository_activity_version"] = 1
        store._validate_owner(selected)
        lock.assert_owned()
        lifecycle_checkpoint()
        store.check_current(expires_at, checkpoint)
        from .watch_storage import _atomic_write_json
        _atomic_write_json(store.path, selected)
        store.check_current(expires_at, checkpoint)
        return {"status": "adopted"}


def validate(value: object, observed_at: int | None) -> None:
    """Validate stable source-observation causes without requiring retained event bodies."""
    if value is None:
        return
    if not isinstance(value, dict) or set(value) != {
        "candidate", "conflict", "observed_reviews", "candidate_reviews",
    }:
        raise ValueError("invalid repository activity")
    for name in ("observed_reviews", "candidate_reviews"):
        reviews = value[name]
        if not isinstance(reviews, list) or len(reviews) > 1000 or any(
            not isinstance(item, str) or re.fullmatch(r"[a-f0-9]{64}", item) is None
            for item in reviews
        ) or len(set(reviews)) != len(reviews):
            raise ValueError("invalid observed review evidence")
    if not set(value["candidate_reviews"]) <= set(value["observed_reviews"]):
        raise ValueError("candidate review basis was not previously observed")
    for name in ("candidate", "conflict"):
        cause = value[name]
        if cause is None and name == "conflict":
            continue
        if not isinstance(cause, dict) or set(cause) != {"event_id", "since"} or (
            not isinstance(cause["event_id"], str)
            or re.fullmatch(r"[a-f0-9]{32}", cause["event_id"]) is None
            or type(cause["since"]) is not int or observed_at is None
            or not 0 <= cause["since"] <= observed_at
        ):
            raise ValueError("invalid repository activity cause")


def _initial_review_signatures(
    initial_facts: dict[str, Any] | None, candidate_since: int,
) -> set[str]:
    """Signatures proven present in the immutable initial candidate event."""
    if not isinstance(initial_facts, dict) or initial_facts.get("reviews_complete") is not True:
        return set()
    reviews = initial_facts.get("reviews")
    if not isinstance(reviews, list):
        return set()
    return {
        evidence.signature
        for row in reviews
        if isinstance(row, dict)
        and (evidence := review_evidence(row, candidate_since)) is not None
    }


def advance(
    previous: dict[str, Any] | None, facts: dict[str, Any], activity: dict[str, Any] | None,
    event_id: str | None, observed_at: int, *, commit_shas: list[str] | None = None,
    initial_candidate_facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Unchanged refreshes retain original candidate/conflict cause and age."""
    candidate_changed = previous is None or any(
        previous[name] != facts[name] for name in ("head_sha", "base_sha")
    )
    is_transition = activity is None or candidate_changed
    observed_reviews = set(activity["observed_reviews"]) if activity is not None else set()
    if activity is None or candidate_changed:
        if event_id is None:
            raise ValueError("candidate cause requires its atomic publication event")
        preserved_conflict = (
            activity["conflict"]
            if (
                activity is not None
                and previous is not None
                and previous["head_sha"] == facts["head_sha"]
                and facts["mergeable"] is False
                and activity.get("conflict") is not None
            )
            else None
        )
        activity = {
            "candidate": {"event_id": event_id, "since": observed_at},
            "conflict": preserved_conflict,
            "observed_reviews": sorted(observed_reviews),
            "candidate_reviews": sorted(observed_reviews),
        }
    if facts["reviews_complete"] is True:
        qualified = [(row, evidence) for row in facts["reviews"]
                     if (evidence := review_evidence(row, observed_at)) is not None]
        observed_reviews = {evidence.signature for _row, evidence in qualified}
        candidate_since = activity["candidate"]["since"]
        initial_observed = (
            set() if is_transition
            else _initial_review_signatures(initial_candidate_facts, candidate_since)
        )
        proven_earlier = {
            evidence.signature
            for row, evidence in qualified
            if commit_shas is not None
            and evidence.submitted_at <= candidate_since
            and (is_transition or evidence.signature in initial_observed)
            and commit_precedes_head(facts["head_sha"], commit_shas, row["commit_id"])
        }
        activity["observed_reviews"] = sorted(observed_reviews)
        activity["candidate_reviews"] = sorted(
            (set(activity["candidate_reviews"]) & observed_reviews) | proven_earlier,
        )
    if facts["mergeable"] is False and activity["conflict"] is None:
        if event_id is None:
            raise ValueError("conflict cause requires its atomic publication event")
        activity["conflict"] = {"event_id": event_id, "since": observed_at}
    elif facts["mergeable"] is True:
        activity["conflict"] = None
    return activity
