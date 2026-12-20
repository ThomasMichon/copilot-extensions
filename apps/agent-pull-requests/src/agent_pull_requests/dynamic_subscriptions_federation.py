"""Shared wire contract and strict validators for federated dynamic subscriptions.

Used by both the upstream ``HttpMasterServer`` (``/v1/subscriptions/*``) and
downstream ``MasterClient`` / ``standalone_subscriptions`` callers so local
instances push ``temp``, ``pr`` (Author/Reviewer lifetime), and ``repo``
(whole-repo ``pr_filters`` filter-intent) subscriptions upstream when
federated and run identically standalone when not.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .dynamic_subscriptions import (
    DEFAULT_PR_MAX_STALENESS_SECONDS,
    DEFAULT_REPO_TTL_SECONDS,
    DEFAULT_TEMP_IDLE_TTL_SECONDS,
    MAX_IDLE_TTL_SECONDS,
    MAX_REPO_TTL_SECONDS,
    MAX_STALENESS_SECONDS,
    MIN_IDLE_TTL_SECONDS,
    MIN_REPO_TTL_SECONDS,
    MIN_STALENESS_SECONDS,
    _normalize_api_base,
    _validate_bound,
    _validate_filter_intent,
    _validate_repo,
    _validate_scope,
)
from .dynamic_subscriptions import SCHEMA as _SCHEMA
from .repo_config import normalize_perspective, normalize_protocol

DYNAMIC_SUBSCRIPTIONS_PROTOCOL: str = _SCHEMA
DYNAMIC_SUBSCRIPTIONS_OPERATIONS = frozenset({"ensure", "retire", "list", "observe"})
MAX_SUBSCRIBER_ID_LEN = 128
MAX_SUBSCRIPTION_ID_LEN = 128
DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 200
MAX_LIST_PAGE_BYTES = 524_288

_ENSURE_REQUIRED = frozenset({"scope", "repo", "protocol"})
_ENSURE_OPTIONAL = frozenset({
    "perspective",
    "number",
    "api_base",
    "subscriber_id",
    "filter_intent",
    "idle_ttl_seconds",
    "max_staleness_seconds",
    "ttl_seconds",
})
_RETIRE_ALLOWED = frozenset({
    "subscription_id",
    "repo",
    "number",
    "protocol",
    "api_base",
    "perspective",
})
_LIST_ALLOWED = frozenset({
    "subscription_id",
    "scope",
    "perspective",
    "repo",
    "protocol",
    "api_base",
    "include_retired",
    "include_targets",
    "limit",
    "offset",
})


def capability_advertisement() -> dict[str, Any]:
    """Return the capability advertisement embedded in ``GET /v1/repositories``."""
    return {
        "protocol": DYNAMIC_SUBSCRIPTIONS_PROTOCOL,
        "operations": sorted(DYNAMIC_SUBSCRIPTIONS_OPERATIONS),
        "scopes": ["temp", "pr", "repo"],
    }


def supports_advertisement(raw: object) -> bool:
    """Return True iff a ``/v1/repositories`` payload advertises this dynamic-subscriptions contract."""
    if not isinstance(raw, Mapping):
        return False
    ops = raw.get("operations")
    return (
        raw.get("protocol") == DYNAMIC_SUBSCRIPTIONS_PROTOCOL
        and isinstance(ops, list)
        and all(isinstance(op, str) for op in ops)
        and DYNAMIC_SUBSCRIPTIONS_OPERATIONS <= set(ops)
    )


def _validate_api_base_field(raw: object) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("api_base must be a string")
    return _normalize_api_base(raw)


def _validate_identifier(raw: object, *, label: str, max_len: int, allow_empty: bool) -> str:
    if raw is None:
        if allow_empty:
            return ""
        raise ValueError(f"{label} is required")
    if not isinstance(raw, str):
        raise ValueError(f"{label} must be a string")
    stripped = raw.strip()
    if not stripped:
        if allow_empty:
            return ""
        raise ValueError(f"{label} must be non-empty")
    if len(stripped) > max_len or not stripped.isascii() or not stripped.isprintable():
        raise ValueError(f"invalid {label}")
    return stripped


def validate_ensure_request(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize a ``POST /v1/subscriptions/ensure`` request body."""
    if not isinstance(payload, Mapping):
        raise ValueError("ensure request must be a JSON object")
    keys = set(payload.keys())
    missing = _ENSURE_REQUIRED - keys
    if missing:
        raise ValueError(f"missing required ensure fields: {sorted(missing)}")
    extra = keys - _ENSURE_REQUIRED - _ENSURE_OPTIONAL
    if extra:
        raise ValueError(f"unknown ensure fields: {sorted(extra)}")

    scope = _validate_scope(payload["scope"])
    protocol = normalize_protocol(payload["protocol"])
    if protocol is None:
        raise ValueError(f"unsupported protocol: {payload['protocol']!r}")
    repo = _validate_repo(payload["repo"], protocol=protocol)

    raw_persp = payload.get("perspective", "author")
    perspective = normalize_perspective(raw_persp)
    if perspective is None:
        raise ValueError(f"unsupported perspective: {raw_persp!r}")

    number = payload.get("number")
    if number is not None and (type(number) is not int or number <= 0):
        raise ValueError("number must be a positive integer")
    if scope == "pr" and number is None:
        raise ValueError("pr-scoped subscription requires a positive PR number")
    if scope == "repo" and number is not None:
        raise ValueError("repo-scoped subscription cannot specify a PR number")

    api_base = _validate_api_base_field(payload.get("api_base", ""))
    subscriber_id = _validate_identifier(
        payload.get("subscriber_id", ""),
        label="subscriber_id",
        max_len=MAX_SUBSCRIBER_ID_LEN,
        allow_empty=True,
    )
    raw_filter = payload.get("filter_intent")
    clean_filter, _ = _validate_filter_intent(raw_filter)
    if scope != "repo" and clean_filter:
        raise ValueError("filter_intent is only supported on repo-scoped subscriptions")

    idle_ttl = _validate_bound(
        payload.get("idle_ttl_seconds", DEFAULT_TEMP_IDLE_TTL_SECONDS),
        label="idle_ttl_seconds",
        minimum=MIN_IDLE_TTL_SECONDS,
        maximum=MAX_IDLE_TTL_SECONDS,
    )
    max_stale = _validate_bound(
        payload.get("max_staleness_seconds", DEFAULT_PR_MAX_STALENESS_SECONDS),
        label="max_staleness_seconds",
        minimum=MIN_STALENESS_SECONDS,
        maximum=MAX_STALENESS_SECONDS,
    )
    ttl = _validate_bound(
        payload.get("ttl_seconds", DEFAULT_REPO_TTL_SECONDS),
        label="ttl_seconds",
        minimum=MIN_REPO_TTL_SECONDS,
        maximum=MAX_REPO_TTL_SECONDS,
    )

    out: dict[str, Any] = {
        "scope": scope,
        "repo": repo,
        "protocol": protocol,
        "perspective": perspective,
        "number": number,
        "api_base": api_base,
        "subscriber_id": subscriber_id,
        "idle_ttl_seconds": idle_ttl,
        "max_staleness_seconds": max_stale,
        "ttl_seconds": ttl,
    }
    if clean_filter:
        out["filter_intent"] = clean_filter
    return out


