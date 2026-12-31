"""Selected population reads through the existing finite native-process owner."""

from __future__ import annotations

from collections.abc import Callable
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import TYPE_CHECKING, Any, cast

from agent_procutil.owned_budget import OwnedExecutionBudget
from agent_procutil.owned_process import OwnedCleanupError
from pr_filters import Expression, PROTOCOL as FILTER_PROTOCOL
from pr_filters.acquisition import PROTOCOL_V2 as ACQUISITION_PROTOCOL_V2
from pr_filters.acquisition import plan

from .filtered_state import Checkpoint, Document, facts as validate_facts
from .repository_contract import RepositoryIdentity
from .repository_native import (
    RepositoryNativeUnavailable, RepositoryNativeUnsupported, _invoke,
)
from .watch_replay_store import json_object

if TYPE_CHECKING:
    from .watch_observer import NativeObservationBinding

PROTOCOL = "agent-worktrees.pr-population/v1"
_MAX_RETRY_AFTER_SECONDS = 86400
_V1_RESULT_FIELDS = frozenset({
    "schema", "version", "provider", "api_base", "repo", "filter_revision",
    "outcome", "pages", "max_pages", "max_pulls", "error", "pulls",
})
_V2_RESULT_FIELDS = _V1_RESULT_FIELDS | {"retry_after_seconds"}


class _QualifiedSupport(dict[str, Any]):
    result_version: int = 1
    max_pages_v3: int = 20


def qualify(
    binding: NativeObservationBinding, *, checkpoint: Checkpoint,
    budget: OwnedExecutionBudget | None = None,
    native_groups: bool = False,
    require_pulls_views: bool = False,
) -> Document:
    identity = cast(RepositoryIdentity, binding.repository_identity)
    result = _invoke(
        [*(binding.prefix or (binding.command,)), "pr-watch", "population", "--contract", "--json"],
        timeout=15, checkpoint=checkpoint, budget=budget,
    )
    try:
        value = json_object(result.stdout.encode())
        versions = value.get("result_versions")
        if require_pulls_views and value.get("pulls_views") != "ado-prs-list-data-provider/v1":
            raise ValueError
        if native_groups:
            if not (isinstance(versions, list) and any(type(item) is int and item == 3 for item in versions)):
                raise ValueError
            providers_v3 = value.get("providers_v3")
            if not isinstance(providers_v3, dict):
                raise ValueError
            support: Document = providers_v3[identity.provider]
            if (
                not isinstance(support, dict)
                or support.get("assigned_groups_semantics") != "native-container-ids/v1"
                or "assigned" not in support.get("groups", [])
                or not isinstance(support.get("acquisition"), dict)
                or support["acquisition"].get("protocol") != ACQUISITION_PROTOCOL_V2
            ):
                raise ValueError
        else:
            support = value["providers"][identity.provider]
        if result.returncode or value["protocol"] != PROTOCOL or value["filter_protocol"] != FILTER_PROTOCOL or (
            value["credential"] != "observe/per-request" or value["effects"] != "read-only"
            or value.get("query_rotation") != "offset/v1"
        ) or any(type(value[name]) is not int or not lower <= value[name] <= upper for name, lower, upper in (
            ("max_pages", 20 if native_groups else 4, 20), ("max_pulls", 200, 1000), ("max_requests", 1, 64),
            ("max_seconds", 60, 60), ("max_capture_bytes", 1, 1_048_584),
            ("max_json_bytes", 1, 1_048_576),
        )):
            raise ValueError
        selected = Expression.parse({"protocol": FILTER_PROTOCOL, "where": {"repo": [identity.repo]}})
        selected.require(support, {identity.repo})
        plan(selected, support.get("acquisition", {}))
        qualified = _QualifiedSupport(support)
        if native_groups:
            qualified.result_version = 3
            raw_v3_pages = value.get("max_pages_v3")
            if raw_v3_pages is not None:
                if type(raw_v3_pages) is not int or not 20 <= raw_v3_pages <= 48:
                    raise ValueError
                qualified.max_pages_v3 = raw_v3_pages
            else:
                qualified.max_pages_v3 = 20
        else:
            qualified.result_version = (
                2 if isinstance(versions, list) and any(type(item) is int and item == 2 for item in versions)
                else 1
            )
    except (ValueError, KeyError, TypeError, UnicodeError, RecursionError):
        raise RepositoryNativeUnsupported("selected native population contract unsupported") from None
    checkpoint()
    return qualified


def _seconds(budget: OwnedExecutionBudget, *, qualified: bool) -> int:
    # Native startup and JSON publication happen outside its --seconds clock.
    seconds: int = math.floor(budget.execution_deadline - time.monotonic() - 2)
    if seconds < 1:
        raise RepositoryNativeUnavailable(qualified=qualified)
    return min(60, seconds)


