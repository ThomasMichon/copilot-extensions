"""Optional native batch codec, using the existing attributed process owner."""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from agent_procutil.owned_budget import OwnedExecutionBudget

from .filtered_state import Checkpoint, Document
from .native_command import NativeCommandNotStarted
from .read_allowance import Deferral, prove_native_deferral
from .repository_native import RepositoryNativeUnavailable, RepositoryNativeUnsupported, _invoke
from .repository_projection import validate_identity
from .snapshot_batch_state import PROTOCOL, _instant
from .watch_contract import PRSnapshot
from .watch_provider import decode_snapshot
from .watch_replay_store import json_object


class BatchAdmissionDeferred(ValueError):
    """A settled batch with unfinished members and independently valid snapshots."""

    def __init__(
        self, denial: Deferral, snapshots: dict[int, PRSnapshot | None], deferred_numbers: set[int],
    ) -> None:
        super().__init__(denial.reason)
        self.denial, self.snapshots = denial, snapshots
        self.deferred_numbers = deferred_numbers

if TYPE_CHECKING:
    from .watch_observer import NativeObservationBinding

CHECK_IDENTITY = "commit-check-suites-latest/v1"
PREFIX_REFUSAL_PROTOCOL = "agent-worktrees.pr-snapshot-batch-refusal/v1"
# A query admitted with less time than this cannot settle, leaving an unresolved fence.
MINIMUM_QUERY_SECONDS = 25
_NATIVE_RESULT_MARGIN = 2
_LOG = logging.getLogger(__name__)
_UNRESOLVED_REASONS = frozenset({
    "credential-or-transport-unavailable", "invalid-provider-evidence",
    "operation-budget-exhausted", "provider-unavailable",
})


@dataclass(frozen=True)
class _UnresolvedResult:
    reason: str
    attempts: int
    credential_acquisitions: int
    validated_primary_points: int


def qualify(value: object) -> None:
    if not isinstance(value, dict) or any(value.get(name) != expected for name, expected in {
        "protocol": PROTOCOL, "command": ["pr-watch", "snapshot-batch"], "providers": ["github"],
        "api_bases": ["https://api.github.com"], "credential": "observe/per-request",
        "source_config_api_bases": ["https://github.com", "https://api.github.com"],
        "check_identity": CHECK_IDENTITY,
        "effects": "query-only", "scalar_default": "unchanged",
    }.items()) or (
        any(value.get(name) is not True for name in (
            "caller_backoff_persistence_required", "requires_binary_qualification",
        ))
        or any(type(value.get(name)) is not int or value[name] != expected for name, expected in {
            "max_members": 10, "page_size": 100, "max_query_nodes": 8192,
            "expected_query_cost": 1, "max_requests": 64, "capture_bytes": 1_048_576,
        }.items())
    ):
        raise RepositoryNativeUnsupported("selected native snapshot batches unsupported")


def _integer(value: object, maximum: int) -> bool:
    return type(value) is int and 0 <= value <= maximum


def _text(value: object, maximum: int = 128) -> bool:
    return isinstance(value, str) and len(value) <= maximum and all(ord(c) >= 32 for c in value)


