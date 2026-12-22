"""Optional PR-watch composition contract; only nonsecret identities cross owners."""

from __future__ import annotations

import math
import re
from typing import Any

PROTOCOL = "delegated_run_waiters/v1"
NOTIFICATIONS = "acknowledged_notifications/v1"
CALLBACK_COMMAND = "_delegated-waiter-callback"
LEGACY_TRANSITIONS = frozenset({
    "merged", "closed", "review_changed", "mergeable_changed", "checks_changed",
})
NATIVE_ONLY_TRANSITIONS = frozenset({"threads_changed", "policies_changed"})
TRANSITIONS = LEGACY_TRANSITIONS | NATIVE_ONLY_TRANSITIONS
DEFAULT_TIMEOUT = 259200.0
MAX_TIMEOUT = 2147483.0
RECOVERY_GRACE = 120.0


def positive_timeout(value: object) -> float:
    if (
        not isinstance(value, (int, float)) or type(value) not in (int, float)
        or not 0 < value <= MAX_TIMEOUT
        or not math.isfinite(value)
    ):
        raise ValueError("PR-watch timeout must be finite, positive and at most 2147483 seconds")
    return float(value)


def validate_pr_repo(value: object) -> bool:
    if not isinstance(value, str) or not 0 < len(value) <= 256 or value.count("/") != 1:
        return False
    left, right = value.split("/")
    return bool(
        re.fullmatch(r"[\w.-]+(?: [\w.-]+)*", left)
        and re.fullmatch(r"[\w.-]+", right)
        and left not in (".", "..") and right not in (".", "..")
        and ".." not in left and ".." not in right
    )


def validate_delegation(value: object, *, armed: bool = False) -> dict[str, Any]:
    fields = {"coordinator_id", "preparation_id", "subscriber_id", "repo", "number",
              "timeout", "until", "shared"}
    if isinstance(value, dict) and "installation" in value:
        from .delegated_waiter_context import validate_installation
        validate_installation(value["installation"])
        fields.add("installation")
    if isinstance(value, dict) and "replay" in value:
        fields.add("replay")
    if not isinstance(value, dict) or set(value) != fields | ({"registration_id"} if armed else set()):
        raise ValueError("invalid delegated waiter identity")
    for field in ("coordinator_id", "preparation_id", "subscriber_id"):
        if not isinstance(value[field], str) or not re.fullmatch(r"[a-zA-Z0-9:_-]{1,200}", value[field]):
            raise ValueError("invalid delegated waiter identity")
    if "replay" in value:
        if not isinstance(value["repo"], str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", value["repo"]):
            raise ValueError("invalid PR repository for service replay")
    elif not validate_pr_repo(value["repo"]):
        raise ValueError("invalid PR repository")
    if type(value["number"]) is not int or not 0 < value["number"] < 2**31:
        raise ValueError("invalid PR number")
    positive_timeout(value["timeout"])
    if "replay" in value:
        from .delegated_replay_contract import validate_replay
        validate_replay(value["replay"], repo=value["repo"], timeout=value["timeout"])
        if "installation" in value or value["shared"] is not False:
            raise ValueError("service replay cannot use a local callback installation")
    if (
        not isinstance(value["until"], list) or not value["until"]
        or any(not isinstance(t, str) or t not in TRANSITIONS for t in value["until"])
        or type(value["shared"]) is not bool
    ):
        raise ValueError("invalid delegated waiter options")
    if "replay" in value:
        if any(t not in LEGACY_TRANSITIONS for t in value["until"]):
            raise ValueError("service replay only supports legacy PR transitions")
        if len(set(value["until"])) != len(value["until"]):
            raise ValueError("duplicate replay transitions")
    if armed and (
        not isinstance(value["registration_id"], str)
        or not value["registration_id"] or len(value["registration_id"]) > 200
    ):
        raise ValueError("invalid watch registration")
    return dict(value)


def validate_retained_delegation(value: object, *, armed: bool = False) -> dict[str, Any]:
    """Expand native storage readers without enabling the callback wire variant."""
    if isinstance(value, dict) and ("feed" in value or "protocol" in value):
        from .repository_feed_waiter_contract import validate_feed_delegation
        return validate_feed_delegation(value, armed=armed)
    return validate_delegation(value, armed=armed)


def validate_event(value: object, delegation: dict[str, Any]) -> dict[str, Any]:
    required = {"event_id", "registration_id", "notification_protocol", "repo",
                "number", "subscriber_id", "transitions", "timed_out"}
    snapshot = {"pr_state", "merged", "review_decision", "mergeable", "checks_state"}
    if not isinstance(value, dict) or set(value) not in (required, required | snapshot):
        raise ValueError("invalid watch callback")
    if (
        value["notification_protocol"] != NOTIFICATIONS
        or any(value[f] != delegation[f] for f in ("repo", "number", "subscriber_id"))
        or type(value["number"]) is not int
        or any(not isinstance(value[f], str) or not value[f] or len(value[f]) > 200
               for f in ("event_id", "registration_id"))
        or type(value["timed_out"]) is not bool
        or not isinstance(value["transitions"], list)
        or any(not isinstance(t, str) or t not in TRANSITIONS for t in value["transitions"])
        or any(t not in delegation["until"] for t in value["transitions"])
        or (value["timed_out"] and value["transitions"])
        or (not value["timed_out"] and not value["transitions"])
        or (value["transitions"] and not snapshot.issubset(value))
        or any(f in value and not isinstance(value[f], str)
               for f in snapshot - {"merged"})
        or ("merged" in value and type(value["merged"]) is not bool)
    ):
        raise ValueError("invalid watch callback")
    return dict(value)
