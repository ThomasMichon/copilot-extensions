"""Cache-only operator audit of one admitted repository scope."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .repository_author import next_action as author_action
from .repository_contract import RepositoryIdentity
from .repository_subscriptions import RESPONSE_BYTES, _integer, _status

PROTOCOL = "agent-pull-requests.repository-audit/v1"
FACTS = (
    "head_sha", "base_sha", "author", "draft", "mergeable", "merged", "pr_state", "reviews_complete",
    "checks_state", "checks_complete",
)
REVIEW = ("user", "state", "commit_id", "submitted_at", "dismissed")


def capability() -> dict[str, Any]:
    """Declare the actual read-only audit view, not a forge comparison."""
    return {
        "protocol": PROTOCOL, "operation": "audit", "forge_reads": False, "effects": "none",
        "registrations": "own-consumer-opaque;foreign-counts", "response_bytes": RESPONSE_BYTES,
        "perspectives": ["author", "reviewer"],
    }


def _opaque(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _registrations(
    state: dict[str, Any], key: str, consumer: str, now: int, floor: int,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    own: list[dict[str, Any]] = []
    foreign: dict[str, int] = {}
    for row in state["registrations"]:
        if row["target"] != key:
            continue
        status = _status(row, now)
        if row["consumer"] != consumer:
            foreign[status] = foreign.get(status, 0) + 1
            continue
        own.append({
            "registration": _opaque(row["registration_id"]), "status": status,
            "expires_at": row["expires_at"], "acknowledged": row["acknowledged"],
            "delivered": row["delivered"],
            "pending": sum(1 for event in state["events"] if (
                event["target"] == key and event["sequence"] > row["acknowledged"]
                and (status == "active" or event["sequence"] <= row["delivered"])
            )),
            "gap": row["acknowledged"] < floor,
        })
    return own, foreign


def _pull(pull: dict[str, Any]) -> dict[str, Any]:
    facts, activity = pull["facts"], pull.get("activity")
    doc: dict[str, Any] = {
        "number": pull["number"], "member": pull["member"], "observed_at": pull["observed_at"],
        "error": pull["error"],
        "facts": None if facts is None else {
            **{name: facts.get(name) for name in FACTS},
            "reviews": [{name: row.get(name) for name in REVIEW} for row in facts.get("reviews", ())],
        },
        "causes": None if activity is None else {
            name: activity[name] for name in ("candidate", "conflict")
        },
    }
    if pull.get("reconcile_pending") is True:
        doc["reconcile_pending"] = True
    return doc


def audit(
    state: dict[str, Any], identity: RepositoryIdentity, consumer: str, *, now: int,
    number: int | None = None, reviewer: str | None = None, max_age_seconds: int = 1800,
    activity: bool = False,
) -> dict[str, Any]:
    """Describe what the cache holds and concludes; never acquire, register or claim."""
    if number is not None:
        _integer(number, 1)
    _integer(max_age_seconds, 1, 86400)
    if reviewer is not None and (number is None or not activity):
        raise ValueError("reviewer audit requires a pull number and selected activity storage")
    global_floor = state["events"][0]["sequence"] - 1 if state["events"] else state["next_sequence"] - 1
    repository = next((row for row in state["repositories"]
                       if RepositoryIdentity.parse(row["identity"]).key == identity.key), None)
    target_floor = (
        int(repository["inventory"].get("history_floor") or 0)
        if repository is not None else 0
    )
    floor = max(global_floor, target_floor)
    own, foreign = _registrations(state, identity.key, consumer, now, floor)
    pulls = repository["pulls"] if repository is not None else []
    result: dict[str, Any] = {
        "protocol": PROTOCOL, "identity": identity.document(), "consumer": consumer, "now": now,
        "event_cursor": state["next_sequence"] - 1, "retention_floor": floor,
        "inventory": repository["inventory"] if repository is not None else {"outcome": "unknown"},
        "members": sum(1 for pull in pulls if pull["member"]),
        "registrations": own, "foreign_registrations": foreign, "pull": None,
    }
    if number is None:
        return result
    selected = next((pull for pull in pulls if pull["number"] == number), None)
    if selected is None:
        pending_reconciliations = (
            repository.get("pending_reconciliations", ()) if repository is not None else ()
        )
        deselected_reconciliations = (
            repository.get("deselected_reconciliations", ()) if repository is not None else ()
        )
        terminal_reconciliations = (
            repository.get("terminal_reconciliations", ()) if repository is not None else ()
        )
        deselected = next(
            (item for item in deselected_reconciliations if item["number"] == number),
            None,
        )
        terminal = next(
            (item for item in terminal_reconciliations if item["number"] == number),
            None,
        )
        if number in pending_reconciliations:
            result["pull"] = {
                "number": number,
                "outcome": "reconcile_pending",
                "member": False,
                "reconcile_pending": True,
            }
        elif terminal is not None:
            result["pull"] = {
                "number": number,
                "outcome": "terminal",
                "member": False,
                "observed_at": terminal["observed_at"],
                "error": "",
                "facts": {
                    "pr_state": terminal["pr_state"],
                    "merged": terminal["merged"],
                    "head_sha": terminal["head_sha"],
                    "base_sha": terminal["base_sha"],
                },
            }
        elif deselected is not None:
            result["pull"] = {
                "number": number,
                "outcome": "deselected",
                "member": False,
                "observed_at": deselected["observed_at"],
                "error": "",
                "facts": {
                    "pr_state": "open",
                    "merged": False,
                    "head_sha": deselected["head_sha"],
                    "base_sha": deselected["base_sha"],
                },
            }
        else:
            result["pull"] = {"number": number, "outcome": "not_observed"}
    else:
        result["pull"] = {
            "outcome": "observed", **_pull(selected), "perspectives": {
                "author": author_action(selected, now=now, max_age_seconds=max_age_seconds),
            },
        }
    if reviewer is not None:
        from .repository_reviewer import projection
        projected, actions = projection(
            state, identity, consumer, reviewer=reviewer, now=now, max_age_seconds=max_age_seconds,
        )
        result["reviewer"] = {
            "reviewer": reviewer, "cursor": projected["cursor"],
            "next_actions": [row for row in actions if row["pr"] == number],
            "unavailable": [row for row in projected["unavailable"] if row["pr"] == number],
        }
    if len(json.dumps(result, allow_nan=False).encode()) > RESPONSE_BYTES - 8192:
        raise ValueError("repository audit exceeds its budget")
    return result