def _decode_detail(
    raw: str, binding: NativeObservationBinding, numbers: tuple[int, ...],
) -> tuple[
    dict[int, PRSnapshot | None], Document | None, bool, bool,
    BatchAdmissionDeferred | None, _UnresolvedResult | None,
]:
    if len(raw.encode()) > 1_048_576:
        raise ValueError("native batch exceeds its capture bound")
    value = json_object(raw.encode())
    identity = binding.repository_identity
    assert identity is not None
    if set(value) != {
        "schema", "version", "provider", "api_base", "endpoint", "repo", "results", "quota",
        "backoff", "credential_acquisitions", "query_attempts", "validated_primary_points", "stop_reason",
    } | ({"read_deferral"} if binding.read_allowance is not None and "read_deferral" in value else set()) or (
        value["schema"] != "agent-worktrees.pr-snapshot-batch"
        or type(value["version"]) is not int or value["version"] != 1
        or (value["provider"], value["api_base"], value["repo"], value["endpoint"]) != (
            identity.provider, "https://api.github.com", identity.repo, "https://api.github.com/graphql",
        )
        or not _text(value["stop_reason"])
        or any(not _integer(value[name], 64) for name in (
            "credential_acquisitions", "query_attempts", "validated_primary_points",
        ))
        or value["validated_primary_points"] > value["query_attempts"]
        or value["credential_acquisitions"] > value["query_attempts"]
    ):
        raise ValueError("invalid native batch envelope")
    quota = value["quota"]
    if quota is not None:
        if not isinstance(quota, dict) or set(quota) != {"cost", "remaining", "reset_at"} or (
            type(quota["cost"]) is not int or quota["cost"] != 1
            or not _integer(quota["remaining"], 2**31 - 1) or not _text(quota["reset_at"], 64)
        ):
            raise ValueError("invalid native batch quota")
        instant = datetime.fromisoformat(quota["reset_at"].replace("Z", "+00:00"))
        if instant.tzinfo is None or not _instant(instant.timestamp()):
            raise ValueError("invalid native batch quota reset")
    backoff = value["backoff"]
    if backoff is not None and (
        not isinstance(backoff, dict) or set(backoff) != {"resource", "not_before", "reason"}
        or backoff["resource"] not in ("graphql-primary", "shared-secondary")
        or not _instant(backoff["not_before"]) or not _text(backoff["reason"])
        or not backoff["reason"]
    ):
        raise ValueError("invalid native batch backoff")
    if quota is not None and quota["remaining"] == 0 and (
        backoff is None or backoff["resource"] != "graphql-primary"
        or backoff["not_before"] < instant.timestamp()
    ):
        raise ValueError("exhausted query quota lacks durable backoff evidence")
    rows = value["results"]
    if not isinstance(rows, list) or len(rows) != len(numbers):
        raise ValueError("native batch omitted requested members")
    result: dict[int, PRSnapshot | None] = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"pr", "outcome", "reason", "snapshot"} or (
            type(row["pr"]) is not int or row["pr"] not in numbers or row["pr"] in result
            or row["outcome"] not in ("complete", "unavailable") or not _text(row["reason"])
            or (row["outcome"] == "complete") != (row["reason"] == "")
            or row["outcome"] == "unavailable" and row["snapshot"] is not None
        ):
            raise ValueError("invalid native batch member")
        snapshot = None
        if row["outcome"] == "complete":
            snapshot = decode_snapshot(row["snapshot"], binding.repo, row["pr"])
            native = validate_identity(snapshot, identity, row["pr"])
            if native.get("reviews_complete") is not True or native.get("checks_complete") is not True:
                raise ValueError("native batch member lacks complete collections")
        result[row["pr"]] = snapshot
    prefix_refused = value["stop_reason"] == "owner-prelaunch-refused"
    if prefix_refused and (
        quota is not None or backoff is not None
        or any(value[name] != 0 for name in (
            "credential_acquisitions", "query_attempts", "validated_primary_points",
        ))
        or any(snapshot is not None for snapshot in result.values())
    ):
        raise ValueError("prefix refusal contradicts a started query")
    no_query = value["stop_reason"] == "no-query-launched"
    if no_query and (
        quota is not None or backoff is not None or "read_deferral" in value
        or value["query_attempts"] != 1 or value["credential_acquisitions"] not in (0, 1)
        or value["validated_primary_points"] != 0
        or any(snapshot is not None for snapshot in result.values())
    ):
        raise ValueError("native no-query evidence contradicts the batch result")
    denial = None
    if value["stop_reason"] == "local-admission-deferred" or "read_deferral" in value:
        completed = value["validated_primary_points"]
        if value["stop_reason"] != "local-admission-deferred" or (
            completed == 0 and any(snapshot is not None for snapshot in result.values())
        ):
            raise ValueError("local admission refusal contradicts the batch result")
        proof = prove_native_deferral(
            value.get("read_deferral"), attempts=value["query_attempts"],
            credential_attempts=value["credential_acquisitions"], completed=completed,
            quota=quota, backoff=backoff,
        )
        denial = BatchAdmissionDeferred(proof, result, {
            row["pr"] for row in rows if row["reason"] == "local-admission-deferred"
        })
    resolved = denial is not None or prefix_refused or no_query or backoff is not None or (
        not value["stop_reason"] and quota is not None
    )
    reason = value["stop_reason"]
    unresolved = None if resolved else _UnresolvedResult(
        reason if reason in _UNRESOLVED_REASONS else "unclassified",
        value["query_attempts"], value["credential_acquisitions"], value["validated_primary_points"],
    )
    return result, backoff, resolved, prefix_refused, denial, unresolved


