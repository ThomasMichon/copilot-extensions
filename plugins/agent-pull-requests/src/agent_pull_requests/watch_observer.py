"""Finite native observation cycle for an existing replay owner, not a poller."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Collection, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from types import MappingProxyType

from .observation_binding import NativeObservationBinding as NativeObservationBinding
from .watch_contract import PRSnapshot
from .watch_provider import fetch_snapshot
from .watch_replay import ObservationTarget, ReplayEventTooLarge
from .watch_replay_store import ReplayStore
from single_instance_lease import OperationLockedError
from .repository_contract import RepositoryBackpressure, RepositoryIdentity
from typing import TYPE_CHECKING, Protocol, TypedDict, TypeVar, cast
from .repository_native import (
    RepositoryNativeUnsupported, inventory as fetch_inventory,
    qualify as qualify_native,
)
from .repository_projection import RepositoryProjection, commit_ancestry, normalized, validate_identity
from .filtered_projection import FilteredProjection, PopulationDemand
from .filtered_state import Authority, Checkpoint, Document
from .read_pacing import (
    READ_DEFERRED as _READ_DEFERRED,
    ReadPacingController,
    advance_window as _advance_window_impl,
    canonical_endpoint as _canonical_endpoint_impl,
    select_waiting_slice as _select_waiting_slice,
    select_window as _select_window_impl,
    validate_read_controls,
)
from .refresh_hints import RefreshHintQueue
from .read_allowance import ReadAllowance

if TYPE_CHECKING:
    from .repository_passive import PassiveRepositoryView

_MAX_READS = 4
_CHECK_INTERVAL = 0.1
_MAX_REPOSITORY_READS = 32
_T = TypeVar("_T")
TargetKey = tuple[str, str, int]


class _LegacyProjection(Protocol):
    identities: dict[str, RepositoryIdentity]

    def plans(
        self, inventories: dict[str, Document], *, expires_at: int, checkpoint: Checkpoint | None,
    ) -> dict[TargetKey, ObservationTarget]: ...
    def members(self, *, expires_at: int, checkpoint: Checkpoint | None) -> frozenset[TargetKey]: ...
    def apply_facts(
        self, inventories: dict[str, Document], snapshots: dict[TargetKey, Document | None], *,
        observed_at: int, expires_at: int, checkpoint: Checkpoint | None,
        commit_ancestry: dict[TargetKey, list[str] | None] | None = None,
    ) -> Document: ...


class _SnapshotConfig(TypedDict, total=False):
    config_file: str


class ReplayObserver:
    """Share native reads only within the owner's configured account/repo scope.

    The embedding lifecycle serializes cycles and supplies current authority.
    Provider calls run outside replay transaction custody. Loss never cancels
    subscriptions or selects an ambient/alternate credential source.
    """

    def __init__(
        self, store: ReplayStore, *, bindings: tuple[NativeObservationBinding, ...],
        native_read_concurrency: int | None = None,
        native_read_burst_limit: int | None = None,
        native_read_pacing_seconds: float | None = None,
    ) -> None:
        if native_read_concurrency is not None and (
            type(native_read_concurrency) is not int or not 1 <= native_read_concurrency <= 4
        ):
            raise ValueError("native_read_concurrency must be an integer from 1 to 4")
        self.native_read_concurrency = native_read_concurrency
        self.native_read_burst_limit = native_read_burst_limit
        self.native_read_pacing_seconds = validate_read_controls(
            native_read_burst_limit, native_read_pacing_seconds, max_burst=_MAX_REPOSITORY_READS,
        )
        if not isinstance(bindings, tuple):
            raise ValueError("native observation bindings must be immutable")
        selected: dict[tuple[str, str], NativeObservationBinding] = {}
        for binding in bindings:
            if type(binding) is not NativeObservationBinding:
                raise ValueError("invalid native observation binding")
            key = (binding.account, binding.repo)
            if key in selected:
                raise ValueError("duplicate native observation scope")
            selected[key] = binding
        self.store = store
        if store.github_snapshot_batches and any(binding.repository_identity is None for binding in bindings):
            raise ValueError("snapshot batch metadata requires full identities for every native binding")
        if any(
            binding.snapshot_batch is not None or binding.inventory_query is not None for binding in bindings
        ) and not store.github_snapshot_batches:
            raise ValueError("query bindings require the selected persistent owner")
        if store.repository_filtered and any(
            binding.inventory_query is not None or binding.population_filter is not None
            for binding in bindings
        ):
            raise ValueError("compact inventory and population_filter require unfiltered repository observation")
        if self.native_read_burst_limit is not None or self.native_read_pacing_seconds > 0.0:
            if store.repository_filtered or not bindings or any(
                b.repository_identity is None for b in bindings
            ):
                raise ValueError("native read burst/pacing controls require full repository-local bindings")
        self.bindings = MappingProxyType(selected)
        self._allowance = ReadAllowance(store.root, bindings, clock=store.clock)
        identities = tuple(b.repository_identity for b in bindings if b.repository_identity is not None)
        filtered_inventory_revisions = {
            b.account: b.filter_revision
            for b in bindings
            if b.repository_identity is not None and b.filter_revision is not None
        }
        self.repositories: FilteredProjection | RepositoryProjection | None
        if identities and store.repository_filtered:
            from pr_filters import PROTOCOL
            self.repositories = FilteredProjection(store, identities, capabilities={
                identity.key: {"protocol": PROTOCOL, "fields": []} for identity in identities
            })
        else:
            self.repositories = (
                RepositoryProjection(
                    store, identities,
                    filtered_inventory_revisions=filtered_inventory_revisions,
                )
                if identities else None
            )
        self._repository_cursor = 0
        self._repository_reconcile_cursor = 0
        self._waiting_cursor = 0
        self._waiting_turn_toggle = True
        self._deferred_member_resume: dict[str, TargetKey] = {}
        self._deferred_reconcile_resume: dict[str, TargetKey] = {}
        self._query_cursors: dict[str, int] = {}
        self._population_query_cursors: dict[tuple[str, str], int] = {}
        # In-process monotonic cooldown keyed by (provider, canonical_api_base, namespace).
        self._population_not_before: dict[tuple[str, str, str], float] = {}
        # In-process monotonic ADO cooldown keyed by (provider, canonical_api_base, account).
        self._ado_cooldown_not_before: dict[tuple[str, str, str], float] = {}
        self._read_pacing = ReadPacingController(self.native_read_pacing_seconds)
        self._population_qualify_cache: dict[tuple[object, ...], tuple[float, Document]] = {}
        self._refresh_hints = RefreshHintQueue()
        self.passive_view: PassiveRepositoryView | None = None
        self.last_cycle_hints_completed = 0
        self.last_cycle_needs_hint_followup = False
        self._cycle = threading.Lock()

    def enqueue_refresh_hint(self, repository_key: str, number: int) -> Document:
        """Queue a single-PR refresh hint for the next serialized cycle."""
        if (
            self.repositories is None
            or self.store.repository_filtered
            or repository_key not in self.repositories.identities
        ):
            raise ValueError("refresh_hint_unsupported")
        return self._refresh_hints.enqueue(repository_key, number)

    def has_pending_refresh_hints(self) -> bool:
        return self._refresh_hints.has_pending()

    def cycle(
        self, *, expires_at: int, checkpoint: Callable[[], None] | None = None,
    ) -> Document:
        """Run one bounded pass; caller owns scheduling, drain and renewal."""
        if not self._cycle.acquire(blocking=False):
            raise RuntimeError("native observation cycle already running")
        try:
            self._allowance.begin_cycle()
            result = self._observe(expires_at=expires_at, checkpoint=checkpoint)
            if self._allowance.enabled:
                result["read_deferrals"] = self._allowance.deferrals()
            return result
        finally:
            self._cycle.release()

    def _disk_call(
        self, operation: Callable[[], _T], *, expires_at: int, checkpoint: Checkpoint | None,
    ) -> _T:
        deadline = time.monotonic() + max(0, expires_at - self.store.clock())
        while True:
            self.store.check_current(expires_at, checkpoint)
            try:
                return operation()
            except OperationLockedError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(min(.01, max(0, deadline - time.monotonic())))

    def _observe(
        self, *, expires_at: int, checkpoint: Callable[[], None] | None,
    ) -> Document:
        authority: Authority = {"expires_at": expires_at, "checkpoint": checkpoint}
        if self.store.repository_filtered:
            return self._observe_filtered(**authority)
        observed_at = int(self.store.clock())
        result = self.store.sweep_timeouts(**authority)
        if result["status"] == "uncertain":
            return result
        waiting = self.store.observation_targets(**authority)
        if self.repositories is None:
            return self._consume(waiting, **authority)
        repositories = cast(_LegacyProjection, self.repositories)
        reconcile_revisions = getattr(repositories, "reconcile_filter_revisions", None)
        if callable(reconcile_revisions):
            self._disk_call(lambda: reconcile_revisions(**authority), **authority)
        inventories: dict[str, Document] = {}
        qualified: set[tuple[str, str]] = set()
        configured = {
            (binding.account, binding.repo) for binding in self.bindings.values()
            if binding.repository_identity is not None
        }
        totals: Document = {"observed": 0, "unavailable": 0, "unbound": 0}
        legacy = [target for target in waiting if (target.account, target.repo) not in configured]
        result = self._consume(legacy, **authority)
        if result["status"] != "observed":
            return result
        for name in totals:
            totals[name] += result[name]

        def check() -> None:
            self.store.check_current(expires_at, checkpoint)

        deferred_scopes: set[str] = set()
        prepared: dict[TargetKey, Document | None] = {}
        prepared_ancestry: dict[TargetKey, list[str] | None] = {}
        inventoried = False
        backpressured = False

        def _prepare_one(target: ObservationTarget, snapshot: PRSnapshot | None) -> TargetKey:
            key = (target.account, target.repo, target.number)
            try:
                prepared[key] = normalized(
                    snapshot, repositories.identities[key[0]], target.number,
                    activity=self.store.repository_activity,
                ) if snapshot is not None else None
                if snapshot is not None and self.store.repository_activity:
                    commits = commit_ancestry(
                        snapshot, repositories.identities[key[0]], target.number,
                    )
                    if commits is not None:
                        prepared_ancestry[key] = commits
            except (ValueError, TypeError):
                prepared[key] = None
                prepared_ancestry.pop(key, None)
            return key

        def _commit_chunk(chunk_keys: list[TargetKey]) -> None:
            batch_snaps = {k: prepared[k] for k in chunk_keys}
            batch_anc = {k: prepared_ancestry[k] for k in chunk_keys if k in prepared_ancestry}
            self._disk_call(lambda: repositories.apply_facts(
                {}, batch_snaps, observed_at=observed_at,
                **({"commit_ancestry": batch_anc} if batch_anc else {}),
                **authority,
            ), **authority)

        def capture_batch(
            reads: list[tuple[ObservationTarget, PRSnapshot | None]],
            *,
            on_committed: Callable[[list[TargetKey]], None] | None = None,
        ) -> None:
            nonlocal backpressured
            keys = list(dict.fromkeys(_prepare_one(target, snapshot) for target, snapshot in reads))
            if not keys or (backpressured and not inventoried):
                return
            try:
                _commit_chunk(keys)
            except RepositoryBackpressure:
                if len(keys) <= 1:
                    if inventoried:
                        raise
                    backpressured = True
                else:
                    # Near cache capacity, a multi-PR transaction cannot evict
                    # events created within the same transaction. Fall back to
                    # per-PR commits so each commit can evict earlier
                    # unprotected events and still make progress.
                    for key in keys:
                        try:
                            _commit_chunk([key])
                        except RepositoryBackpressure:
                            if inventoried:
                                raise
                            backpressured = True
                            break
                        if on_committed is not None:
                            on_committed([key])
                        if inventoried:
                            prepared.pop(key, None)
                            prepared_ancestry.pop(key, None)
                    return
            else:
                if on_committed is not None:
                    on_committed(keys)
            if inventoried:
                for k in keys:
                    prepared.pop(k, None)
                    prepared_ancestry.pop(k, None)

        self.last_cycle_hints_completed = 0
        self.last_cycle_needs_hint_followup = False
        pre_waiting_hints = self._refresh_hints.snapshot()
        failed_hint_pairs: set[tuple[str, int]] = set()

        def _complete_waiting_hints(committed_keys: list[TargetKey]) -> None:
            for key in committed_keys:
                pair = (key[0], key[2])
                pre_gen = pre_waiting_hints.get(pair)
                if pre_gen is None:
                    continue
                if prepared.get(key) is None:
                    failed_hint_pairs.add(pair)
                    self._refresh_hints.defer_to_tail(key[0], key[2])
                    continue
                if self._refresh_hints.complete(key[0], key[2], pre_gen):
                    self.last_cycle_hints_completed += 1
                elif pair in self._refresh_hints.snapshot():
                    self.last_cycle_needs_hint_followup = True

        def capture_waiting(target: ObservationTarget, snapshot: PRSnapshot | None) -> None:
            capture_batch([(target, snapshot)], on_committed=_complete_waiting_hints)

        def capture_waiting_batch(reads: list[tuple[ObservationTarget, PRSnapshot | None]]) -> None:
            capture_batch(reads, on_committed=_complete_waiting_hints)

        cycle_read_budget = (
            _MAX_REPOSITORY_READS if self.native_read_burst_limit is None else self.native_read_burst_limit
        )
        waiting_reads = 0
        selected_waiting, self._waiting_cursor, self._waiting_turn_toggle = _select_waiting_slice(
            [t for t in waiting if (t.account, t.repo) in configured],
            burst_limit=self.native_read_burst_limit,
            cursor=self._waiting_cursor,
            prefer_waiting_turn=self._waiting_turn_toggle,
        )

        def consume_waiting(binding: NativeObservationBinding) -> Document | None:
            nonlocal waiting_reads
            current = [target for target in selected_waiting if (
                target.account, target.repo
            ) == (binding.account, binding.repo)]
            if not current:
                return None
            result = self._consume(
                current, on_read=capture_waiting, on_read_batch=capture_waiting_batch,
                deferred_scopes=deferred_scopes, **authority,
            )
            if result["status"] != "observed":
                return result
            waiting_reads += result["observed"] + result["unavailable"]
            for name in totals:
                totals[name] += result[name]
            return None

        for binding in self.bindings.values():
            if binding.repository_identity is None:
                continue
            if self._is_read_backed_off(binding):
                inv_cool: Document = {
                    "outcome": "unavailable", "numbers": [], "pages": 0,
                    "error": (
                        "provider_retry_after_cooldown"
                        if binding.population_filter is not None and self._is_ado_cooled_down(binding)
                        else "provider_read_backoff_cooldown"
                    ),
                }
                if binding.filter_revision is not None:
                    inv_cool["filter_revision"] = binding.filter_revision
                inventories[binding.account] = inv_cool
                continue
            try:
                if binding.population_filter is not None:
                    from .population_inventory_observer import qualify as qualify_population_binding
                    qualify_population_binding(
                        binding, checkpoint=check, cache=self._population_qualify_cache,
                    )
                else:
                    qualify_native(binding, checkpoint=check)
                qualified.add((binding.account, binding.repo))
            except RepositoryNativeUnsupported:
                raise
            except ValueError:
                check()
                inv_err: Document = {
                    "outcome": "unavailable", "numbers": [], "pages": 0,
                    "error": "qualification_unavailable",
                }
                if binding.filter_revision is not None:
                    inv_err["filter_revision"] = binding.filter_revision
                inventories[binding.account] = inv_err
                continue
            if self._allowance.batch_size is None:
                outcome = consume_waiting(binding)
                if outcome is not None:
                    return outcome
        pre_inventory_hints = self._refresh_hints.snapshot()
        for binding in self.bindings.values():
            if (binding.account, binding.repo) not in qualified:
                continue
            if self._is_read_backed_off(binding):
                inv_backed: Document = {
                    "outcome": "unavailable", "numbers": [], "pages": 0,
                    "error": "provider_read_backoff_cooldown",
                }
                if binding.filter_revision is not None:
                    inv_backed["filter_revision"] = binding.filter_revision
                inventories[binding.account] = inv_backed
                continue
            try:
                selected_binding, deferral = self._allowance.authorize(
                    binding, "inventory", checkpoint=check,
                )
                if selected_binding is None:
                    assert deferral is not None
                    inventories[binding.account] = {
                        "outcome": "unavailable", "numbers": [], "pages": 0, "error": deferral.reason,
                    }
                    continue
                binding = selected_binding
                if binding.population_filter is not None:
                    from .population_inventory_observer import inventory as population_inventory
                    inventories[binding.account] = population_inventory(self, binding, **authority)
                elif binding.inventory_query is not None:
                    from .inventory_query_observer import inventory as query_inventory
                    inventories[binding.account] = query_inventory(self, binding, **authority)
                else:
                    from .snapshot_batch_observer import allowed
                    if not allowed(self, binding, **authority):
                        raise ValueError("provider backoff or unresolved query admission")
                    inventories[binding.account] = fetch_inventory(
                        binding, checkpoint=check, _qualified=True,
                    )
            except RepositoryNativeUnsupported:
                raise
            except ValueError:
                check()
                inv_unavail: Document = {
                    "outcome": "unavailable", "numbers": [], "pages": 0,
                    "error": "inventory_unavailable",
                }
                if binding.filter_revision is not None:
                    inv_unavail["filter_revision"] = binding.filter_revision
                inventories[binding.account] = inv_unavail
        if self._allowance.batch_size is not None:
            for binding in self.bindings.values():
                if (binding.account, binding.repo) in qualified:
                    outcome = consume_waiting(binding)
                    if outcome is not None:
                        return outcome
        totals["unavailable"] += sum(
            scan["outcome"] == "unavailable" for scan in inventories.values()
        )
        repository_targets = self._disk_call(lambda: repositories.plans(inventories, **authority), **authority)
        cached_keys_fn = getattr(repositories, "cached_keys", None)
        cached_keys: frozenset[TargetKey] = (
            self._disk_call(lambda: cached_keys_fn(**authority), **authority)
            if callable(cached_keys_fn) else frozenset()
        )
        unobserved: frozenset[TargetKey] = frozenset()
        if self._allowance.enabled:
            projection = self.repositories
            assert isinstance(projection, RepositoryProjection)
            unobserved = self._disk_call(lambda: projection.unobserved_keys(**authority), **authority)
        complete_repo_keys = {
            repo_key for repo_key, scan in inventories.items()
            if scan.get("outcome") == "complete"
        }
        known_pairs = (
            {(key[0], key[2]) for key in repository_targets}
            | {(key[0], key[2]) for key in cached_keys}
        )
        self._refresh_hints.prune_unknown(
            pre_inventory_hints,
            complete_repo_keys=complete_repo_keys,
            known_pairs=known_pairs,
        )
        seen = set(prepared)
        remaining_cycle_budget = (
            max(0, cycle_read_budget - waiting_reads)
            if self.native_read_burst_limit is not None
            else cycle_read_budget
        )
        from .population_inventory_observer import publish_or_drain_inventory
        recovery_reads, drained_keys, early_result = publish_or_drain_inventory(
            self, repositories, inventories, prepared, prepared_ancestry,
            qualified=qualified, deferred_scopes=deferred_scopes,
            observed_at=observed_at, totals=totals,
            budget=remaining_cycle_budget, batch_size=_MAX_READS, **authority,
        )
        if early_result is not None:
            return early_result
        if self.passive_view is not None:
            self.passive_view.record_inventory(inventories, observed_at)
        seen.update(
            key for key in drained_keys
            if key[2] not in inventories.get(key[0], {}).get("numbers", ())
        )
        inventoried = True
        reconcile_pending_fn = getattr(repositories, "reconcile_pending_keys", None)
        pending_reconcile_keys: frozenset[TargetKey] = (
            self._disk_call(lambda: reconcile_pending_fn(**authority), **authority)
            if callable(reconcile_pending_fn) else frozenset()
        )
        seen -= pending_reconcile_keys
        keys = sorted(key for key in repository_targets if key not in seen and key[:2] in qualified)
        retained_hint_keys = sorted(
            key for key in cached_keys
            if key not in seen and key not in repository_targets and key[:2] in qualified
        )
        hint_available_keys = keys + retained_hint_keys
        read_budget = max(0, remaining_cycle_budget - recovery_reads)
        cold: list[TargetKey] = []
        rebuild_budget = 0
        if hint_available_keys and read_budget > 0:
            current_keys = self._disk_call(lambda: repositories.members(**authority), **authority)
            if self._allowance.enabled:
                self._allowance.reconcile.update(key for key in keys if key not in current_keys)
                self._allowance.reconcile.update(pending_reconcile_keys)
                self._allowance.cold.update(
                    key for key in keys
                    if key in current_keys and (key in unobserved or key not in cached_keys)
                )
                if self._allowance.batch_size is not None:
                    cold = [key for key in keys if self._allowance.classify(key) == "rebuild"]
                    keys = [key for key in keys if self._allowance.classify(key) != "rebuild"]
                    protect_watch = bool(keys or retained_hint_keys or self._refresh_hints.has_pending())
                    rebuild_budget = min(
                        len(cold), self._allowance.batch_size,
                        read_budget // 2 if protect_watch else read_budget,
                    )
                    read_budget -= rebuild_budget
            # Keep the full un-excluded rings so periodic cursors never skip indices across hinted cycles.
            all_members = [key for key in keys if key in current_keys]
            all_reconcile = [key for key in keys if key not in current_keys]
            members, rotated_members, member_start = self._select_window(
                all_members, self._repository_cursor, read_budget,
                self._deferred_member_resume,
            )
            reconcile, rotated_reconcile, reconcile_start = self._select_window(
                all_reconcile, self._repository_reconcile_cursor, min(_MAX_READS, read_budget),
                self._deferred_reconcile_resume,
            )
            periodic_pool: list[TargetKey] = []
            width = max(1, _MAX_READS - 1)
            for offset in range(0, len(members), width):
                periodic_pool.extend(members[offset:offset + width])
                index = offset // width
                if index < len(reconcile):
                    periodic_pool.append(reconcile[index])
            periodic_pool.extend(reconcile[(len(members) + width - 1) // width:])
            periodic_pool = periodic_pool[:read_budget]

            hinted_keys, claimed_hints, _has_hint_overflow = self._refresh_hints.select_targets(
                hint_available_keys,
                periodic_runnable_count=len(periodic_pool),
                max_total=read_budget,
            )
            hinted_set = set(hinted_keys)
            self._allowance.hinted.update(hinted_keys)
            periodic_budget = max(0, read_budget - len(hinted_keys))
            periodic_prefix = periodic_pool[:periodic_budget]
            periodic_prefix_set = set(periodic_prefix)
            # Also fill any remaining slots freed by overlap between periodic_prefix and hinted_set,
            # while tracking cursor advancement strictly on the contiguous serviced prefix.
            periodic_only: list[TargetKey] = []
            for key in periodic_pool:
                if len(hinted_keys) + len(periodic_only) >= read_budget:
                    break
                if key not in hinted_set:
                    periodic_only.append(key)
                    periodic_prefix_set.add(key)
            # Interleave hinted and periodic lanes so backpressure on one lane cannot starve the other.
            selected: list[TargetKey] = []
            for idx in range(max(len(hinted_keys), len(periodic_only))):
                if idx < len(hinted_keys):
                    selected.append(hinted_keys[idx])
                if idx < len(periodic_only):
                    selected.append(periodic_only[idx])
            selected_set = set(selected)
            # Restrict cursor accounting to the contiguous periodic prefix of each ring
            # so out-of-prefix hinted PRs never advance the periodic cursor past unvisited members.
            selected_members: list[TargetKey] = []
            for key in members:
                if key in periodic_prefix_set:
                    selected_members.append(key)
                else:
                    break
            selected_reconcile: list[TargetKey] = []
            for key in reconcile:
                if key in periodic_prefix_set:
                    selected_reconcile.append(key)
                else:
                    break
            selected_member_set = set(selected_members)
            selected_reconcile_set = set(selected_reconcile)
            member_keys = set(members) | {key for key in hinted_keys if key in current_keys}
            completed = [0, 0]
            completed_keys: set[TargetKey] = set()
            deferred_keys: set[TargetKey] = set()

            def _record_committed(committed_keys: list[TargetKey]) -> None:
                for key in committed_keys:
                    if key not in completed_keys:
                        completed_keys.add(key)
                        if key in selected_member_set:
                            completed[0] += 1
                        elif key in selected_reconcile_set:
                            completed[1] += 1
                        pair = (key[0], key[2])
                        claimed_gen = claimed_hints.get(pair)
                        if claimed_gen is not None:
                            if prepared.get(key) is None:
                                failed_hint_pairs.add(pair)
                                self._refresh_hints.defer_to_tail(key[0], key[2])
                            elif self._refresh_hints.complete(key[0], key[2], claimed_gen):
                                self.last_cycle_hints_completed += 1

            def progress(target: ObservationTarget, snapshot: PRSnapshot | None) -> None:
                capture_batch([(target, snapshot)], on_committed=_record_committed)

            def progress_batch(reads: list[tuple[ObservationTarget, PRSnapshot | None]]) -> None:
                capture_batch(reads, on_committed=_record_committed)

            targets = [
                repository_targets.get(key) or ObservationTarget(key[0], key[1], key[2], frozenset())
                for key in selected
            ]
            result = {}
            try:
                if any(binding.snapshot_batch is not None for binding in self.bindings.values()):
                    result = self._consume(
                        targets, cache_keys=selected_set, member_keys=member_keys,
                        on_read=progress, on_read_batch=progress_batch,
                        deferred_scopes=deferred_scopes,
                        deferred_keys=deferred_keys, **authority,
                    )
                else:
                    result = self._consume(
                        targets, cache_keys=selected_set, on_read=progress,
                        on_read_batch=progress_batch,
                        deferred_scopes=deferred_scopes, deferred_keys=deferred_keys,
                        **authority,
                    )
            finally:
                raw_deferred = result.get("deferred_keys") if isinstance(result, dict) else None
                if isinstance(raw_deferred, (set, frozenset)):
                    deferred_keys.update(raw_deferred)
                if deferred_scopes:
                    batch_deferred = {"batch:" + scope_id for scope_id in deferred_scopes}
                    for key in selected:
                        if key not in completed_keys and self._scope_id(key) in batch_deferred:
                            deferred_keys.add(key)
                if all_members:
                    self._repository_cursor = self._advance_window(
                        all_members, rotated_members, selected_members, member_start,
                        completed_keys, deferred_keys, completed[0],
                        self._deferred_member_resume,
                    )
                if all_reconcile:
                    self._repository_reconcile_cursor = self._advance_window(
                        all_reconcile, rotated_reconcile, selected_reconcile, reconcile_start,
                        completed_keys, deferred_keys, completed[1],
                        self._deferred_reconcile_resume,
                    )
                deferred_scope_ids = {self._scope_id(k) for k in deferred_keys}
                if deferred_scopes:
                    deferred_scope_ids.update("batch:" + scope_id for scope_id in deferred_scopes)
                deferred_pairs = {(k[0], k[2]) for k in deferred_keys}
                available_by_pair = {(k[0], k[2]): k for k in hint_available_keys}
                remaining_hints = self._refresh_hints.snapshot()
                if result.get("status") == "observed" and any(
                    pair in available_by_pair
                    and pair not in deferred_pairs
                    and pair not in failed_hint_pairs
                    and self._scope_id(available_by_pair[pair]) not in deferred_scope_ids
                    for pair in remaining_hints
                ):
                    self.last_cycle_needs_hint_followup = True
            if result["status"] != "observed":
                return result
            for name in totals:
                totals[name] += result[name]
        rebuild = self._allowance.select_rebuild([
            key for key in cold if key not in self._allowance.hinted
        ])[:rebuild_budget]
        if rebuild:
            attempted: set[TargetKey] = set()

            def rebuild_progress(reads: list[tuple[ObservationTarget, PRSnapshot | None]]) -> None:
                capture_batch(reads, on_committed=attempted.update)

            result = self._consume(
                [repository_targets[key] for key in rebuild], cache_keys=set(rebuild),
                member_keys=set(rebuild), on_read_batch=rebuild_progress,
                on_read=lambda target, snapshot: rebuild_progress([(target, snapshot)]),
                deferred_keys=set(), **authority,
            )
            if result["status"] != "observed":
                return result
            cursor = next((key for key in reversed(rebuild) if key in attempted), None)
            if cursor is not None:
                self._allowance.checkpoint_rebuild(cursor, checkpoint=check)
            for name in totals:
                totals[name] += result[name]
        return {"status": "observed", **totals}

    def _observe_filtered(self, *, expires_at: int, checkpoint: Checkpoint | None) -> Document:
        from .filtered_native import _POPULATION_IMPL, population
        from .repository_native import RepositoryNativeUnavailable
        deadline = time.monotonic() + max(0, expires_at - self.store.clock())
        authority: Authority = {"expires_at": expires_at, "checkpoint": checkpoint}
        repositories = cast(FilteredProjection, self.repositories)
        def check() -> None:
            self.store.check_current(expires_at, checkpoint)
        def demands_now() -> dict[str, PopulationDemand]:
            return self._disk_call(lambda: repositories.demands(**authority), **authority)
        demands = demands_now()
        totals = {"observed": 0, "unavailable": 0, "unbound": 0}
        keys = sorted(demands)
        if keys:
            start = self._repository_cursor % len(keys)
            keys = keys[start:] + keys[:start]
            self._repository_cursor = (start + 1) % len(keys)
        for key in keys:
            demand = demands[key]
            check()
            # Refresh interest before each new read; another consumer may have
            # withdrawn while the previous repository's owned read settled.
            current = demands_now().get(key)
            if current is None or current["registrations"] != demand["registrations"]:
                continue
            identity = repositories.identities[key]
            bucket = self._population_cooldown_bucket(identity)
            if time.monotonic() < self._population_not_before.get(bucket, 0.0):
                continue
            binding = self.bindings[(key, identity.repo)]
            observed_at = int(self.store.clock())
            class Withdrawn(Exception):
                pass
            def interested() -> None:
                check()
                current = demands_now().get(key)
                if current is None or not any(current["registrations"].get(registration) == revision
                                          for registration, revision in demand["registrations"].items()):
                    raise Withdrawn()
            def starting() -> None:
                check()
                current = demands_now().get(key)
                if current is None or current["registrations"] != demand["registrations"]:
                    raise Withdrawn()
            try:
                offset = self._query_cursors.get(key, 0)
                def captured() -> None:
                    self._query_cursors[key] = (offset + 1) % 64
                def note_cooldown(seconds: int) -> None:
                    self._record_population_cooldown(bucket, seconds)
                if population is _POPULATION_IMPL:
                    scan = population(
                        binding, demand["filter"], root=self.store.root,
                        checkpoint=interested, start_checkpoint=starting, query_offset=offset,
                        deadline=deadline, on_capture=captured,
                        owner_checkpoint=check,
                        on_retry_after=note_cooldown,
                        native_groups=self.store.repository_filtered_groups,
                    )
                else:
                    scan = population(
                        binding, demand["filter"], root=self.store.root,
                        checkpoint=interested, start_checkpoint=starting, query_offset=offset,
                        deadline=deadline, on_capture=captured,
                    )
            except Withdrawn:
                continue
            except RepositoryNativeUnsupported:
                scan = {"outcome": "unavailable", "error": "population_unsupported", "pages": 0, "pulls": []}
            except RepositoryNativeUnavailable:
                scan = {"outcome": "unavailable", "error": "population_unavailable", "pages": 0, "pulls": []}
            totals["unavailable"] += scan["outcome"] == "unavailable"
            result = self._disk_call(lambda: repositories.apply(
                key, demand, scan, observed_at=observed_at, **authority,
            ), **authority)
            totals["observed"] += result["observed"]
        return {"status": "observed", **totals}

    @staticmethod
    def _canonical_endpoint(endpoint: str) -> str:
        return _canonical_endpoint_impl(endpoint)

    @classmethod
    def _population_cooldown_bucket(cls, identity: RepositoryIdentity) -> tuple[str, str, str]:
        return (identity.provider, cls._canonical_endpoint(identity.endpoint), identity.namespace)

    @classmethod
    def _ado_cooldown_bucket(cls, identity: RepositoryIdentity) -> tuple[str, str, str]:
        return (identity.provider, cls._canonical_endpoint(identity.endpoint), identity.account)

    def _record_population_cooldown(self, bucket: tuple[str, str, str], seconds: int) -> None:
        hold_until = time.monotonic() + seconds
        self._population_not_before[bucket] = max(self._population_not_before.get(bucket, 0.0), hold_until)

    def _record_ado_cooldown(self, identity: RepositoryIdentity, seconds: int) -> None:
        hold_until = time.monotonic() + seconds
        bucket = self._ado_cooldown_bucket(identity)
        self._ado_cooldown_not_before[bucket] = max(
            self._ado_cooldown_not_before.get(bucket, 0.0), hold_until,
        )

    def _is_ado_cooled_down(self, binding: NativeObservationBinding) -> bool:
        identity = binding.repository_identity
        if identity is None or identity.provider != "azure-devops":
            return False
        bucket = self._ado_cooldown_bucket(identity)
        return time.monotonic() < self._ado_cooldown_not_before.get(bucket, 0.0)

    def _read_bucket(self, binding: NativeObservationBinding) -> tuple[str, str, str]:
        identity = binding.repository_identity
        if identity is not None:
            return (identity.provider, self._canonical_endpoint(identity.endpoint), identity.account)
        return ("legacy", binding.repo, binding.account)

    def _is_read_backed_off(self, binding: NativeObservationBinding) -> bool:
        return self._is_ado_cooled_down(binding) or self._read_pacing.is_backed_off(self._read_bucket(binding))

    def _record_read_outcome(
        self, binding: NativeObservationBinding, *, succeeded: bool,
        pr_keys: Iterable[tuple[str, int]] = (),
    ) -> None:
        self._read_pacing.record_outcome(self._read_bucket(binding), succeeded=succeeded, pr_keys=pr_keys)

    def _pace_native_read(
        self, binding: NativeObservationBinding, *, stopped: threading.Event,
        expires_at: int, checkpoint: Callable[[], None] | None,
    ) -> bool:
        return self._read_pacing.wait_for_slot(
            self._read_bucket(binding),
            stopped=stopped,
            check_authority=lambda: self.store.check_current(expires_at, checkpoint),
            is_cooled_down=lambda: self._is_ado_cooled_down(binding),
        )

    def _scope_id(self, key: TargetKey) -> str:
        binding = self.bindings.get(key[:2])
        if (
            binding is not None and binding.snapshot_batch is not None
            and binding.repository_identity is not None
            and binding.repository_identity.provider == "github"
        ):
            from .snapshot_batch_state import scope
            return "batch:" + scope(binding.repository_identity)
        return f"binding:{key[0]}\0{key[1]}"

    def _select_window(
        self, all_keys: list[TargetKey], cursor: int, limit: int,
        resume: dict[str, TargetKey],
    ) -> tuple[list[TargetKey], list[TargetKey], int]:
        return _select_window_impl(all_keys, cursor, limit, resume, self._scope_id)

    def _advance_window(
        self, all_keys: list[TargetKey], rotated: list[TargetKey], window: list[TargetKey],
        start: int, completed_keys: set[TargetKey], deferred_keys: set[TargetKey],
        completed_count: int, resume: dict[str, TargetKey],
    ) -> int:
        return _advance_window_impl(
            all_keys, rotated, window, start, completed_keys, deferred_keys,
            completed_count, resume, self._scope_id,
        )

    def _consume(
        self, targets: Iterable[ObservationTarget], *, expires_at: int, checkpoint: Checkpoint | None,
        cache_keys: Collection[TargetKey] = frozenset(),
        on_read: Callable[[ObservationTarget, PRSnapshot | None], None] | None = None,
        on_read_batch: Callable[[list[tuple[ObservationTarget, PRSnapshot | None]]], None] | None = None,
        member_keys: Collection[TargetKey] = frozenset(),
        deferred_scopes: set[str] | None = None,
        deferred_keys: set[TargetKey] | None = None,
    ) -> Document:
        authority: Authority = {"expires_at": expires_at, "checkpoint": checkpoint}
        if self.store.github_snapshot_batches:
            from .snapshot_batch_observer import consume
            if member_keys and any(binding.snapshot_batch is not None for binding in self.bindings.values()):
                if deferred_scopes is not None or deferred_keys is not None:
                    return consume(
                        self, targets, cache_keys=cache_keys, member_keys=member_keys,
                        on_read=on_read, on_read_batch=on_read_batch,
                        deferred_scopes=deferred_scopes,
                        deferred_keys=deferred_keys, **authority,
                    )
                return consume(
                    self, targets, cache_keys=cache_keys, member_keys=member_keys,
                    on_read=on_read, on_read_batch=on_read_batch, **authority,
                )
            if deferred_scopes is not None or deferred_keys is not None:
                return consume(
                    self, targets, cache_keys=cache_keys, on_read=on_read,
                    on_read_batch=on_read_batch,
                    deferred_scopes=deferred_scopes, deferred_keys=deferred_keys,
                    **authority,
                )
            return consume(
                self, targets, cache_keys=cache_keys, on_read=on_read,
                on_read_batch=on_read_batch, **authority,
            )
        targets = iter(targets)
        observed = unbound = 0
        unavailable = 0
        pending: dict[Future[PRSnapshot | None | object], ObservationTarget] = {}
        exhausted = False
        stopped = threading.Event()
        concurrency = _MAX_READS if self.native_read_concurrency is None else self.native_read_concurrency
        # Joining the executor retains cycle/writer custody even after authority
        # loss; cancelling a Future is not proof that its native read settled.
        readers = ThreadPoolExecutor(max_workers=concurrency)
        next_sweep = 0.0
        try:
            while pending or not exhausted:
                self.store.check_current(expires_at, checkpoint)
                now_mono = time.monotonic()
                if now_mono >= next_sweep:
                    result = self._disk_call(lambda: self.store.sweep_timeouts(**authority), **authority) if (
                        pending
                    ) else self.store.sweep_timeouts(**authority)
                    if result["status"] == "uncertain":
                        return result
                    next_sweep = now_mono + 0.5
                while not exhausted and len(pending) < concurrency:
                    self.store.check_current(expires_at, checkpoint)
                    target = next(targets, None)
                    if target is None:
                        exhausted = True
                        break
                    binding = self.bindings.get((target.account, target.repo))
                    if binding is None:
                        unbound += 1
                        continue
                    if self._is_read_backed_off(binding):
                        if deferred_keys is not None:
                            deferred_keys.add((target.account, target.repo, target.number))
                        else:
                            unavailable += 1
                        continue
                    if (target.account, target.repo, target.number) not in cache_keys:
                        waiting = target
                        target = self._disk_call(lambda: self.store.waiting_target(waiting, **authority), **authority)
                    if target is not None:
                        future = readers.submit(
                            self._read_with_defer, target, binding, stopped=stopped, **authority,
                        )
                        pending[future] = target
                if not pending:
                    continue
                done, _ = wait(pending, timeout=_CHECK_INTERVAL, return_when=FIRST_COMPLETED)
                for future in done:
                    target = pending.pop(future)
                    self.store.check_current(expires_at, checkpoint)
                    raw_snapshot = future.result()
                    if raw_snapshot is _READ_DEFERRED:
                        if deferred_keys is not None:
                            deferred_keys.add((target.account, target.repo, target.number))
                        else:
                            unavailable += 1
                        continue
                    snapshot = cast(PRSnapshot | None, raw_snapshot)
                    if snapshot is None:
                        unavailable += 1
                    else:
                        try:
                            result = self._disk_call(lambda: self.store.observe(target, snapshot, **authority),
                                                     **authority) if (
                                target.registration_ids or target.retention_epoch is not None
                            ) else {"status": "observed"}
                        except ReplayEventTooLarge:
                            unavailable += 1
                        else:
                            if result["status"] == "uncertain":
                                return result
                            observed += 1
                    if on_read is not None:
                        on_read(target, snapshot)
                    result = self._disk_call(lambda: self.store.sweep_timeouts(**authority), **authority)
                    if result["status"] == "uncertain":
                        return result
        finally:
            stopped.set()
            readers.shutdown(wait=True, cancel_futures=True)
        self.store.check_current(expires_at, checkpoint)
        return {
            "status": "observed", "observed": observed,
            "unavailable": unavailable, "unbound": unbound,
        }

    def _read_with_defer(
        self, target: ObservationTarget, binding: NativeObservationBinding, *,
        stopped: threading.Event, expires_at: int, checkpoint: Callable[[], None] | None,
    ) -> PRSnapshot | None | object:
        if stopped.is_set():
            return _READ_DEFERRED
        self.store.check_current(expires_at, checkpoint)
        if self._is_read_backed_off(binding) or not self._pace_native_read(
            binding, stopped=stopped, expires_at=expires_at, checkpoint=checkpoint,
        ) or self._is_read_backed_off(binding):
            return _READ_DEFERRED
        lane = self._allowance.classify((target.account, target.repo, target.number))

        def check() -> None:
            self.store.check_current(expires_at, checkpoint)

        selected, _ = self._allowance.authorize(binding, lane, checkpoint=check)
        if selected is None:
            return _READ_DEFERRED
        try:
            from .snapshot_batch_observer import allowed
            if not allowed(self, binding, expires_at=expires_at, checkpoint=checkpoint):
                return _READ_DEFERRED
            configuration: _SnapshotConfig = (
                {"config_file": binding.inventory_config} if binding.inventory_config else {}
            )
            snapshot = fetch_snapshot(
                target.repo, target.number, binding.command,
                prefix=list(binding.prefix) if binding.prefix is not None else None,
                credential_command=(
                    list(selected.credential_command)
                    if selected.credential_command is not None else None
                ),
                **configuration,
            )
            if snapshot is not None and binding.repository_identity is not None:
                cast(Callable[[PRSnapshot, RepositoryIdentity, int], Document], validate_identity)(
                    snapshot, binding.repository_identity, target.number,
                )
            if not stopped.is_set():
                self._record_read_outcome(
                    binding, succeeded=(snapshot is not None), pr_keys=((target.repo, target.number),),
                )
            return snapshot
        except ValueError:
            if not stopped.is_set():
                # A scalar operation can acquire more than one credential.
                # A local hold partway through must not back off the inventory lane.
                if binding.read_allowance is not None and self._allowance.authorize(
                    binding, lane, checkpoint=check,
                )[0] is None:
                    return _READ_DEFERRED
                self._record_read_outcome(
                    binding, succeeded=False, pr_keys=((target.repo, target.number),),
                )
            return None

    def _read(
        self, target: ObservationTarget, binding: NativeObservationBinding, *,
        stopped: threading.Event, expires_at: int, checkpoint: Callable[[], None] | None,
    ) -> PRSnapshot | None:
        outcome = self._read_with_defer(
            target, binding, stopped=stopped, expires_at=expires_at, checkpoint=checkpoint,
        )
        return None if outcome is _READ_DEFERRED else cast(PRSnapshot | None, outcome)
