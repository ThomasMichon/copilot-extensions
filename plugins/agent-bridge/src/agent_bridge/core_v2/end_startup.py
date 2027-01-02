"""Reconcile abandoned exact-end preparation before normal Host reattachment."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TYPE_CHECKING

from agent_bridge.committed_cleanup import run_held

from .actor_types import SessionSnapshot, SessionState
from .end_retirement import deleting_records, end_stop_scope, persist_fence, read_fence, registry_nowait, wake_released_end_drains
from .operations import OperationRecord, OperationStatus, OperationStore
from .session_lineage import unresolved_launch_origin
from .transports import LaunchOriginUnconfirmed, TransportUnavailableError

if TYPE_CHECKING:
    from agent_bridge.db import Database
    from agent_bridge.db_end_retirement import EndRecoveryWriteGuard

    from .facade import CoreV2SessionFacade
    from .session_view import CoreV2SessionRecord

log = logging.getLogger("agent-bridge.core-v2.resume")
_StartupIncarnation = tuple[float, str, str | None]


def dormant_startup_session(record: CoreV2SessionRecord) -> bool:
    return record.state is SessionState.STOPPED and not record.background_recovery_enabled


async def reattach_startup_v2(
    facade: CoreV2SessionFacade, *, remaining: Callable[[], float], claim_hosts: bool,
    recover_exact_ends: bool,
    exact_end_write_guard: EndRecoveryWriteGuard | None = None,
) -> int:
    from agent_bridge.placement_resume import v2_resume_placement_guard
    from .adopted_reconcile import (
        complete_reattached_host_adoption, inspect_adopted_hosts_due, record_v2_reattach_outcomes,
    )

    records = facade._registry.list_all()
    mark_startup_receipt_debt(facade, records)
    dormant_ends: dict[str, _StartupIncarnation] = facade.__dict__.setdefault("_dormant_startup_ends", {})
    dormant_ends.update({
        record.session_id: _receipt_incarnation(record) for record in records
        if dormant_startup_session(record) and record.exact_end_phase == "stopping"
    })
    if not records:
        return 0
    stop_seqs = {record.session_id: facade._stop_seqs().get(record.session_id, 0) for record in records}
    preparations, receipt_sessions = await asyncio.gather(
        startup_end_candidates(facade, records, timeout=remaining()),
        startup_receipt_sessions(facade, records, timeout=remaining()),
    )
    dormant_receipts: set[str] = facade.__dict__.setdefault("_dormant_startup_receipts", set())
    if receipt_sessions is None:
        dormant_receipts.update(record.session_id for record in records if dormant_startup_session(record))
        receipt_sessions = set()
    dormant_receipts.update(receipt_sessions)
    dormant_ends.update({
        record.session_id: _receipt_incarnation(record) for record in records
        if dormant_startup_session(record) and record.exact_end_phase in (None, "stopping")
        and (preparations is None or record.session_id in preparations)
    })
    if preparations is None:
        record_v2_reattach_outcomes(facade, {}, [(record.session_id, False) for record in records])
        return 0
    eligible_states: dict[str, SessionState] = {}

    dormant = dormant_startup_session

    def current(sid: str) -> CoreV2SessionRecord | None:
        if (
            facade._closed or facade._stop_seqs().get(sid, 0) != stop_seqs[sid]
            or facade._is_stopping(sid) or facade._is_starting(sid)
        ):
            return None
        return facade._registry.get(sid)

    def fresh(record: CoreV2SessionRecord) -> CoreV2SessionRecord | None:
        new = current(record.session_id)
        if (
            new is None or new.created_at != record.created_at
            or new.venue_id != record.venue_id or new.launch_id != record.launch_id
        ):
            return None
        return new

    async def attach(record: CoreV2SessionRecord) -> bool:
        sid = record.session_id
        actor = await asyncio.wait_for(facade._ensure_actor_for_record(record), max(0.0, remaining()))
        if (checked := fresh(record)) is None or dormant(checked):
            return False

        async def try_current() -> SessionSnapshot | None:
            candidate = fresh(record)
            if candidate is None or dormant(candidate):
                return None
            return await actor.try_reattach(background_retry=False)

        guard = v2_resume_placement_guard(facade, checked, actor=actor) if claim_hosts else contextlib.nullcontext()
        with guard:
            snap = await asyncio.wait_for(try_current(), max(0.0, remaining()))
            if snap is None:
                candidate = fresh(record)
                if (
                    candidate is not None and not dormant(candidate)
                    and actor.last_reattach_absent and actor.snapshot().state is SessionState.STOPPED
                    and facade._engine.get_actor(sid) is actor
                ):
                    facade._event_log_for(sid).append("host_child_retired", {"reason": "host_absent"})
                    facade._reattach_pending.discard(sid)
                    facade._adopted_hosts.discard(sid)
                if unresolved_launch_origin(facade._registry, sid) is not None:
                    raise LaunchOriginUnconfirmed("launch-origin-unconfirmed")
                raise TransportUnavailableError("session-host-not-reattached")
            driver = actor.driver
            acp_sid, _ = await complete_reattached_host_adoption(
                facade, sid, actor, checked.acp_session_id, timeout=remaining(), expected_stop_seq=stop_seqs[sid],
            )
            if current(sid) is None or facade._engine.get_actor(sid) is not actor or actor.driver is not driver:
                return False
            facade._sync_record(actor.snapshot(), acp_session_id=acp_sid)
        return True

    async def reattach_one(record: CoreV2SessionRecord) -> bool:
        sid = record.session_id
        try:
            if (checked := fresh(record)) is None:
                return False
            if checked.exact_end_phase is not None or sid in preparations:
                if not claim_hosts or not recover_exact_ends:
                    return False
                if await wait_startup_end_record(
                    facade, checked, timeout=min(1.0, remaining()), write_guard=exact_end_write_guard,
                ) is None:
                    return False
                if (checked := fresh(checked)) is None:
                    return False
            if dormant(checked):
                if sid not in receipt_sessions:
                    return False
            else:
                eligible_states[sid] = checked.state
                facade._reattach_pending.add(sid)
            async with reattach_admission(facade, checked, timeout=remaining()) as allowed:
                candidate = fresh(checked)
                if not allowed or candidate is None or (dormant(candidate) and sid not in receipt_sessions):
                    return False
                receipt_candidate = candidate
                was_dormant = dormant(receipt_candidate)

                def receipt_is_current() -> bool:
                    updated = fresh(receipt_candidate)
                    return updated is not None and dormant(updated) == was_dormant

                reconciled = await reconcile_startup_receipts(
                    facade, candidate, restore_progress=not was_dormant, timeout=remaining(),
                    is_current=receipt_is_current,
                )
                if reconciled and was_dormant:
                    dormant_receipts.discard(sid)
                if not reconciled or was_dormant or not await attach(candidate):
                    return False
            if (candidate := current(sid)) is None or dormant(candidate):
                return False
            facade._schedule_pending_drain(sid)
            facade._schedule_managed_message_drain(sid)
            return True
        except Exception as exc:
            log.debug("v2 reattach failed for %s: %s", sid, exc)
            return False

    outcomes = await asyncio.gather(*(reattach_one(rec) for rec in records), return_exceptions=True)
    record_v2_reattach_outcomes(
        facade, eligible_states, [(rec.session_id, item is True) for rec, item in zip(records, outcomes, strict=True)],
    )
    reattached = sum(1 for item in outcomes if item is True)
    if reattached and (budget := remaining()) > 0.0:
        for sid in await inspect_adopted_hosts_due(facade, budget_seconds=budget):
            facade._schedule_pending_drain(sid)
            facade._schedule_managed_message_drain(sid)
    return reattached


async def startup_end_candidates(
    facade: CoreV2SessionFacade, records: list[CoreV2SessionRecord], *, timeout: float,
) -> set[str] | None:
    scopes = {
        end_stop_scope(record.session_id, internal=internal): record.session_id
        for record in records for internal in (False, True)
    }
    if not scopes:
        return set()
    coordinator = facade._engine._coordinator
    try:
        preparing = await asyncio.wait_for(
            coordinator._run_store(coordinator._store.pending_end_preparation_scopes, list(scopes)),
            max(0.0, timeout),
        )
    except Exception:
        log.warning("Exact end preparation census deferred at startup", exc_info=True)
        return None
    return {scopes[scope] for scope in preparing}


async def startup_receipt_sessions(
    facade: CoreV2SessionFacade, records: list[CoreV2SessionRecord], *, timeout: float,
) -> set[str] | None:
    dormant = [rec.session_id for rec in records if dormant_startup_session(rec)]
    if not dormant:
        return set()
    if timeout <= 0.0:
        return None

    def pending() -> set[str]:
        registry = facade._registry
        with registry._lock:
            rows = registry._conn.execute(
                "SELECT DISTINCT t.session_id FROM json_each(?) wanted JOIN v2_turns t "
                "ON t.session_id = wanted.value AND t.status IN ('pending_receipt', 'admitted', 'dispatched')",
                (json.dumps(dormant),),
            ).fetchall()
        return {str(row[0]) for row in rows}

    coordinator = facade._engine._coordinator
    try:
        return await asyncio.wait_for(coordinator._run_store(pending), timeout)
    except Exception:
        log.warning("Dormant receipt census deferred at startup", exc_info=True)
        return None


@contextlib.asynccontextmanager
async def retirement_safe_reattach(
    facade: CoreV2SessionFacade, record: CoreV2SessionRecord, *, prepare: bool, timeout: float,
) -> AsyncIterator[bool]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    if prepare:
        recovered = await wait_startup_end_record(facade, record, timeout=deadline - loop.time())
        if recovered is None:
            yield False
            return
        record = recovered
    async with reattach_admission(facade, record, timeout=deadline - loop.time()) as allowed:
        yield allowed


@contextlib.asynccontextmanager
async def reattach_admission(
    facade: CoreV2SessionFacade, record: CoreV2SessionRecord, *, timeout: float,
) -> AsyncIterator[bool]:
    """Interlock startup and heartbeat attach with another process's exact-stop preparation."""
    from .reattach_lease import lease_identity, reattach_lease
    from .stop_forward_custody import capture_reattach_owner

    if timeout <= 0 or facade._closed:
        yield False
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    sid = record.session_id
    scope, alternate = end_stop_scope(sid, internal=False), end_stop_scope(sid, internal=True)
    coordinator = facade._engine._coordinator
    store = coordinator._store
    owner = uuid.uuid4().hex
    ready: asyncio.Future[bool] = loop.create_future()
    release = asyncio.Event()
    leased: list[int] | None = None

    def reserve() -> bool:
        birth = capture_reattach_owner(record.venue_id)
        if birth is None or facade._end_assignment_held(sid):
            return False
        if leased is not None:
            birth["lease"] = leased
        return store.reserve_reattach_admission(
            scope=scope, alternate=alternate, owner=owner, birth=birth,
        )

    def still_eligible() -> bool:
        fresh = facade._registry.get(sid)
        return (
            fresh is not None and fresh.created_at == record.created_at
            and fresh.launch_id == record.launch_id and fresh.venue_id == record.venue_id
            and not facade._end_assignment_held(sid)
        )

    async def hold_admission() -> None:
        nonlocal leased
        lease = None
        try:
            lease = reattach_lease(store._db_path, store.owner_store_identity, scope)
            if lease is not None:
                lease.acquire()
                leased = lease_identity(lease)
            reserved, interrupted = await run_held(lambda: coordinator._run_store(reserve), "exact-reattach-admission")
            if not interrupted and reserved and not release.is_set() and loop.time() < deadline:
                ready.set_result(await coordinator._run_store(still_eligible))
                await release.wait()
        except Exception:
            log.warning("Exact reattach admission deferred for %s", sid, exc_info=True)
        finally:
            if not ready.done():
                ready.set_result(False)
            try:
                await run_held(
                    lambda: coordinator._run_store(store.finish_reattach_admission, scope=scope, owner=owner),
                    "exact-reattach-admission-release",
                )
            finally:
                if lease is not None:
                    lease.release()

    # A timed-out caller must never attach; its worker still owes any late lease release.
    workers: set[asyncio.Task[None]] = facade.__dict__.setdefault("_reattach_admission_workers", set())
    worker = asyncio.create_task(hold_admission())
    workers.add(worker)
    worker.add_done_callback(workers.discard)
    try:
        try:
            allowed = await asyncio.wait_for(asyncio.shield(ready), max(0.0, deadline - loop.time()))
        except asyncio.TimeoutError:
            allowed = False
        yield allowed and not facade._closed and loop.time() < deadline
    finally:
        release.set()
        if ready.done():
            await asyncio.wait({worker}, timeout=max(0.0, deadline - loop.time()))


