"""ADO filtered population discovery composed into repository-local/v1 inventory."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import os
from pathlib import Path
import re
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
from .filtered_state import Authority, Checkpoint, Document
from .repository_contract import MAX_PULLS, RepositoryBackpressure, RepositoryIdentity
from .repository_native import (
    RepositoryNativeUnavailable,
    RepositoryNativeUnsupported,
    _invoke,
)
from .repository_projection import commit_ancestry, normalized
from .watch_contract import PRSnapshot
from .watch_lock_contention import Stage
from .watch_replay import ObservationTarget
from .watch_replay_store import json_object

if TYPE_CHECKING:
    from .watch_observer import (
        NativeObservationBinding,
        ReplayObserver,
        TargetKey,
        _LegacyProjection,
    )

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


_PULLS_VIEW_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
MAX_PULLS_VIEWS = 16


def validate_pulls_views(raw: object) -> tuple[str, ...]:
    """Validate explicit ADO ``/_pulls`` view IDs for ``prs-list-data-provider``."""
    if not isinstance(raw, (list, tuple)) or not 1 <= len(raw) <= MAX_PULLS_VIEWS:
        raise ValueError("pulls_views must be a non-empty bounded list of view IDs")
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not _PULLS_VIEW_ID_RE.fullmatch(item) or item in seen:
            raise ValueError(f"invalid or duplicate pulls_views entry: {item!r}")
        seen.add(item)
        cleaned.append(item)
    return tuple(cleaned)


def default_repo_filter(repo: str) -> Expression:
    """Repo-scoped residual filter used when ``pulls_views`` supplies the bounded ADO query."""
    return Expression.parse({"protocol": FILTER_PROTOCOL, "where": {"repo": [repo]}})


def effective_filter_revision(expression: Expression, pulls_views: tuple[str, ...] = ()) -> str:
    if not pulls_views:
        return expression.revision
    material = f"{expression.revision}|pulls_views:{','.join(pulls_views)}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def validate_population_filter(
    raw: object, repo: str, *, allow_unbounded_cover: bool = False,
) -> Expression:
    """Validate an ADO v2-acquisition filter and reject unfiltered ``[None]`` covers."""
    try:
        expression = raw if isinstance(raw, Expression) else Expression.parse(raw)
        expression.require(ADO_V3_CAPABILITIES, {repo})
        cover = plan_query_cover(expression, ADO_V3_ACQUISITION)
    except (FilterError, ValueError, TypeError) as exc:
        raise ValueError(f"invalid population_filter: {exc}") from None
    if not allow_unbounded_cover and (not cover or any(branch is None for branch in cover)):
        raise ValueError(
            "population_filter requires a bounded ADO query cover; unfiltered repository scan [None] is forbidden"
        )
    return expression


def load_population_filter(
    raw: object, repo: str, *, allow_unbounded_cover: bool = False,
) -> Expression:
    """Load an inline filter dict/Expression or a bounded regular JSON filter file."""
    if isinstance(raw, (Expression, dict)):
        return validate_population_filter(
            raw, repo, allow_unbounded_cover=allow_unbounded_cover,
        )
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
    return validate_population_filter(
        parsed, repo, allow_unbounded_cover=allow_unbounded_cover,
    )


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
    pulls_views = tuple(getattr(binding, "pulls_views", ()) or ())
    cache_key: tuple[object, ...] | None = None
    now_mono = time.monotonic()
    if cache is not None and ttl_seconds > 0:
        cache_key = (*_qualify_cache_key(binding, expression), pulls_views)
        cached = cache.get(cache_key)
        if cached is not None and now_mono < cached[0]:
            return cached[1]
    support = filtered_native.qualify(
        binding, checkpoint=checkpoint, native_groups=True,
        require_pulls_views=bool(pulls_views),
    )
    try:
        expression.require(support, {identity.repo})
        cover = plan_query_cover(expression, support["acquisition"])
    except (FilterError, KeyError, TypeError, ValueError):
        raise RepositoryNativeUnsupported(
            "selected native ADO population contract cannot execute configured population_filter"
        ) from None
    if not pulls_views and (not cover or any(branch is None for branch in cover)):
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
    pulls_views = tuple(getattr(binding, "pulls_views", ()) or ())
    filter_rev = effective_filter_revision(expression, pulls_views)

    def check() -> None:
        owner.store.check_current(expires_at, checkpoint)

    check()
    if owner._is_ado_cooled_down(binding):
        return {
            "outcome": "unavailable",
            "numbers": [],
            "pages": 0,
            "error": "provider_retry_after_cooldown",
            "filter_revision": filter_rev,
        }
    deadline = time.monotonic() + max(0, expires_at - owner.store.clock())
    cursor_key = (binding.account, filter_rev)
    offset = owner._population_query_cursors.get(cursor_key, 0)

    def captured() -> None:
        owner._population_query_cursors[cursor_key] = (offset + 1) % 64

    def note_cooldown(seconds: int) -> None:
        owner._record_ado_cooldown(identity, seconds)

    cached_support: Document | None = None
    qualify_cache = getattr(owner, "_population_qualify_cache", None)
    if isinstance(qualify_cache, dict):
        cached_entry = qualify_cache.get((*_qualify_cache_key(binding, expression), pulls_views))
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
                allow_extended_pages=True,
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
                allow_extended_pages=True,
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
            "filter_revision": filter_rev,
        }

    outcome = str(scan.get("outcome") or "unavailable")
    if outcome not in ("complete", "partial", "unavailable"):
        return {
            "outcome": "unavailable",
            "numbers": [],
            "pages": 0,
            "error": "population_invalid_outcome",
            "filter_revision": filter_rev,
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
            "filter_revision": filter_rev,
        }

    raw_pulls = scan.get("pulls")
    if not isinstance(raw_pulls, list):
        return {
            "outcome": "unavailable",
            "numbers": [],
            "pages": 0,
            "error": "population_invalid_pulls",
            "filter_revision": filter_rev,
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
        "filter_revision": filter_rev,
    }


def drain_pending_reconciliations(
    owner: ReplayObserver,
    repositories: _LegacyProjection,
    *,
    qualified: set[tuple[str, str]],
    deferred_scopes: set[str],
    observed_at: int,
    publish_inventory: Callable[[], None],
    totals: Document,
    budget: int,
    batch_size: int,
    expires_at: int,
    checkpoint: Checkpoint | None,
) -> tuple[bool, int, set[TargetKey], Document | None]:
    """Drain bounded pending departures under inventory backpressure, then retry admission."""
    authority: Authority = {"expires_at": expires_at, "checkpoint": checkpoint}
    reconcile_pending_fn = getattr(repositories, "reconcile_pending_keys", None)
    if not callable(reconcile_pending_fn):
        return False, 0, set(), None
    reads_used = 0
    drained_keys: set[TargetKey] = set()

    def _current_pending() -> list[TargetKey]:
        pending = owner._disk_call(
            Stage.REPO_RECONCILE,
            lambda: cast("frozenset[TargetKey]", reconcile_pending_fn(**authority)),
            **authority,
        )
        return sorted(key for key in pending if key[:2] in qualified)

    pending_keys = _current_pending()
    current_batch = max(1, batch_size)
    while pending_keys and reads_used < budget:
        window_limit = min(current_batch, budget - reads_used)
        selected, rotated, start = owner._select_window(
            pending_keys,
            owner._repository_reconcile_cursor,
            window_limit,
            owner._deferred_reconcile_resume,
        )
        if not selected:
            break
        selected_set = set(selected)
        batch_prepared: dict[TargetKey, Document | None] = {}
        batch_ancestry: dict[TargetKey, list[str] | None] = {}
        completed_keys: set[TargetKey] = set()
        deferred_keys: set[TargetKey] = set()
        buffered: list[tuple[ObservationTarget, PRSnapshot | None]] = []

        def _prepare(target: ObservationTarget, snapshot: PRSnapshot | None) -> TargetKey:
            key = (target.account, target.repo, target.number)
            try:
                batch_prepared[key] = (
                    normalized(
                        snapshot, repositories.identities[key[0]], target.number,
                        activity=owner.store.repository_activity,
                    )
                    if snapshot is not None else None
                )
                if snapshot is not None and owner.store.repository_activity:
                    commits = commit_ancestry(
                        snapshot, repositories.identities[key[0]], target.number,
                    )
                    if commits is not None:
                        batch_ancestry[key] = commits
            except (ValueError, TypeError):
                batch_prepared[key] = None
                batch_ancestry.pop(key, None)
            return key

        def _commit_chunk(chunk_keys: list[TargetKey]) -> None:
            snaps = {k: batch_prepared[k] for k in chunk_keys}
            anc = {k: batch_ancestry[k] for k in chunk_keys if k in batch_ancestry}
            owner._disk_call(
                Stage.REPO_PUBLISH,
                lambda: repositories.apply_facts(
                    {}, snaps, observed_at=observed_at,
                    **({"commit_ancestry": anc} if anc else {}),
                    **authority,
                ),
                **authority,
            )

        def _flush_reads(reads: list[tuple[ObservationTarget, PRSnapshot | None]]) -> None:
            keys = list(dict.fromkeys(_prepare(target, snapshot) for target, snapshot in reads))
            if not keys:
                return
            try:
                _commit_chunk(keys)
            except RepositoryBackpressure:
                if len(keys) <= 1:
                    return
                for key in keys:
                    try:
                        _commit_chunk([key])
                    except RepositoryBackpressure:
                        break
                    completed_keys.add(key)
                return
            completed_keys.update(keys)

        def _buffer_read(target: ObservationTarget, snapshot: PRSnapshot | None) -> None:
            buffered.append((target, snapshot))

        def _buffer_reads(reads: list[tuple[ObservationTarget, PRSnapshot | None]]) -> None:
            buffered.extend(reads)

        targets = [ObservationTarget(key[0], key[1], key[2], frozenset()) for key in selected]
        if owner._allowance.enabled:
            owner._allowance.reconcile.update(selected)
        result: Document = {}
        try:
            result = owner._consume(
                targets,
                cache_keys=selected_set,
                on_read=_buffer_read,
                on_read_batch=_buffer_reads,
                deferred_scopes=deferred_scopes,
                deferred_keys=deferred_keys,
                **authority,
            )
            if result.get("status") == "observed" and buffered:
                _flush_reads(buffered)
        finally:
            raw_deferred = result.get("deferred_keys") if isinstance(result, dict) else None
            if isinstance(raw_deferred, (set, frozenset)):
                deferred_keys.update(raw_deferred)
            if deferred_scopes:
                batch_deferred = {"batch:" + scope_id for scope_id in deferred_scopes}
                for key in selected:
                    if key not in completed_keys and owner._scope_id(key) in batch_deferred:
                        deferred_keys.add(key)
            owner._repository_reconcile_cursor = owner._advance_window(
                pending_keys, rotated, selected, start,
                completed_keys, deferred_keys, len(completed_keys),
                owner._deferred_reconcile_resume,
            )

        if result.get("status") != "observed":
            return False, reads_used, drained_keys, result
        for name in totals:
            totals[name] += result[name]
        reads_used += max(len(completed_keys), result["observed"] + result["unavailable"])

        before_set = set(pending_keys)
        pending_keys = _current_pending()
        actually_drained = before_set - set(pending_keys)
        drained_keys.update(actually_drained)

        if actually_drained:
            try:
                publish_inventory()
                return True, reads_used, drained_keys, None
            except RepositoryBackpressure:
                current_batch = min(current_batch * 2, budget)
        else:
            break

    return False, reads_used, drained_keys, None


def publish_or_drain_inventory(
    owner: ReplayObserver,
    repositories: _LegacyProjection,
    inventories: dict[str, Document],
    prepared: dict[TargetKey, Document | None],
    prepared_ancestry: dict[TargetKey, list[str] | None],
    *,
    qualified: set[tuple[str, str]],
    deferred_scopes: set[str],
    observed_at: int,
    totals: Document,
    budget: int,
    batch_size: int,
    expires_at: int,
    checkpoint: Checkpoint | None,
) -> tuple[int, set[TargetKey], Document | None]:
    """Commit inventories, draining bounded pending reconciliations if admission backpressures."""
    authority: Authority = {"expires_at": expires_at, "checkpoint": checkpoint}

    def _publish() -> None:
        chunk_limit = max(1, budget)
        while len(prepared) > chunk_limit:
            chunk = list(prepared)[:chunk_limit]
            batch = {key: prepared[key] for key in chunk}
            batch_ancestry = {
                key: prepared_ancestry[key] for key in chunk if key in prepared_ancestry
            }
            owner._disk_call(
                Stage.INVENTORY_PUBLISH,
                lambda: repositories.apply_facts(
                    inventories, batch, observed_at=observed_at,
                    **({"commit_ancestry": batch_ancestry} if batch_ancestry else {}),
                    **authority,
                ),
                **authority,
            )
            for key in chunk:
                prepared.pop(key, None)
                prepared_ancestry.pop(key, None)
        owner._disk_call(
            Stage.INVENTORY_PUBLISH,
            lambda: repositories.apply_facts(
                inventories, prepared, observed_at=observed_at,
                **({"commit_ancestry": prepared_ancestry} if prepared_ancestry else {}),
                **authority,
            ),
            **authority,
        )
        prepared.clear()
        prepared_ancestry.clear()

    try:
        _publish()
        return 0, set(), None
    except RepositoryBackpressure:
        admitted, recovery_reads, drained_keys, early_result = drain_pending_reconciliations(
            owner, repositories, qualified=qualified, deferred_scopes=deferred_scopes,
            observed_at=observed_at, publish_inventory=_publish, totals=totals,
            budget=budget, batch_size=batch_size, **authority,
        )
        if early_result is not None:
            return recovery_reads, drained_keys, early_result
        if not admitted:
            if not drained_keys:
                raise
            return recovery_reads, drained_keys, {"status": "observed", **totals}
        return recovery_reads, drained_keys, None
