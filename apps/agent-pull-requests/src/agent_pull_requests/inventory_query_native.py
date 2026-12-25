"""Optional compact inventory codec over the existing native process owner."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import json
import math
import time
from typing import TYPE_CHECKING

from agent_procutil.owned_budget import OwnedExecutionBudget

from .filtered_state import Checkpoint, Document
from .read_allowance import prove_native_deferral
from .repository_native import RepositoryNativeUnavailable, RepositoryNativeUnsupported, _invoke
from .snapshot_batch_state import _instant
from .watch_replay_store import json_object

if TYPE_CHECKING:
    from .watch_observer import NativeObservationBinding

PROTOCOL = "agent-worktrees.pr-inventory-query/v1"
PROFILE = "compact-v1"
PREFIX_REFUSAL_PROTOCOL = "agent-worktrees.pr-inventory-query-refusal/v1"
MINIMUM_QUERY_SECONDS = 10


def qualify(value: object) -> None:
    """Require the executing provider's fixed query and caller-owned persistence."""
    if not isinstance(value, dict) or any(value.get(name) != expected for name, expected in {
        "protocol": PROTOCOL, "option": "--query-profile", "profiles": [PROFILE],
        "providers": ["github"], "api_bases": ["https://api.github.com"],
        "endpoint": "https://api.github.com/graphql",
        "source_config_api_bases": ["https://github.com", "https://api.github.com"],
        "credential": "observe/per-request", "effects": "query-only", "rest_default": "unchanged",
    }.items()) or (
        any(value.get(name) is not True for name in (
            "caller_backoff_persistence_required", "requires_binary_qualification",
        ))
        or any(type(value.get(name)) is not int or value[name] != expected for name, expected in {
            "maximum_page_size": 50, "max_pages": 20, "max_pulls": 1000, "max_seconds": 60,
            "max_query_nodes": 64, "expected_query_cost": 1, "capture_bytes": 1_048_576,
        }.items())
    ):
        raise RepositoryNativeUnsupported("selected native compact inventory unsupported")


def _integer(value: object, maximum: int) -> bool:
    return type(value) is int and 0 <= value <= maximum