def _receipt_incarnation(record: CoreV2SessionRecord) -> _StartupIncarnation:
    return record.created_at, record.venue_id, record.launch_id


def mark_startup_receipt_debt(facade: CoreV2SessionFacade, records: list[CoreV2SessionRecord]) -> None:
    facade.__dict__.setdefault(
        "_startup_receipt_debt", {record.session_id: _receipt_incarnation(record) for record in records},
    )


def startup_receipts_owed(facade: CoreV2SessionFacade, record: CoreV2SessionRecord) -> bool:
    debt: dict[str, _StartupIncarnation] = facade.__dict__.get("_startup_receipt_debt", {})
    return debt.get(record.session_id) == _receipt_incarnation(record)


async def reconcile_startup_receipts_locked(
    facade: CoreV2SessionFacade, record: CoreV2SessionRecord, *, restore_progress: bool, timeout: float,
    is_current: Callable[[], bool],
) -> bool:
    """Reconcile the initial receipt debt while reattach and the local turn lock are held."""
    from agent_bridge.session_host.index_writer import held_wait

    from .startup_receipt_io import _read_plan, apply_before_deadline

    if timeout <= 0 or facade._closed or not is_current():
        return False
    if not startup_receipts_owed(facade, record):
        try:
            return not await asyncio.wait_for(facade._engine._coordinator._run_store(
                facade._end_assignment_held, record.session_id,
            ), timeout) and is_current()
        except (TimeoutError, OSError, sqlite3.Error):
            return False
    deadline, sid = time.monotonic() + timeout, record.session_id
    try:
        plan = await asyncio.wait_for(facade._engine._coordinator._run_store(
            _read_plan, facade, record, deadline, facade._event_logs.get(sid),
            dict(facade._progress.get(sid, {})) if restore_progress else None,
        ), timeout)
    except (TimeoutError, OSError, sqlite3.Error):
        return False
    if plan is None or facade._closed or not is_current():
        return False
    interrupted = False
    if plan.changes:
        gate = facade._registry.turn_retirement_gate
        if gate.locked() or time.monotonic() >= deadline:
            return False
        async with gate:
            settled, interrupted = await apply_before_deadline(facade, record, plan, deadline)
        if not settled:
            if interrupted:
                raise asyncio.CancelledError
            return False
    current = not facade._closed and is_current()
    if startup_receipts_owed(facade, record):
        facade.__dict__["_startup_receipt_debt"].pop(sid, None)
    if current and plan.progress is not None:
        facade._progress[sid] = plan.progress
    unknown = [change for change in plan.changes if change.outcome == "unknown_interrupted"]
    if current and unknown and plan.log is not None:
        event_log = facade._event_logs.setdefault(sid, plan.log)

        def append_diagnostics() -> None:
            with facade._engine._store.end_writer_admission():
                for change in unknown:
                    event_log.append("turn_recovery_unknown", {"turn_index": change.index, "dedup_key": change.key})

        outcome, cancelled = await held_wait(append_diagnostics)
        interrupted |= cancelled
        if not outcome.cancelled() and outcome.exception() is not None:
            log.warning("Startup receipt diagnostics were not retained for %s", sid, exc_info=outcome.exception())
    if interrupted:
        raise asyncio.CancelledError
    return current