def population(
    binding: NativeObservationBinding, expression: Expression, *, root: Path,
    checkpoint: Checkpoint, start_checkpoint: Checkpoint | None = None, query_offset: int = 0,
    deadline: float | None = None, on_capture: Checkpoint | None = None,
    owner_checkpoint: Checkpoint | None = None,
    on_retry_after: Callable[[int], None] | None = None,
    native_groups: bool = False,
    qualified_support: Document | None = None,
    allow_extended_pages: bool = False,
) -> Document:
    """Keep immutable input until the actual native reader and cleanup settle."""
    start_checkpoint = checkpoint if start_checkpoint is None else start_checkpoint
    started = time.monotonic()
    deadline = min(started + 60, deadline) if deadline is not None else started + 60
    # Leave replay validation/publication outside the process cleanup lifetime.
    budget = OwnedExecutionBudget(deadline - 1, 2)
    start_checkpoint()
    _seconds(budget, qualified=False)
    pulls_views = tuple(getattr(binding, "pulls_views", ()) or ())
    support = (
        qualified_support
        if qualified_support is not None
        else qualify(
            binding, checkpoint=start_checkpoint, budget=budget,
            native_groups=native_groups, require_pulls_views=bool(pulls_views),
        )
    )
    result_version = 3 if native_groups else (2 if getattr(support, "result_version", 1) == 2 else 1)
    max_pages = (
        (getattr(support, "max_pages_v3", 20) if allow_extended_pages else 20)
        if native_groups else 4
    )
    identity = cast(RepositoryIdentity, binding.repository_identity)
    expression.require(support, {identity.repo})
    plan(expression, support["acquisition"])
    descriptor, filename = tempfile.mkstemp(prefix=".population-", suffix=".json", dir=root)
    retained = False
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(expression.canonical.encode("utf-8"))
        start_checkpoint()
        view_args = [arg for vid in pulls_views for arg in ("--pulls-view", vid)]
        argv = [
            *(binding.prefix or (binding.command,)), "pr-watch", "population", identity.repo,
            "--config", cast(str, binding.inventory_config),
            "--credential-command", json.dumps(binding.credential_command),
            "--filter-file", filename,
            "--query-offset", str(query_offset),
            *(("--result-version", str(result_version)) if result_version >= 2 else ()),
            *view_args,
            "--max-pages", str(max_pages), "--max-pulls", "200",
        ]
        admitted = False
        def capture() -> None:
            nonlocal admitted
            admitted = True
            argv.extend(["--seconds", str(_seconds(budget, qualified=True)), "--json"])
            if on_capture is not None:
                on_capture()
        def invoke_checkpoint() -> None:
            if not admitted or owner_checkpoint is None:
                checkpoint()
            else:
                owner_checkpoint()
        result = _invoke(
            argv, timeout=60, checkpoint=invoke_checkpoint, qualified=True, budget=budget, on_admitted=capture,
        )
    except OwnedCleanupError:
        retained = True
        raise
    finally:
        if not retained:
            Path(filename).unlink()
    expected_fields = _V2_RESULT_FIELDS if result_version >= 2 else _V1_RESULT_FIELDS
    try:
        value = json_object(result.stdout.encode())
        # Record validated transport cooldown only when provider/endpoint match our scope,
        # before pull-body validation or subscriber-withdrawal checks.
        if (
            result_version >= 2
            and not result.returncode
            and value.get("provider") == identity.provider
            and value.get("api_base") == identity.endpoint
        ):
            retry_raw = value.get("retry_after_seconds")
            if (
                on_retry_after is not None
                and type(retry_raw) is int
                and 1 <= retry_raw <= _MAX_RETRY_AFTER_SECONDS
            ):
                on_retry_after(retry_raw)
        if result.returncode or set(value) != expected_fields or (
            value["schema"] != "agent-worktrees.pr-population"
            or type(value["version"]) is not int or value["version"] != result_version
        ) or (
            result_version >= 2 and value["retry_after_seconds"] is not None
            and (type(value["retry_after_seconds"]) is not int
                 or not 1 <= value["retry_after_seconds"] <= _MAX_RETRY_AFTER_SECONDS)
        ) or (value["provider"], value["api_base"], value["repo"], value["filter_revision"]) != (
            identity.provider, identity.endpoint, identity.repo, expression.revision,
        ) or value["outcome"] not in ("complete", "partial", "unavailable") or (
            type(value["pages"]) is not int or not 0 <= value["pages"] <= max_pages
            or type(value["max_pages"]) is not int or value["max_pages"] != max_pages
            or type(value["max_pulls"]) is not int or value["max_pulls"] != 200
            or not isinstance(value["error"], str) or len(value["error"]) > 128
            or not isinstance(value["pulls"], list) or len(value["pulls"]) > 200
            or value["outcome"] == "unavailable" and value["pulls"]
            or value["outcome"] == "complete" and (value["pages"] < 1 or value["error"])
            or value["outcome"] != "complete" and not value["error"]
        ):
            raise ValueError
        numbers = set()
        for pull in value["pulls"]:
            if not isinstance(pull, dict) or set(pull) != {"number", "facts", "match"} or (
                type(pull["number"]) is not int or pull["number"] < 1 or pull["number"] in numbers
            ) or pull["match"] not in ("match", "nonmatch", "unknown"):
                raise ValueError
            numbers.add(pull["number"])
            validate_facts(pull["facts"], identity, native_groups=native_groups)
    except (ValueError, KeyError, TypeError, UnicodeError, RecursionError):
        raise RepositoryNativeUnavailable(qualified=True) from None
    checkpoint()
    return value


_POPULATION_IMPL = population