def decode(
    raw: str, binding: NativeObservationBinding, numbers: tuple[int, ...],
) -> tuple[dict[int, PRSnapshot | None], Document | None, bool]:
    result, backoff, resolved, _, _, _ = _decode_detail(raw, binding, numbers)
    return result, backoff, resolved


def acquire_outcome(
    binding: NativeObservationBinding, numbers: tuple[int, ...], *, checkpoint: Checkpoint,
    deadline: float, on_admitted: Callable[[float], None],
) -> tuple[dict[int, PRSnapshot | None], Document | None, bool, bool]:
    budget = OwnedExecutionBudget(deadline - 1, 2)
    remaining = min(60, math.floor(budget.execution_deadline - time.monotonic()))
    if remaining < MINIMUM_QUERY_SECONDS + _NATIVE_RESULT_MARGIN:
        raise NativeCommandNotStarted("snapshot batch below minimum launch budget")
    if binding.snapshot_batch != PROTOCOL or not 1 <= len(numbers) <= 10 or (
        len(set(numbers)) != len(numbers)
        or any(type(number) is not int or not 1 <= number <= 2_147_483_647 for number in numbers)
    ):
        raise ValueError("invalid selected snapshot batch")
    prefix = list(binding.prefix or (binding.command,))
    argv = [
        *prefix, "pr-watch", "snapshot-batch", binding.repo, *(str(number) for number in numbers),
        "--config", str(binding.inventory_config),
        "--credential-command", json.dumps(binding.credential_command),
        *(["--read-admission"] if binding.read_allowance is not None else []),
        "--max-credential-requests", "64",
    ]

    def admit() -> None:
        on_admitted(budget.execution_deadline - MINIMUM_QUERY_SECONDS - _NATIVE_RESULT_MARGIN)
        # The child starts its relative clock after native startup and still has to publish JSON.
        seconds = min(remaining, math.floor(budget.execution_deadline - time.monotonic())) - _NATIVE_RESULT_MARGIN
        if seconds < MINIMUM_QUERY_SECONDS:
            raise NativeCommandNotStarted("snapshot batch below minimum launch budget after admission")
        argv.extend(("--seconds", str(seconds), "--json"))

    try:
        result = _invoke(
            argv, timeout=remaining, checkpoint=checkpoint, qualified=True, budget=budget, on_admitted=admit,
        )
    except RepositoryNativeUnavailable as error:
        _LOG.warning("GitHub snapshot batch: stage=native-process reason=%s", error.failure)
        raise
    if result.returncode:
        _LOG.warning("GitHub snapshot batch: stage=native-result reason=child-nonzero")
        raise RepositoryNativeUnavailable(qualified=True)
    try:
        snapshots, backoff, resolved, deferred, denial, unresolved = _decode_detail(
            result.stdout, binding, numbers,
        )
    except ValueError:
        _LOG.warning("GitHub snapshot batch: stage=native-result reason=invalid-envelope")
        raise
    if denial is not None:
        raise denial
    if unresolved is not None:
        _LOG.warning(
            "GitHub snapshot batch: stage=native-result reason=%s attempts=%d "
            "credential_acquisitions=%d validated_primary_points=%d",
            unresolved.reason, unresolved.attempts, unresolved.credential_acquisitions,
            unresolved.validated_primary_points,
        )
    return snapshots, backoff, resolved, deferred


def acquire(
    binding: NativeObservationBinding, numbers: tuple[int, ...], *, checkpoint: Checkpoint,
    deadline: float, on_admitted: Callable[[float], None],
) -> tuple[dict[int, PRSnapshot | None], Document | None, bool]:
    result, backoff, resolved, _ = acquire_outcome(
        binding, numbers, checkpoint=checkpoint, deadline=deadline, on_admitted=on_admitted,
    )
    return result, backoff, resolved