async def reconcile_startup_receipts(
    facade: CoreV2SessionFacade, record: CoreV2SessionRecord, *, restore_progress: bool, timeout: float,
    is_current: Callable[[], bool],
) -> bool:
    """Reconcile startup receipts under both the caller's lease and the local turn lock."""
    lock = facade._turn_lock_for(record.session_id)
    if timeout <= 0 or lock.locked():
        return False

    async with lock:
        return await reconcile_startup_receipts_locked(
            facade, record, restore_progress=restore_progress, timeout=timeout, is_current=is_current,
        )


async def require_startup_receipts_before_resume(
    facade: CoreV2SessionFacade, record: CoreV2SessionRecord, *, stop_seq: int,
) -> None:
    if not startup_receipts_owed(facade, record):
        return
    loop = asyncio.get_running_loop()
    deadline, sid = loop.time() + 1.0, record.session_id

    def is_current() -> bool:
        candidate = facade._registry.get(sid)
        return (
            candidate is not None and _receipt_incarnation(candidate) == _receipt_incarnation(record)
            and facade._stop_seqs().get(sid, 0) == stop_seq and not facade._is_stopping(sid)
        )

    async with reattach_admission(facade, record, timeout=deadline - loop.time()) as allowed:
        if allowed and await reconcile_startup_receipts(
            facade, record, restore_progress=True, timeout=deadline - loop.time(), is_current=is_current,
        ):
            return
    raise TransportUnavailableError("session-startup-receipts-pending")


