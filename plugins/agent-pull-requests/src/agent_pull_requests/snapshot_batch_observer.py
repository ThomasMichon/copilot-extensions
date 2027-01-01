"""Batch only the existing observer's already-selected per-PR work."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Collection, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from itertools import groupby
from typing import TYPE_CHECKING

from single_instance_lease import OperationLockedError, OperationOwnershipError

from .filtered_state import Authority, Checkpoint, Document
from .native_command import NativeCommandNotStarted
from .read_allowance import LOCAL_READ_DEFERRED
from .repository_contract import RepositoryIdentity
from .snapshot_batch_native import BatchAdmissionDeferred
from .snapshot_batch_state import BatchAdmission, scope
from .watch_contract import PRSnapshot
from .watch_lock_contention import Stage
from .watch_replay import ObservationTarget, ReplayEventTooLarge

if TYPE_CHECKING:
    from .watch_observer import NativeObservationBinding, ReplayObserver, TargetKey

Read = tuple[ObservationTarget, PRSnapshot | None]
Group = tuple[ObservationTarget, ...]
_LOG = logging.getLogger(__name__)


class _AdmissionWithheld(Exception):
    """Local admission withheld a batch before any native launch."""


def allowed(
    owner: ReplayObserver, binding: NativeObservationBinding, *, expires_at: int,
    checkpoint: Checkpoint | None,
) -> bool:
    identity = binding.repository_identity
    if not owner.store.github_snapshot_batches or identity is None or identity.provider != "github":
        return True
    key = scope(identity)
    is_allowed, stale_eligible = BatchAdmission(owner.store).allowed_with_stale_check(
        key, query=False, expires_at=expires_at, checkpoint=checkpoint,
    )
    if stale_eligible:
        cooldown = owner.store.stale_pending_cooldown_seconds
        assert cooldown is not None
        from .snapshot_batch_recovery import recover_stale_pending
        recover_stale_pending(
            owner.store, key, cooldown_seconds=cooldown,
            expires_at=expires_at, checkpoint=checkpoint,
        )
        return False
    return is_allowed


def _read_outcome(
    owner: ReplayObserver, group: Group, binding: NativeObservationBinding, *,
    stopped: threading.Event, expires_at: int, checkpoint: Checkpoint | None, deadline: float,
    on_deferred: Callable[[Group, bool], None] | None = None,
) -> tuple[list[Read], bool]:
    empty: list[Read] = [(target, None) for target in group]
    if stopped.is_set():
        if on_deferred is not None:
            on_deferred(group, False)
        return empty, True
    if binding.snapshot_batch is None:
        from .read_pacing import READ_DEFERRED
        target = group[0]
        outcome = owner._read_with_defer(
            target, binding, stopped=stopped, expires_at=expires_at, checkpoint=checkpoint,
        )
        if outcome is READ_DEFERRED or outcome is LOCAL_READ_DEFERRED:
            if on_deferred is not None:
                on_deferred(group, outcome is LOCAL_READ_DEFERRED)
            return ([] if outcome is LOCAL_READ_DEFERRED else empty), True
        return [(target, outcome)], False  # type: ignore[list-item]
    identity = binding.repository_identity
    assert identity is not None
    if owner._is_read_backed_off(binding):
        if on_deferred is not None:
            on_deferred(group, False)
        return empty, True
    if not owner._pace_native_read(
        binding, stopped=stopped, expires_at=expires_at, checkpoint=checkpoint,
    ):
        if on_deferred is not None:
            on_deferred(group, False)
        return empty, True
    if owner._is_read_backed_off(binding):
        if on_deferred is not None:
            on_deferred(group, False)
        return empty, True
    admission, key = BatchAdmission(owner.store), scope(identity)
    numbers = tuple(target.number for target in group if 1 <= target.number <= 2_147_483_647)
    if not numbers:
        return empty, False
    operation: str | None = None

    def admitted(native_deadline: float) -> None:
        nonlocal operation
        operation = admission.begin(
            key, expires_at=expires_at, checkpoint=checkpoint, native_deadline=native_deadline,
        )
        if operation is None:
            raise _AdmissionWithheld("provider query admission withheld")

    def check() -> None:
        owner.store.check_current(expires_at, checkpoint)
        if stopped.is_set():
            raise ValueError("snapshot batch cycle stopped")

    def finish(operation: str, backoff: Document | None) -> None:
        try:
            admission.finish(key, operation, backoff, expires_at=expires_at, checkpoint=checkpoint)
        except (OperationLockedError, OperationOwnershipError, OSError, ValueError):
            _LOG.warning("GitHub snapshot batch: stage=settlement reason=not-confirmed")
            raise

    deferred = False
    try:
        from . import snapshot_batch_native
        snapshots, backoff, resolved, deferred = snapshot_batch_native.acquire_outcome(
            binding, numbers, checkpoint=check, deadline=deadline, on_admitted=admitted,
        )
    except _AdmissionWithheld:
        if on_deferred is not None:
            on_deferred(group, False)
        check()
        return empty, True
    except NativeCommandNotStarted:
        if on_deferred is not None:
            on_deferred(group, False)
        if operation is not None:
            admission.cancel_prelaunch(key, operation, expires_at=expires_at, checkpoint=checkpoint)
        check()
        return empty, True
    except BatchAdmissionDeferred as exc:
        if operation is None:
            raise ValueError("native query omitted its durable admission") from None
        finish(operation, None)
        lane = owner._allowance.classify_batch(
            (target.account, target.repo, target.number) for target in group
        )
        owner._allowance.record_deferral(binding, lane, exc.denial)
        finished: list[Read] = []
        unfinished: list[ObservationTarget] = []
        for target in group:
            snapshot = exc.snapshots.get(target.number)
            if target.number in exc.deferred_numbers:
                unfinished.append(target)
            else:
                finished.append((target, snapshot))
        if unfinished and on_deferred is not None:
            on_deferred(tuple(unfinished), True)
        return finished, bool(unfinished)
    except ValueError:
        # No trustworthy result means no proof of the provider's throttle state.
        # Keep the durable pending marker; time, restart and another PR cannot clear it.
        if not stopped.is_set():
            owner._record_read_outcome(
                binding,
                succeeded=False,
                pr_keys=((t.repo, t.number) for t in group),
            )
        check()
        return empty, False
    if deferred and on_deferred is not None:
        on_deferred(group, False)
    if operation is None:
        raise ValueError("native query omitted its durable admission")
    if resolved:
        finish(operation, backoff)
    if not deferred and not stopped.is_set():
        # When a resolved GitHub batch already returned an explicit resource-scoped
        # backoff (e.g. graphql-primary vs shared-secondary), BatchAdmission owns the
        # durable cooldown without conflating GraphQL-only limits with REST inventory.
        if not (resolved and backoff is not None):
            batch_succeeded = resolved and any(
                snap is not None for snap in snapshots.values()
            )
            owner._record_read_outcome(
                binding,
                succeeded=batch_succeeded,
                pr_keys=((t.repo, t.number) for t in group),
            )
    return [(target, snapshots.get(target.number)) for target in group], deferred


def _read(
    owner: ReplayObserver, group: Group, binding: NativeObservationBinding, *,
    stopped: threading.Event, expires_at: int, checkpoint: Checkpoint | None, deadline: float,
) -> list[Read]:
    reads, _ = _read_outcome(
        owner, group, binding, stopped=stopped, expires_at=expires_at,
        checkpoint=checkpoint, deadline=deadline,
    )
    return reads


def consume(
    owner: ReplayObserver, targets: Iterable[ObservationTarget], *, expires_at: int,
    checkpoint: Checkpoint | None, cache_keys: Collection[TargetKey],
    on_read: Callable[[ObservationTarget, PRSnapshot | None], None] | None,
    on_read_batch: Callable[[list[Read]], None] | None = None,
    member_keys: Collection[TargetKey] = frozenset(),
    deferred_scopes: set[str] | None = None,
    deferred_keys: set[TargetKey] | None = None,
) -> Document:
    authority: Authority = {"expires_at": expires_at, "checkpoint": checkpoint}
    deadline = time.monotonic() + max(0, expires_at - owner.store.clock())
    groups: list[tuple[NativeObservationBinding, list[ObservationTarget]]] = []
    unbound = observed = unavailable = 0
    caller_collects_deferred = deferred_keys is not None
    if deferred_keys is None:
        deferred_keys = set()
    for target in targets:
        binding = owner.bindings.get((target.account, target.repo))
        if binding is None:
            unbound += 1
            continue
        width = 10 if binding.snapshot_batch is not None else 1
        if groups and groups[-1][0] == binding and len(groups[-1][1]) < width:
            groups[-1][1].append(target)
        else:
            groups.append((binding, [target]))
    if member_keys:
        from .snapshot_batch_groups import pack_members
        groups = pack_members(groups, member_keys=member_keys, cache_keys=cache_keys)
    if owner._allowance.batch_size is not None:
        def lane(target: ObservationTarget) -> str:
            return owner._allowance.classify((target.account, target.repo, target.number))

        groups = [
            (binding, list(chunk))
            for binding, targets_by_scope in groups
            for _, chunk in groupby(targets_by_scope, key=lane)
        ]
    pending: dict[Future[tuple[list[Read], bool]], tuple[str | None, int]] = {}
    if deferred_scopes is None:
        deferred_scopes = set()
    deferred_lock = threading.Lock()
    stopped = threading.Event()

    def record_deferred(group_targets: Group, scope_key: str | None) -> None:
        with deferred_lock:
            if scope_key is not None:
                deferred_scopes.add(scope_key)
            for target in group_targets:
                deferred_keys.add((target.account, target.repo, target.number))

    concurrency = owner.native_read_concurrency or 4
    readers = ThreadPoolExecutor(max_workers=concurrency)
    next_sweep = 0.0
    try:
        while groups or pending:
            owner.store.check_current(expires_at, checkpoint)
            busy = {key for key, _size in pending.values() if key is not None}
            index = 0
            while index < len(groups) and len(pending) < concurrency:
                binding, selected = groups[index]
                identity: RepositoryIdentity | None = binding.repository_identity
                key = scope(identity) if identity is not None and identity.provider == "github" else None
                with deferred_lock:
                    skip_deferred = binding.snapshot_batch is not None and key is not None and key in deferred_scopes
                    if skip_deferred:
                        for target in selected:
                            deferred_keys.add((target.account, target.repo, target.number))
                if skip_deferred:
                    groups.pop(index)
                    continue
                if owner._is_read_backed_off(binding):
                    if caller_collects_deferred:
                        record_deferred(tuple(selected), None)
                    else:
                        unavailable += len(selected)
                    groups.pop(index)
                    continue
                if key is not None and key in busy:
                    index += 1
                    continue
                groups.pop(index)
                current: list[ObservationTarget] = []
                for target in selected:
                    refreshed: ObservationTarget | None = target
                    if (target.account, target.repo, target.number) not in cache_keys:
                        waiting = target
                        refreshed = owner._disk_call(
                            Stage.REPLAY_TARGETS,
                            lambda: owner.store.waiting_target(waiting, **authority), **authority,
                        )
                    if refreshed is not None:
                        current.append(refreshed)
                if current:
                    if binding.snapshot_batch is not None and binding.read_allowance is not None:
                        read_class = owner._allowance.classify_batch(
                            (target.account, target.repo, target.number) for target in current
                        )
                        selected_binding, _ = owner._allowance.authorize(
                            binding, read_class,
                            checkpoint=lambda: owner.store.check_current(expires_at, checkpoint),
                            expires_at=expires_at,
                        )
                        if selected_binding is None:
                            if caller_collects_deferred:
                                record_deferred(tuple(current), None)
                            else:
                                unavailable += len(current)
                            continue
                        binding = selected_binding
                    def defer(
                        group_targets: Group, local: bool, *, scope_key: str | None = key,
                    ) -> None:
                        record_deferred(group_targets, None if local else scope_key)

                    future = readers.submit(
                        _read_outcome, owner, tuple(current), binding, stopped=stopped,
                        deadline=deadline,
                        on_deferred=defer,
                        **authority,
                    )
                    pending[future] = (key, len(current))
                    if key is not None:
                        busy.add(key)
            completed_any = False
            if pending:
                done, _ = wait(pending, timeout=.1, return_when=FIRST_COMPLETED)
                for future in done:
                    completed_any = True
                    scope_key, group_size = pending.pop(future)
                    reads, deferred = future.result()
                    if deferred:
                        if len(reads) < group_size:
                            if not caller_collects_deferred:
                                unavailable += group_size - len(reads)
                        elif caller_collects_deferred:
                            record_deferred(tuple(target for target, _snapshot in reads), scope_key)
                            continue
                        else:
                            unavailable += len(reads)
                            continue
                    for target, snapshot in reads:
                        owner.store.check_current(expires_at, checkpoint)
                        if snapshot is None:
                            unavailable += 1
                        else:
                            observed_snapshot = snapshot
                            try:
                                result = owner._disk_call(
                                    Stage.REPLAY_PUBLISH,
                                    lambda: owner.store.observe(
                                        target, observed_snapshot, **authority
                                    ),
                                    **authority,
                                ) if target.registration_ids or target.retention_epoch is not None else {
                                    "status": "observed",
                                }
                            except ReplayEventTooLarge:
                                unavailable += 1
                            else:
                                if result["status"] == "uncertain":
                                    return result
                                observed += 1
                    if on_read_batch is not None and len(reads) > 1:
                        on_read_batch(reads)
                    elif on_read is not None:
                        for target, snapshot in reads:
                            on_read(target, snapshot)
            now_mono = time.monotonic()
            if completed_any or now_mono >= next_sweep:
                result = owner._disk_call(
                    Stage.REPLAY_SWEEP, lambda: owner.store.sweep_timeouts(**authority), **authority,
                )
                if result["status"] == "uncertain":
                    return result
                next_sweep = now_mono + 0.5
    finally:
        stopped.set()
        readers.shutdown(wait=True, cancel_futures=True)
    owner.store.check_current(expires_at, checkpoint)
    return {
        "status": "observed", "observed": observed, "unavailable": unavailable,
        "unbound": unbound, "deferred_keys": deferred_keys,
    }
