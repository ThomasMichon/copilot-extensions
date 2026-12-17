"""ADO filtered population discovery composed into repository-local/v1 inventory."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import time
from typing import TYPE_CHECKING, Any, cast

from pr_filters import (
    Expression,
    FilterError,
    MATCH,
    NONMATCH,
    PROTOCOL as FILTER_PROTOCOL,
)
from pr_filters.acquisition import (
    PROTOCOL_V2 as ACQUISITION_PROTOCOL_V2,
    plan as plan_query_cover,
)

from . import filtered_native
from .filtered_state import Checkpoint, Document
from .repository_contract import MAX_PULLS, RepositoryIdentity
from .repository_native import (
    RepositoryNativeUnavailable,
    RepositoryNativeUnsupported,
    _invoke,
)
from .watch_replay_store import json_object

if TYPE_CHECKING:
    from .watch_observer import NativeObservationBinding, ReplayObserver

MAX_POPULATION_FILTER_FILE_BYTES = 65_536
QUALIFY_CACHE_TTL_SECONDS = 300.0
QualifyCache = dict[tuple[object, ...], tuple[float, Document]]

ADO_V3_ACQUISITION: dict[str, Any] = {
    "protocol": ACQUISITION_PROTOCOL_V2,
    "user_ids": "uuid-lowercase",
    "group_ids": "uuid-lowercase",
    "query_fields": {"from": "creatorId", "assigned": "reviewerId"},
    "query_group_fields": {"assigned": "reviewerId"},
    "max_query_branches": 20,
}

ADO_V3_CAPABILITIES: dict[str, Any] = {
    "protocol": FILTER_PROTOCOL,
    "fields": ["repo", "from", "assigned", "age", "tags", "publication"],
    "groups": ["assigned"],
    "age_fields": ["created"],
    "acquisition": ADO_V3_ACQUISITION,
}


def validate_population_filter(raw: object, repo: str) -> Expression:
    """Validate an ADO v2-acquisition filter and reject unfiltered ``[None]`` covers."""
    try:
        expression = raw if isinstance(raw, Expression) else Expression.parse(raw)
        expression.require(ADO_V3_CAPABILITIES, {repo})
        cover = plan_query_cover(expression, ADO_V3_ACQUISITION)
    except (FilterError, ValueError, TypeError) as exc:
        raise ValueError(f"invalid population_filter: {exc}") from None
    if not cover or any(branch is None for branch in cover):
        raise ValueError(
            "population_filter requires a bounded ADO query cover; unfiltered repository scan [None] is forbidden"
        )
    return expression


def load_population_filter(raw: object, repo: str) -> Expression:
    """Load an inline filter dict/Expression or a bounded regular JSON filter file."""
    if isinstance(raw, (Expression, dict)):
        return validate_population_filter(raw, repo)
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise ValueError("population_filter must be an inline filter object or absolute JSON file path")
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("population_filter file path must be a canonical absolute path")
    try:
        info = path.lstat()
    except OSError:
        raise ValueError("population_filter file is unavailable") from None
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_size > MAX_POPULATION_FILTER_FILE_BYTES
    ):
        raise ValueError("population_filter file must be a bounded regular non-symlink file")
    if os.name == "posix" and (info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise ValueError("population_filter file must not be group/world writable")
    try:
        parsed = json_object(path.read_bytes())
    except (OSError, UnicodeError, ValueError, RecursionError):
        raise ValueError("population_filter file does not contain a valid JSON object") from None
    return validate_population_filter(parsed, repo)


def _qualify_explicit_snapshot(binding: NativeObservationBinding, *, checkpoint: Checkpoint) -> None:
    """Verify explicit-binding ADO snapshot support without requiring legacy GitHub/Gitea inventory."""
    identity = cast(RepositoryIdentity, binding.repository_identity)
    prefix = list(binding.prefix or (binding.command,))
    declaration = _invoke(
        [*prefix, "pr-watch", "inventory", "--contract", "--json"],
        timeout=15,
        checkpoint=checkpoint,
    )
    try:
        support = json_object(declaration.stdout.encode())
    except (ValueError, UnicodeError, RecursionError):
        raise RepositoryNativeUnsupported(
            "selected native ADO snapshot observation unsupported"
        ) from None
    explicit = support.get("snapshot_explicit_binding")
    if (
        declaration.returncode
        or support.get("protocol") != "agent-worktrees.pr-inventory/v1"
        or support.get("credential") != "observe/per-request"
        or support.get("effects") != "none"
        or type(support.get("snapshot_request_budget")) is not int
        or not 1 <= support["snapshot_request_budget"] <= 64
        or type(support.get("snapshot_capture_bytes")) is not int
        or not 1 <= support["snapshot_capture_bytes"] <= 1_048_584
        or not isinstance(explicit, dict)
        or type(explicit.get("version")) is not int
        or explicit["version"] != 1
        or explicit.get("scope") != "selected-file"
        or explicit.get("local_checkout") != "not-required"
        or not isinstance(explicit.get("providers"), list)
        or identity.provider not in explicit["providers"]
    ):
        raise RepositoryNativeUnsupported(
            "selected native ADO explicit-binding snapshot contract unsupported"
        )
    checkpoint()


def _executable_stat_identity(binding: NativeObservationBinding) -> tuple[object, ...]:
    """Build a stat-based identity for the native executable and any Python script entrypoint."""
    prefix = binding.prefix or (binding.command,)
    parts: list[object] = []
    for idx, arg in enumerate(prefix):
        if idx > 0 and (not Path(arg).is_absolute() or Path(arg).suffix.lower() != ".py"):
            continue
        try:
            st = Path(arg).stat()
        except OSError:
            if idx == 0:
                parts.append((arg, None))
            continue
        if stat.S_ISREG(st.st_mode):
            parts.append((arg, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))
    return tuple(parts)


def _qualify_cache_key(
    binding: NativeObservationBinding, expression: Expression,
) -> tuple[object, ...]:
    return (
        binding.account,
        binding.repo,
        expression.revision,
        binding.prefix or (binding.command,),
        _executable_stat_identity(binding),
    )


def qualify(
    binding: NativeObservationBinding,
    *,
    checkpoint: Checkpoint,
    cache: QualifyCache | None = None,
    ttl_seconds: float = QUALIFY_CACHE_TTL_SECONDS,
) -> Document:
    """Qualify both v3 native-groups ADO population and explicit-binding ADO snapshots."""
    checkpoint()
    identity = binding.repository_identity
    expression = binding.population_filter
    if (
        identity is None
        or binding.inventory_config is None
        or identity.provider != "azure-devops"
        or not isinstance(expression, Expression)
    ):
        raise ValueError("ADO population_filter observation not selected")
    cache_key: tuple[object, ...] | None = None
    now_mono = time.monotonic()
    if cache is not None and ttl_seconds > 0:
        cache_key = _qualify_cache_key(binding, expression)
        cached = cache.get(cache_key)
        if cached is not None and now_mono < cached[0]:
            return cached[1]
    support = filtered_native.qualify(binding, checkpoint=checkpoint, native_groups=True)
    try:
        expression.require(support, {identity.repo})
        cover = plan_query_cover(expression, support["acquisition"])
    except (FilterError, KeyError, TypeError, ValueError):
        raise RepositoryNativeUnsupported(
            "selected native ADO population contract cannot execute configured population_filter"
        ) from None
    if not cover or any(branch is None for branch in cover):
        raise RepositoryNativeUnsupported(
            "configured population_filter resolved to an unfiltered scan [None]"
        )
    _qualify_explicit_snapshot(binding, checkpoint=checkpoint)
    if cache is not None and cache_key is not None and ttl_seconds > 0:
        cache[cache_key] = (time.monotonic() + ttl_seconds, support)
    return support


def _is_confirmed_match(value: object) -> bool:
    return value == MATCH or value is True


def _is_known_decision(value: object) -> bool:
    return value in (MATCH, NONMATCH) or value is True or value is False


def inventory(
    owner: ReplayObserver,
    binding: NativeObservationBinding,
    *,
    expires_at: int,
    checkpoint: Checkpoint | None,
) -> Document:
    """Run rotated v3 ADO population and map confirmed matches into a repository inventory."""
    identity = cast(RepositoryIdentity, binding.repository_identity)
    expression = cast(Expression, binding.population_filter)

    def check() -> None:
        owner.store.check_current(expires_at, checkpoint)

    check()
    if owner._is_ado_cooled_down(binding):
        return {
            "outcome": "unavailable",
            "numbers": [],
            "pages": 0,
            "error": "provider_retry_after_cooldown",
            "filter_revision": expression.revision,
        }
    deadline = time.monotonic() + max(0, expires_at - owner.store.clock())
    cursor_key = (binding.account, expression.revision)
    offset = owner._population_query_cursors.get(cursor_key, 0)

    def captured() -> None:
        owner._population_query_cursors[cursor_key] = (offset + 1) % 64

    def note_cooldown(seconds: int) -> None:
        owner._record_ado_cooldown(identity, seconds)

    cached_support: Document | None = None
    qualify_cache = getattr(owner, "_population_qualify_cache", None)
    if isinstance(qualify_cache, dict):
        cached_entry = qualify_cache.get(_qualify_cache_key(binding, expression))
        if cached_entry is not None and time.monotonic() < cached_entry[0]:
            cached_support = cached_entry[1]

    try:
        if (
            cached_support is not None
            and filtered_native.population is filtered_native._POPULATION_IMPL
        ):
            scan = filtered_native.population(
                binding,
                expression,
                root=owner.store.root,
                checkpoint=check,
                start_checkpoint=check,
                query_offset=offset,
                deadline=deadline,
                on_capture=captured,
                owner_checkpoint=check,
                on_retry_after=note_cooldown,
                native_groups=True,
                qualified_support=cached_support,
            )
        else:
            scan = filtered_native.population(
                binding,
                expression,
                root=owner.store.root,
                checkpoint=check,
                start_checkpoint=check,
                query_offset=offset,
                deadline=deadline,
                on_capture=captured,
                owner_checkpoint=check,
                on_retry_after=note_cooldown,
                native_groups=True,
            )
    except RepositoryNativeUnsupported:
        raise
    except RepositoryNativeUnavailable:
        check()
        return {
            "outcome": "unavailable",
            "numbers": [],
            "pages": 0,
            "error": "population_unavailable",
            "filter_revision": expression.revision,
        }

    outcome = str(scan.get("outcome") or "unavailable")
    if outcome not in ("complete", "partial", "unavailable"):
        return {
            "outcome": "unavailable",
            "numbers": [],
            "pages": 0,
            "error": "population_invalid_outcome",
            "filter_revision": expression.revision,
        }
    error = str(scan.get("error") or "")
    pages = scan.get("pages")
    if type(pages) is not int or pages < 0:
        pages = 0
    if outcome == "unavailable":
        return {
            "outcome": "unavailable",
            "numbers": [],
            "pages": pages,
            "error": error or "population_unavailable",
            "filter_revision": expression.revision,
        }

    raw_pulls = scan.get("pulls")
    if not isinstance(raw_pulls, list):
        return {
            "outcome": "unavailable",
            "numbers": [],
            "pages": 0,
            "error": "population_invalid_pulls",
            "filter_revision": expression.revision,
        }
    matched: list[int] = []
    seen: set[int] = set()
    has_unknown_match = False
    for pull in raw_pulls:
        if not isinstance(pull, dict):
            has_unknown_match = True
            continue
        decision = pull.get("match")
        if not _is_known_decision(decision):
            has_unknown_match = True
            continue
        if _is_confirmed_match(decision):
            number = pull.get("number")
            if type(number) is int and number >= 1 and number not in seen:
                seen.add(number)
                matched.append(number)
    if has_unknown_match and outcome == "complete":
        outcome = "partial"
        error = error or "match_unknown"
    matched.sort()
    if len(matched) > MAX_PULLS:
        matched = matched[:MAX_PULLS]
        outcome = "partial"
        error = error or "pull_limit"
    return {
        "outcome": outcome,
        "numbers": matched,
        "pages": pages,
        "error": error if outcome != "complete" else "",
        "filter_revision": expression.revision,
    }