async def retry_dormant_startup_receipts(facade: CoreV2SessionFacade, *, timeout: float = .25) -> None:
    """Settle deferred startup receipts without giving dormant sessions an attach path."""
    pending: set[str] = facade.__dict__.get("_dormant_startup_receipts", set())
    if not pending:
        return
    debt: dict[str, tuple[float, str, str | None]] = facade.__dict__.get("_startup_receipt_debt", {})
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    candidates: dict[str, tuple[CoreV2SessionRecord, int]] = {}
    for sid in tuple(pending):
        record = facade._registry.get(sid)
        if record is None or not dormant_startup_session(record) or debt.get(sid) != _receipt_incarnation(record):
            pending.discard(sid)
        else:
            candidates[sid] = record, facade._stop_seqs().get(sid, 0)
    receipt_sessions = await startup_receipt_sessions(
        facade, [record for record, _ in candidates.values()], timeout=deadline - loop.time(),
    )
    if receipt_sessions is None:
        return
    pending.difference_update(candidates.keys() - receipt_sessions)

    async def retry(record: CoreV2SessionRecord, seq: int) -> None:
        sid = record.session_id

        def current() -> bool:
            fresh = facade._registry.get(sid)
            return (
                fresh is not None and _receipt_incarnation(fresh) == _receipt_incarnation(record)
                and dormant_startup_session(fresh)
                and facade._stop_seqs().get(sid, 0) == seq and not facade._is_stopping(sid)
                and not facade._is_starting(sid) and not facade._is_draining()
            )

        if not current() or facade._turn_lock_for(sid).locked():
            return
        async with reattach_admission(facade, record, timeout=deadline - loop.time()) as allowed:
            if allowed and await reconcile_startup_receipts(
                facade, record, restore_progress=False, timeout=deadline - loop.time(), is_current=current,
            ):
                pending.discard(sid)

    await asyncio.gather(
        *(retry(*candidates[sid]) for sid in receipt_sessions),
        return_exceptions=True,
    )