def decode(
    raw: str, binding: NativeObservationBinding,
) -> tuple[Document, Document | None, bool]:
    """Retain membership separately from trustworthy query-settlement evidence."""
    if len(raw.encode()) > 1_048_576:
        raise ValueError("compact inventory exceeds its capture bound")
    value = json_object(raw.encode())
    identity = binding.repository_identity
    assert identity is not None
    if set(value) != {
        "schema", "version", "profile", "provider", "api_base", "endpoint", "repo",
        "outcome", "numbers", "pages", "error", "total_count", "max_pages", "max_pulls",
        "page_size", "quota", "backoff", "credential_acquisitions", "query_attempts",
        "validated_primary_points",
    } | ({"read_deferral"} if binding.read_allowance is not None and "read_deferral" in value else set()) or (
        value["schema"] != "agent-worktrees.pr-inventory-query"
        or type(value["version"]) is not int or value["version"] != 1
        or (value["profile"], value["provider"], value["api_base"], value["repo"], value["endpoint"]) != (
            PROFILE, identity.provider, "https://api.github.com", identity.repo,
            "https://api.github.com/graphql",
        )
        or any(type(value[name]) is not int or value[name] != limit for name, limit in (
            ("max_pages", 4), ("max_pulls", 200), ("page_size", 50),
        ))
        or any(not _integer(value[name], 4) for name in (
            "pages", "query_attempts", "credential_acquisitions", "validated_primary_points",
        ))
        or not value["pages"] <= value["validated_primary_points"] <= value["query_attempts"]
        or not value["pages"] <= value["credential_acquisitions"] <= value["query_attempts"]
        or value["outcome"] not in ("complete", "partial", "unavailable")
        or not isinstance(value["error"], str) or len(value["error"]) > 128
        or any(ord(char) < 32 for char in value["error"])
        or not isinstance(value["numbers"], list) or len(value["numbers"]) > 200
        or any(not _integer(number, 2_147_483_647) or number == 0 for number in value["numbers"])
        or len(set(value["numbers"])) != len(value["numbers"])
        or len(value["numbers"]) > value["pages"] * 50
        or (value["pages"] == 0) != (value["total_count"] is None)
        or value["total_count"] is not None and (
            not _integer(value["total_count"], 2_147_483_647)
            or value["total_count"] < len(value["numbers"])
        )
        or value["outcome"] == "unavailable" and (value["pages"] or value["numbers"])
        or value["outcome"] == "partial" and not value["pages"]
        or value["outcome"] == "complete" and (
            value["pages"] < 1 or value["error"] or value["total_count"] != len(value["numbers"])
        )
        or value["outcome"] != "complete" and not value["error"]
    ):
        raise ValueError("invalid native compact inventory envelope")
    quota, backoff = value["quota"], value["backoff"]
    reset: float | None = None
    if (quota is None) != (value["validated_primary_points"] == 0):
        raise ValueError("compact inventory quota differs from validated points")
    if quota is not None:
        if not isinstance(quota, dict) or set(quota) != {"cost", "remaining", "reset_at"} or (
            type(quota["cost"]) is not int or quota["cost"] != 1
            or not _integer(quota["remaining"], 2**31 - 1)
            or not isinstance(quota["reset_at"], str) or len(quota["reset_at"]) > 64
        ):
            raise ValueError("invalid compact inventory quota")
        instant = datetime.fromisoformat(quota["reset_at"].replace("Z", "+00:00"))
        if instant.tzinfo is None or not _instant(instant.timestamp()):
            raise ValueError("invalid compact inventory quota reset")
        reset = instant.timestamp()
    if backoff is not None and (
        not isinstance(backoff, dict) or set(backoff) != {"resource", "not_before", "reason"}
        or backoff["resource"] not in ("graphql-primary", "shared-secondary")
        or not _instant(backoff["not_before"])
        or not isinstance(backoff["reason"], str) or not 1 <= len(backoff["reason"]) <= 128
        or any(ord(char) < 32 for char in backoff["reason"])
    ):
        raise ValueError("invalid compact inventory backoff")
    if quota is not None and quota["remaining"] == 0 and (
        backoff is None or backoff["resource"] != "graphql-primary"
        or backoff["not_before"] < reset
    ):
        raise ValueError("exhausted inventory quota lacks durable backoff evidence")
    refused = value["error"] == "owner-prelaunch-refused"
    if refused and (
        value["outcome"] != "unavailable" or quota is not None or backoff is not None
        or any(value[name] != 0 for name in (
            "query_attempts", "credential_acquisitions", "validated_primary_points",
        ))
    ):
        raise ValueError("inventory refusal contradicts a started query")
    no_query = value["error"] == "no-query-launched"
    if no_query and (
        value["outcome"] != "unavailable" or quota is not None or backoff is not None
        or value["query_attempts"] != 1 or value["validated_primary_points"] != 0
    ):
        raise ValueError("native no-query evidence contradicts the inventory result")
    deferred = value["error"] == "local-admission-deferred"
    if deferred or "read_deferral" in value:
        if not deferred or value["pages"] != value["validated_primary_points"]:
            raise ValueError("local admission refusal contradicts the inventory result")
        prove_native_deferral(
            value.get("read_deferral"), attempts=value["query_attempts"],
            credential_attempts=value["credential_acquisitions"], completed=value["pages"],
            quota=quota, backoff=backoff,
        )
    resolved = deferred or refused or no_query or backoff is not None or (
        value["error"] in ("", "page-limit", "pull-limit") and quota is not None
        and value["pages"] == value["query_attempts"] == value["validated_primary_points"]
    )
    return value, backoff, resolved


def acquire(
    binding: NativeObservationBinding, *, checkpoint: Checkpoint, deadline: float,
    on_admitted: Callable[[float], None],
) -> tuple[Document, Document | None, bool]:
    """Do not publish new syntax or durable admission without enough execution time."""
    budget = OwnedExecutionBudget(deadline - 1, 2)
    remaining = min(60, math.floor(budget.execution_deadline - time.monotonic()))
    if remaining < MINIMUM_QUERY_SECONDS:
        raise RepositoryNativeUnavailable(qualified=True)
    if binding.inventory_query != PROTOCOL:
        raise ValueError("compact inventory is not selected")
    prefix = list(binding.prefix or (binding.command,))
    result = _invoke([
        *prefix, "pr-watch", "inventory", binding.repo,
        "--config", str(binding.inventory_config),
        "--credential-command", json.dumps(binding.credential_command),
        *(["--read-admission"] if binding.read_allowance is not None else []),
        "--query-profile", PROFILE, "--page-size", "50",
        "--max-pages", "4", "--max-pulls", "200", "--seconds", str(remaining), "--json",
    ], timeout=remaining, checkpoint=checkpoint, qualified=True, budget=budget,
        on_admitted=lambda: on_admitted(budget.execution_deadline - MINIMUM_QUERY_SECONDS))
    if result.returncode:
        raise RepositoryNativeUnavailable(qualified=True)
    return decode(result.stdout, binding)
