"""Bounded, cache-only dispatcher and actor views within one repository scope."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from . import attention
from .repository_author import next_action
from .repository_contract import RepositoryIdentity, normalize_exclude_authors
from .repository_reviewer import _activity as _reviewer_activity
from .repository_reviewer import projection
from .repository_subscriptions import RESPONSE_BYTES, _integer

PROTOCOL = "agent-pull-requests.repository-worklists/v1"
_AUTHOR_PRIORITY = {
    "rebase": 60, "fix_checks": 50, "address_review": 40,
    "re_request_review": 40, "mark_ready": 30, "merge_consent": 20,
}


def capability() -> dict[str, Any]:
    """Advertise inert worklists separately from per-PR audit support."""
    return {
        "protocol": PROTOCOL, "operation": "worklists", "effects": "none",
        "forge_reads": False, "storage": "repository_activity_version:1",
        "roles": ["author", "reviewer"], "page_cursor": "projection-sha256",
        "response_bytes": RESPONSE_BYTES,
    }


def _row(pull: dict[str, Any], action: dict[str, Any]) -> dict[str, Any]:
    facts = pull["facts"] or {}
    return {
        "pr": pull["number"], "candidate": {
            "head": facts.get("head_sha"), "base": facts.get("base_sha"),
        },
        "observed_at": pull["observed_at"], **action,
    }


def _authors(
    pulls: list[dict[str, Any]], identity: RepositoryIdentity, consumer: str,
    sequence: int, now: int, max_age_seconds: int,
) -> list[dict[str, Any]]:
    rows: dict[int, dict[str, Any]] = {}
    ranked: list[attention.Attention] = []
    for pull in pulls:
        action = next_action(pull, now=now, max_age_seconds=max_age_seconds)
        row = rows[pull["number"]] = _row(pull, action)
        name = action["action"]
        row["status"] = "actionable" if name in _AUTHOR_PRIORITY else (
            "unavailable" if name == "unknown" else "none" if name == "none" else "waiting"
        )
        if row["status"] != "actionable":
            continue
        try:
            candidate = attention.Candidate(**row["candidate"])
        except ValueError:
            row.update(status="unavailable", action="unknown", reason="candidate-unavailable")
            continue
        activity = pull["activity"] or {}
        cause = activity.get("conflict" if name == "rebase" else "candidate")
        since = cause["since"] if cause else pull["observed_at"]
        row.update(cause=cause, pending_since=since, priority=_AUTHOR_PRIORITY[name])
        ranked.append(attention.Attention(
            attention.PRKey(identity.provider, identity.endpoint, identity.repo, pull["number"],
                            identity.account, identity.namespace),
            candidate, attention.Cursor(1, sequence), "maintainer", consumer, "actionable",
            (action["reason"],), row["priority"], since, pull["observed_at"],
            pull["observed_at"] + max_age_seconds,
        ))
    ordered = [rows[item.key.number] for item in attention.rank(ranked, now=now, aging_seconds=300)]
    return ordered + [rows[number] for number in sorted(rows) if rows[number]["status"] != "actionable"]


def _reviewers(
    state: dict[str, Any], pulls: list[dict[str, Any]], identity: RepositoryIdentity,
    consumer: str, reviewer: str, now: int, max_age_seconds: int,
    exclude_authors: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    view, actions = projection(
        state, identity, consumer, reviewer=reviewer, now=now, max_age_seconds=max_age_seconds,
        exclude_authors=exclude_authors,
    )
    pending = [{**row, "status": "actionable"} for row in actions if row["actor_role"] == "reviewer"]
    selected = {row["pr"] for row in pending}
    unavailable = {row["pr"]: row["reason"] for row in view["unavailable"]}
    author_work = {row["pr"] for row in actions if row["actor_role"] == "author"}
    for pull in sorted(pulls, key=lambda row: row["number"]):
        number = pull["number"]
        if number in selected:
            continue
        facts = pull["facts"] or {}
        author = facts.get("author")
        draft = facts.get("draft") is True and facts.get("pr_state") == "open" and (
            facts.get("merged") is False and isinstance(author, str)
            and author.casefold() != reviewer.casefold()
        )
        changes_requested = (
            facts.get("pr_state") == "open"
            and facts.get("merged") is False
            and facts.get("draft") is not True
            and pull.get("activity") is not None
            and pull.get("observed_at") is not None
            and isinstance(author, str)
            and author.casefold() != reviewer.casefold()
            and _reviewer_activity(
                facts, pull["activity"], reviewer, pull["observed_at"],
            )[0].status == "changes-requested"
        )
        waiting = number in author_work or draft or changes_requested
        status = "unavailable" if number in unavailable else "waiting" if waiting else "none"
        pending.append(_row(pull, {
            "actor": reviewer, "actor_role": "reviewer", "status": status,
            "action": "unknown" if status == "unavailable" else "await_author" if status == "waiting" else "none",
            "reason": unavailable.get(number, "author-action-required" if number in author_work else (
                "draft" if draft else (
                    "changes-requested-on-head" if changes_requested else "no-review-action"
                )
            )),
        }))
    return pending


def _actor(row: dict[str, Any]) -> str | None:
    value = row["actor"]
    return value.casefold() if isinstance(value, str) else None


def page(
    state: dict[str, Any], identity: RepositoryIdentity, consumer: str, *, role: str,
    now: int, reviewer: str | None = None, max_age_seconds: int = 1800,
    after: int = 0, limit: int = 16, cursor: str | None = None,
    exclude_authors: list[str] | None = None,
) -> dict[str, Any]:
    """Return paginated actor groups; recommendations never grant execution authority."""
    _integer(now)
    _integer(max_age_seconds, 1, 86400)
    _integer(after, 0, 800)
    _integer(limit, 1, 16)
    excluded = normalize_exclude_authors(exclude_authors, identity.provider)
    excluded_set = frozenset(excluded)
    if role not in ("author", "reviewer") or (role == "author" and reviewer is not None):
        raise ValueError("explicit author or reviewer worklist role required")
    if cursor is not None and (
        not isinstance(cursor, str) or re.fullmatch(r"[a-f0-9]{64}", cursor) is None
    ) or after and cursor is None:
        raise ValueError("worklist continuation requires its projection cursor")
    repository = next((row for row in state["repositories"]
                       if RepositoryIdentity.parse(row["identity"]).key == identity.key), None)
    pulls = [pull for pull in repository["pulls"] if pull["member"]] if repository else []
    if excluded_set:
        pulls = [
            pull for pull in pulls
            if not (
                isinstance((pull.get("facts") or {}).get("author"), str)
                and pull["facts"]["author"].casefold() in excluded_set
            )
        ]
    inventory = repository["inventory"] if repository else {"outcome": "unknown"}
    sequence = state["next_sequence"] - 1
    if role == "reviewer":
        if not isinstance(reviewer, str):
            raise ValueError("explicit reviewer identity required")
        rows = _reviewers(
            state, pulls, identity, consumer, reviewer, now, max_age_seconds,
            exclude_authors=excluded,
        )
    else:
        rows = _authors(pulls, identity, consumer, sequence, now, max_age_seconds)
    observed = inventory.get("observed_at")
    coverage = "complete" if inventory["outcome"] == "complete" and type(observed) is int and (
        0 <= now - observed < max_age_seconds
    ) else "unavailable"
    if coverage != "complete":
        rows = [{**row, "status": "unavailable", "action": "unknown", "reason": "inventory-unavailable"}
                for row in sorted(rows, key=lambda row: row["pr"])]
    for position, row in enumerate(rows):
        row["position"] = position
    counts = {name: sum(row["status"] == name for row in rows)
              for name in ("actionable", "waiting", "unavailable", "none")}
    next_by_actor: dict[str | None, dict[str, Any]] = {}
    for row in rows:
        if row["status"] == "actionable":
            next_by_actor.setdefault(_actor(row), row)
    result: dict[str, Any] = {
        "protocol": PROTOCOL, "identity": identity.document(), "consumer": consumer,
        "role": role, "reviewer": reviewer, "event_cursor": sequence,
        "inventory": inventory, "coverage": coverage, "counts": counts, "total": len(rows),
        "next_action": next((row for row in rows if row["status"] == "actionable"), None),
    }
    fingerprint: dict[str, Any] = {**result, "rows": rows, "max_age_seconds": max_age_seconds}
    if excluded:
        fingerprint["exclude_authors"] = list(excluded)
    result.update(
        now=now, cursor=hashlib.sha256(json.dumps(
            fingerprint, sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode()).hexdigest(),
        actors=[], returned=0, more=False, next_after=None,
    )
    if cursor is not None and cursor != result["cursor"]:
        raise ValueError("worklist page changed; restart from its current cursor")
    groups: dict[str | None, dict[str, Any]] = {}
    for row in rows[after:after + limit]:
        key = _actor(row)
        group = groups.setdefault(key, {
            "actor": row["actor"], "actor_role": role,
            "next_action": next_by_actor.get(key), "items": [],
        })
        group["items"].append(row)
        result["actors"] = list(groups.values())
        if len(json.dumps(result, allow_nan=False).encode()) > RESPONSE_BYTES - 8192:
            group["items"].pop()
            result["actors"] = [group for group in groups.values() if group["items"]]
            break
        result["returned"] += 1
    if after < len(rows) and not result["returned"]:
        raise ValueError("worklist item exceeds its response budget")
    result["more"] = after + result["returned"] < len(rows)
    result["next_after"] = after + result["returned"] if result["more"] else None
    if len(json.dumps(result, allow_nan=False).encode()) > RESPONSE_BYTES - 8192:
        raise ValueError("worklist metadata exceeds its response budget")
    return result