async def wait_startup_end_record(
    facade: CoreV2SessionFacade, record: CoreV2SessionRecord, *, timeout: float,
    write_guard: EndRecoveryWriteGuard | None = None,
    expected_dormant: _StartupIncarnation | None = None,
) -> CoreV2SessionRecord | None:
    if facade._closed or timeout <= 0:
        raise TransportUnavailableError("session-end-startup-recovery-deferred")
    sid = record.session_id
    write_guard = write_guard or facade._exact_end_recovery_guard
    workers: dict[str, tuple[EndRecoveryWriteGuard | None, asyncio.Task[tuple[CoreV2SessionRecord | None] | None]]]
    workers = facade.__dict__.setdefault("_startup_end_workers", {})
    entry = workers.get(sid)
    if entry is None:
        worker = asyncio.create_task(_prepare(facade, sid, write_guard=write_guard, expected_dormant=expected_dormant))
        workers[sid] = (write_guard, worker)
        worker.add_done_callback(lambda _: workers.pop(sid, None))
    else:
        prior_guard, worker = entry
        if prior_guard is not write_guard:
            raise TransportUnavailableError("session-end-startup-recovery-deferred")
    outcome = await asyncio.wait_for(asyncio.shield(worker), timeout)
    if outcome is None:
        raise TransportUnavailableError("session-end-startup-recovery-deferred")
    return outcome[0]