def validate_retire_request(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize a ``POST /v1/subscriptions/retire`` request body."""
    if not isinstance(payload, Mapping):
        raise ValueError("retire request must be a JSON object")
    extra = set(payload.keys()) - _RETIRE_ALLOWED
    if extra:
        raise ValueError(f"unknown retire fields: {sorted(extra)}")

    raw_sub_id = payload.get("subscription_id")
    if raw_sub_id is not None:
        sub_id = _validate_identifier(
            raw_sub_id,
            label="subscription_id",
            max_len=MAX_SUBSCRIPTION_ID_LEN,
            allow_empty=False,
        )
        if any(payload.get(k) is not None for k in ("repo", "number", "protocol", "api_base", "perspective")):
            raise ValueError("retire by subscription_id cannot be combined with repo/number selectors")
        return {"subscription_id": sub_id}

    proto: str | None = None
    if payload.get("protocol") is not None:
        proto = normalize_protocol(payload["protocol"])
        if proto is None:
            raise ValueError(f"unsupported protocol: {payload['protocol']!r}")
    repo = _validate_repo(
        payload.get("repo"), protocol=proto, allow_ado_spaces=(proto is None),
    )
    number = payload.get("number")
    if type(number) is not int or number <= 0:
        raise ValueError("retire requires subscription_id or (repo, positive integer number)")

    out: dict[str, Any] = {"repo": repo, "number": number}
    if proto is not None:
        out["protocol"] = proto
    if payload.get("api_base") is not None:
        out["api_base"] = _validate_api_base_field(payload["api_base"])
    if payload.get("perspective") is not None:
        persp = normalize_perspective(payload["perspective"])
        if persp is None:
            raise ValueError(f"unsupported perspective: {payload['perspective']!r}")
        out["perspective"] = persp
    return out


def validate_list_request(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize a ``POST /v1/subscriptions/list`` request body."""
    if payload is None:
        return {
            "include_retired": False,
            "include_targets": True,
            "limit": DEFAULT_LIST_LIMIT,
            "offset": 0,
        }
    if not isinstance(payload, Mapping):
        raise ValueError("list request must be a JSON object")
    extra = set(payload.keys()) - _LIST_ALLOWED
    if extra:
        raise ValueError(f"unknown list fields: {sorted(extra)}")

    out: dict[str, Any] = {}
    if payload.get("subscription_id") is not None:
        out["subscription_id"] = _validate_identifier(
            payload["subscription_id"],
            label="subscription_id",
            max_len=MAX_SUBSCRIPTION_ID_LEN,
            allow_empty=False,
        )
    if payload.get("scope") is not None:
        out["scope"] = _validate_scope(payload["scope"])
    if payload.get("perspective") is not None:
        persp = normalize_perspective(payload["perspective"])
        if persp is None:
            raise ValueError(f"unsupported perspective: {payload['perspective']!r}")
        out["perspective"] = persp
    proto: str | None = None
    if payload.get("protocol") is not None:
        proto = normalize_protocol(payload["protocol"])
        if proto is None:
            raise ValueError(f"unsupported protocol: {payload['protocol']!r}")
        out["protocol"] = proto
    if payload.get("repo") is not None:
        out["repo"] = _validate_repo(
            payload["repo"], protocol=proto, allow_ado_spaces=(proto is None),
        )
    if payload.get("api_base") is not None:
        out["api_base"] = _validate_api_base_field(payload["api_base"])
    inc = payload.get("include_retired", False)
    if type(inc) is not bool:
        raise ValueError("include_retired must be a boolean")
    out["include_retired"] = inc
    inc_targets = payload.get("include_targets", True)
    if type(inc_targets) is not bool:
        raise ValueError("include_targets must be a boolean")
    out["include_targets"] = inc_targets
    limit = payload.get("limit", DEFAULT_LIST_LIMIT)
    if type(limit) is not int or not 1 <= limit <= MAX_LIST_LIMIT:
        raise ValueError(f"limit must be an integer between 1 and {MAX_LIST_LIMIT}")
    out["limit"] = limit
    offset = payload.get("offset", 0)
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    out["offset"] = offset
    return out


_OBSERVE_REQUIRED = frozenset({"repo", "number", "protocol", "snapshot"})
_OBSERVE_OPTIONAL = frozenset({"api_base"})
_SNAPSHOT_ALLOWED = frozenset({
    "pr_state",
    "merged",
    "head_sha",
    "mergeable",
    "review_decision",
    "checks_state",
    "updated_at",
    "provider",
})


def validate_observe_request(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize a ``POST /v1/subscriptions/observe`` request body."""
    if not isinstance(payload, Mapping):
        raise ValueError("observe request must be a JSON object")
    keys = set(payload.keys())
    missing = _OBSERVE_REQUIRED - keys
    if missing:
        raise ValueError(f"missing required observe fields: {sorted(missing)}")
    extra = keys - _OBSERVE_REQUIRED - _OBSERVE_OPTIONAL
    if extra:
        raise ValueError(f"unknown observe fields: {sorted(extra)}")
    protocol = normalize_protocol(payload["protocol"])
    if protocol is None:
        raise ValueError(f"unsupported protocol: {payload['protocol']!r}")
    repo = _validate_repo(payload["repo"], protocol=protocol)
    number = payload["number"]
    if type(number) is not int or number <= 0:
        raise ValueError("number must be a positive integer")
    api_base = _validate_api_base_field(payload.get("api_base", ""))
    raw_snap = payload["snapshot"]
    if not isinstance(raw_snap, Mapping):
        raise ValueError("snapshot must be a JSON object")
    snap_extra = set(raw_snap.keys()) - _SNAPSHOT_ALLOWED
    if snap_extra:
        raise ValueError(f"unknown snapshot fields: {sorted(snap_extra)}")
    pr_state = str(raw_snap.get("pr_state") or "open")
    if pr_state not in {"open", "closed"}:
        raise ValueError(f"invalid pr_state: {pr_state!r}")
    merged = raw_snap.get("merged", False)
    if type(merged) is not bool:
        raise ValueError("snapshot.merged must be a boolean")
    clean_snap: dict[str, Any] = {
        "pr_state": pr_state,
        "merged": merged,
        "head_sha": str(raw_snap.get("head_sha") or ""),
        "mergeable": str(raw_snap.get("mergeable") or ""),
        "review_decision": str(raw_snap.get("review_decision") or ""),
        "checks_state": str(raw_snap.get("checks_state") or ""),
        "updated_at": str(raw_snap.get("updated_at") or ""),
        "provider": str(raw_snap.get("provider") or protocol),
    }
    return {
        "repo": repo,
        "number": number,
        "protocol": protocol,
        "api_base": api_base,
        "snapshot": clean_snap,
    }