async def retry_dormant_startup_ends(facade: CoreV2SessionFacade, write_guard: EndRecoveryWriteGuard) -> None:
    """Retry one deferred startup preparation without scanning or attaching retained sessions."""
    pending: dict[str, _StartupIncarnation] = facade.__dict__.get("_dormant_startup_ends", {})
    if not pending or facade._closed:
        return
    loop = asyncio.get_running_loop()
    due, delay = facade.__dict__.get("_dormant_startup_end_backoff", (0.0, 0.0))
    if loop.time() < due:
        return
    sid = next(iter(pending))
    expected = pending.pop(sid)
    pending[sid] = expected
    delay = min(30.0, max(1.0, delay * 2))
    facade.__dict__["_dormant_startup_end_backoff"] = (loop.time() + delay, delay)
    try:
        current = facade._registry.get(sid)
    except (OSError, sqlite3.Error):
        return
    if (
        current is None or _receipt_incarnation(current) != expected
        or not dormant_startup_session(current) or current.exact_end_phase not in (None, "stopping")
    ):
        pending.pop(sid, None)
        return
    if facade._turn_lock_for(sid).locked():
        return
    try:
        outcome = await wait_startup_end_record(
            facade, current, timeout=.25, write_guard=write_guard, expected_dormant=expected,
        )
    except (TimeoutError, TransportUnavailableError):
        return
    if outcome is None or outcome.exact_end_phase != "stopping":
        if await startup_end_candidates(facade, [current], timeout=.25) == set():
            pending.pop(sid, None)
            facade.__dict__.pop("_dormant_startup_end_backoff", None)


async def drain_startup_end_workers(facade: CoreV2SessionFacade) -> None:
    tasks = (
        *(task for _, task in facade.__dict__.get("_startup_end_workers", {}).values()),
        *facade.__dict__.get("_reattach_admission_workers", set()),
    )
    if tasks:
        await asyncio.gather(*(asyncio.shield(task) for task in tasks), return_exceptions=True)


async def _finish_split_end(
    facade: CoreV2SessionFacade, record: CoreV2SessionRecord, still_owner: Callable[[], Awaitable[bool]],
    write_guard: EndRecoveryWriteGuard | None,
) -> None:
    sid = record.session_id
    async with facade._end_turn_scope(sid):
        if not await still_owner() or facade._closed:
            return
        db, current = facade._legacy_db(), facade._registry.get(sid)
        if (
            db is not None and current is not None and current.created_at == record.created_at
            and current.exact_end_phase == "deleting" and db.get_session(sid) is None
        ):
            with registry_nowait(facade._registry), (write_guard or contextlib.nullcontext)():
                facade._complete_end_retirement(sid)


async def recover_startup_end_fences(
    facade: CoreV2SessionFacade, *, timeout: float = 1.0, split_only: bool = False,
    still_owner: Callable[[], Awaitable[bool]] | None = None,
    write_guard: EndRecoveryWriteGuard | None = None,
) -> bool:
    """Revisit exact-end custody without attaching Hosts."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    if split_only:
        if still_owner is None:
            return False
        try:
            candidates = await asyncio.wait_for(
                facade._engine._coordinator._run_store(deleting_records, facade._registry),
                max(0.0, deadline - loop.time()),
            )
            if candidates:
                results = await asyncio.wait_for(asyncio.gather(*(
                    _finish_split_end(facade, rec, still_owner, write_guard) for rec in candidates
                ), return_exceptions=True), max(0.0, deadline - loop.time()))
                if any(isinstance(result, BaseException) for result in results):
                    return False
        except Exception:
            return False
    else:
        records = facade._registry.list_all()
        preparations = await startup_end_candidates(facade, records, timeout=deadline - loop.time())
        if preparations is None:
            return False
        candidates = [rec for rec in records if rec.exact_end_phase is not None or rec.session_id in preparations]
        outcomes = await asyncio.gather(*(
            wait_startup_end_record(facade, rec, timeout=deadline - loop.time(), write_guard=write_guard)
            for rec in candidates
        ), return_exceptions=True)
        if any(isinstance(outcome, BaseException) for outcome in outcomes):
            return False
        preparations = await startup_end_candidates(facade, candidates, timeout=deadline - loop.time())
        if preparations is None or preparations:
            return False
    deleting = [rec.session_id for rec in candidates if rec.exact_end_phase == "deleting"]
    db = facade._legacy_db()
    if not deleting or db is None:
        return True

    def split_is_settled() -> bool:
        return not any(facade._registry.get(sid) is not None and db.get_session(sid) is None for sid in deleting)

    try:
        return await asyncio.wait_for(
            facade._engine._coordinator._run_store(split_is_settled), max(0.0, deadline - loop.time()),
        )
    except Exception:
        return False


def _withdraw_end_hold(db: Database, sid: str, revision: int, write_guard: EndRecoveryWriteGuard | None) -> None:
    if write_guard is None:
        db.withdraw_exact_end_worktree_hold(sid, revision)
    else:
        db.withdraw_exact_end_worktree_hold(sid, revision, write_guard=write_guard)


def _finish_transferred(
    facade: CoreV2SessionFacade, sid: str, op: OperationRecord, owner: str,
    write_guard: EndRecoveryWriteGuard | None = None,
) -> bool:
    db = facade._legacy_db()
    fence = read_fence(facade._registry, sid)
    if fence is not None:
        if db is None or fence.phase != "stopping" or fence.receipt != (op.scope, op.dedup_key):
            return False
        _withdraw_end_hold(db, sid, fence.revision, write_guard)
        if db.exact_end_worktree_held(sid):
            return False
    elif db is not None and db.exact_end_worktree_held(sid):
        return False
    with registry_nowait(facade._registry), (write_guard or contextlib.nullcontext)():
        if fence is not None:
            persist_fence(facade._registry, sid, None, expected_revision=fence.revision)
            if read_fence(facade._registry, sid) is not None:
                return False
        return facade._engine._coordinator._store.clear_end_preparation(
            scope=op.scope, dedup_key=op.dedup_key, owner=owner, route_guard_held=write_guard is not None,
        )


async def retry_transferred_end(
    facade: CoreV2SessionFacade, sid: str, receipt: tuple[str, str],
) -> str | None:
    """Finish cleanup of this exact unsent preparation, taking over only proven orphans."""

    def finish() -> str | None:
        store = facade._engine._coordinator._store
        op = store.get(scope=receipt[0], dedup_key=receipt[1])
        payload = op.result if op is not None else None
        if (
            op is None or op.kind != "end-stop" or op.status is not OperationStatus.PENDING
            or payload is None or "attempted" in payload or "local_teardown" in payload
        ):
            return None
        fence = read_fence(facade._registry, sid)
        if fence is not None and (fence.phase != "stopping" or fence.receipt != receipt):
            return "session-end-preparation-custody-pending"
        current = facade._registry.get(sid)
        guard = facade._exact_end_recovery_guard
        try:
            owner = _claim_dead_preparation(store, op, current.venue_id if current is not None else None, guard)
            if owner is None:
                return None
            if _finish_transferred(facade, sid, op, owner, guard):
                return "session-end-unsent-cleanup-complete; retry the same end"
        except Exception:
            log.warning("Transferred exact-end cleanup deferred for %s", sid, exc_info=True)
        return "session-end-preparation-custody-pending"

    result, interrupted = await run_held(lambda: asyncio.to_thread(finish), "startup-end-cleanup-retry")
    if result is not None:
        facade._sync_actor_end_hold(sid)
        if result == "session-end-unsent-cleanup-complete; retry the same end":
            wake_released_end_drains(facade, sid, released=True)
    if interrupted:
        raise asyncio.CancelledError
    return result


def _claim_dead_preparation(
    store: OperationStore, op: OperationRecord, venue_id: str | None, write_guard: EndRecoveryWriteGuard | None = None,
) -> str | None:
    from .stop_forward_custody import (
        capture_reattach_owner, capture_stop_preparer, reattach_owner_absent, stop_forward_absent,
        stop_preparer_absent, stop_preparer_boot_changed,
    )

    payload = op.result
    if (
        payload is None or type(owner := payload.get("preparing")) is not str
        or "attempted" in payload or "local_teardown" in payload
    ):
        return None
    absence_only = payload.get("absence_only") is True
    if absence_only and (venue_id is None or payload.get("forward_pending") or "forward" in payload):
        return None
    birth = capture_reattach_owner(venue_id) if absence_only and venue_id is not None else capture_stop_preparer()
    if birth is not None and payload.get("recovery") is True and payload.get("preparer") == birth:
        return owner
    absent = reattach_owner_absent if absence_only else stop_preparer_absent
    if not absent(payload.get("preparer")):
        return None
    forward_settled = payload.get("recovery") is True and payload.get("forward_settled") is True
    if payload.get("forward_pending") and not forward_settled:
        forward = payload.get("forward")
        pending = (
            not stop_preparer_boot_changed(payload.get("preparer"))
            if forward is None else not stop_forward_absent(forward)
        )
        if pending:
            return None
    replacement = uuid.uuid4().hex
    if birth is None:
        return None
    with (write_guard or contextlib.nullcontext)():
        return replacement if store.transfer_unsent_end_preparation(
            scope=op.scope, dedup_key=op.dedup_key, owner=owner, replacement=replacement,
            expected=payload, birth=birth, route_guard_held=write_guard is not None,
        ) else None


async def _prepare(
    facade: CoreV2SessionFacade, sid: str, *, write_guard: EndRecoveryWriteGuard | None = None,
    expected_dormant: _StartupIncarnation | None = None,
) -> tuple[CoreV2SessionRecord | None] | None:
    db = facade._legacy_db()
    coordinator = facade._engine._coordinator

    def eligible(record: CoreV2SessionRecord) -> bool:
        return expected_dormant is None or (
            dormant_startup_session(record) and _receipt_incarnation(record) == expected_dormant
            and record.exact_end_phase in (None, "stopping")
        )

    def reopen_if_undispatched() -> CoreV2SessionRecord | None:
        fence = read_fence(facade._registry, sid)
        current = facade._registry.get(sid)
        if current is None or not eligible(current) or (
            expected_dormant is not None and fence is not None and fence.phase != "stopping"
        ):
            return None
        scope, alternate = end_stop_scope(sid, internal=False), end_stop_scope(sid, internal=True)
        if fence is None:
            if db is not None and db.exact_end_worktree_held(sid):
                return None
            for orphan in coordinator._store.read_end_preparations(scope, alternate):
                replacement = _claim_dead_preparation(coordinator._store, orphan, current.venue_id, write_guard)
                if replacement is None or not _finish_transferred(facade, sid, orphan, replacement, write_guard):
                    return None
            return current
        if (
            fence is not None and fence.phase == "stopping"
            and fence.receipt is not None and db is not None and current is not None
        ):
            scope, key = fence.receipt
            if scope in {end_stop_scope(sid, internal=False), end_stop_scope(sid, internal=True)}:
                op = coordinator._store.get(scope=scope, dedup_key=key)
                if (
                    op is not None and op.kind == "end-stop"
                    and op.status is OperationStatus.PENDING
                ):
                    if expected_dormant is not None and (
                        op.result is None or "attempted" in op.result or "local_teardown" in op.result
                    ):
                        return None
                    if op.result is None:
                        if not current.venue_id.startswith("local"):
                            return current
                    else:
                        replacement = _claim_dead_preparation(coordinator._store, op, current.venue_id, write_guard)
                        if replacement is None:
                            return current
                        if _finish_transferred(facade, sid, op, replacement, write_guard):
                            return facade._registry.get(sid)
                        return None
                    _withdraw_end_hold(db, sid, fence.revision, write_guard)
                    if not db.exact_end_worktree_held(sid):
                        with registry_nowait(facade._registry), (write_guard or contextlib.nullcontext)():
                            persist_fence(
                                facade._registry, sid, None, expected_revision=fence.revision,
                            )
        return facade._registry.get(sid)

    async def reopen() -> tuple[CoreV2SessionRecord | None]:
        return (await asyncio.to_thread(reopen_if_undispatched),)

    try:
        async with facade._end_turn_scope(sid):
            if facade._closed:
                return (None,)
            current = facade._registry.get(sid)
            if current is None or not eligible(current):
                return (None,)
            if current.exact_end_phase == "unqualified":
                log.warning("Unqualified exact end retirement for %s", sid)
                return (None,)
            if (
                current.exact_end_phase == "deleting"
                and db is not None and db.get_session(sid) is None
            ):
                with registry_nowait(facade._registry), (write_guard or contextlib.nullcontext)():
                    facade._complete_end_retirement(sid)
                return (None,)
            if current.exact_end_phase not in (None, "stopping") or coordinator.has_pending_end_stop():
                return (current if current.exact_end_phase is not None else None,)
            result, interrupted = await run_held(
                reopen, "startup-end-recovery",
            )
            facade._sync_actor_end_hold(sid)
            if interrupted:
                raise asyncio.CancelledError
            return result
    except Exception:
        log.warning("Exact end recovery deferred for %s", sid, exc_info=True)
        return None
