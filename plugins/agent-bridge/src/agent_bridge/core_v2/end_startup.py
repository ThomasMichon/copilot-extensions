"""Reconcile abandoned exact-end preparation before normal Host reattachment."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import TYPE_CHECKING

from agent_bridge.committed_cleanup import run_held

from .end_retirement import end_stop_scope, persist_fence, read_fence
from .operations import OperationRecord, OperationStatus

if TYPE_CHECKING:
    from .facade import CoreV2SessionFacade
    from .session_view import CoreV2SessionRecord

log = logging.getLogger("agent-bridge.core-v2.resume")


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


async def wait_startup_end_record(
    facade: CoreV2SessionFacade, record: CoreV2SessionRecord, *, timeout: float,
) -> CoreV2SessionRecord | None:
    if facade._closed or timeout <= 0:
        return None
    workers: dict[str, asyncio.Task[CoreV2SessionRecord | None]] = facade.__dict__.setdefault(
        "_startup_end_workers", {},
    )
    sid = record.session_id
    if (worker := workers.get(sid)) is None:
        worker = workers[sid] = asyncio.create_task(_prepare(facade, sid))
        worker.add_done_callback(lambda _: workers.pop(sid, None))
    return await asyncio.wait_for(asyncio.shield(worker), timeout)


async def drain_startup_end_workers(facade: CoreV2SessionFacade) -> None:
    tasks = tuple(facade.__dict__.get("_startup_end_workers", {}).values())
    if tasks:
        await asyncio.gather(*(asyncio.shield(task) for task in tasks), return_exceptions=True)


def _finish_transferred(
    facade: CoreV2SessionFacade, sid: str, op: OperationRecord, owner: str,
) -> bool:
    db = facade._legacy_db()
    fence = read_fence(facade._registry, sid)
    if fence is not None:
        if db is None or fence.phase != "stopping" or fence.receipt != (op.scope, op.dedup_key):
            return False
        db.withdraw_exact_end_worktree_hold(sid, fence.revision)
        if db.exact_end_worktree_held(sid):
            return False
        persist_fence(facade._registry, sid, None, expected_revision=fence.revision)
        if read_fence(facade._registry, sid) is not None:
            return False
    elif db is not None and db.exact_end_worktree_held(sid):
        return False
    return facade._engine._coordinator._store.clear_end_preparation(
        scope=op.scope, dedup_key=op.dedup_key, owner=owner,
    )


async def retry_transferred_end(
    facade: CoreV2SessionFacade, sid: str, receipt: tuple[str, str],
) -> str | None:
    """Finish only this process's previously verified startup cleanup."""
    from .stop_forward_custody import capture_stop_preparer

    def finish() -> str | None:
        store = facade._engine._coordinator._store
        op = store.get(scope=receipt[0], dedup_key=receipt[1])
        payload = op.result if op is not None else None
        birth = capture_stop_preparer()
        if (
            op is None or op.kind != "end-stop" or op.status is not OperationStatus.PENDING
            or payload is None or payload.get("recovery") is not True or "attempted" in payload
            or birth is None or payload.get("preparer") != birth or type(owner := payload.get("preparing")) is not str
        ):
            return None
        try:
            if _finish_transferred(facade, sid, op, owner):
                return "session-end-unsent-cleanup-complete; retry the same end"
        except Exception:
            log.warning("Transferred exact-end cleanup deferred for %s", sid, exc_info=True)
        return "session-end-preparation-custody-pending"

    result, interrupted = await run_held(lambda: asyncio.to_thread(finish), "startup-end-cleanup-retry")
    if result is not None:
        facade._sync_actor_end_hold(sid)
    if interrupted:
        raise asyncio.CancelledError
    return result


async def _prepare(facade: CoreV2SessionFacade, sid: str) -> CoreV2SessionRecord | None:
    db = facade._legacy_db()
    coordinator = facade._engine._coordinator

    def claim_dead_preparation(op: OperationRecord) -> str | None:
        from .stop_forward_custody import (
            capture_stop_preparer, stop_forward_absent, stop_preparer_absent, stop_preparer_boot_changed,
        )

        payload = op.result
        if (
            payload is None or type(owner := payload.get("preparing")) is not str
            or "attempted" in payload
        ):
            return None
        birth = capture_stop_preparer()
        if birth is not None and payload.get("recovery") is True and payload.get("preparer") == birth:
            return owner
        if not stop_preparer_absent(payload.get("preparer")):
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
        if birth is None or not coordinator._store.transfer_unsent_end_preparation(
            scope=op.scope, dedup_key=op.dedup_key, owner=owner, replacement=replacement,
            expected=payload, birth=birth,
        ):
            return None
        return replacement

    def reopen_if_undispatched() -> CoreV2SessionRecord | None:
        fence = read_fence(facade._registry, sid)
        current = facade._registry.get(sid)
        if current is None:
            return None
        scope, alternate = end_stop_scope(sid, internal=False), end_stop_scope(sid, internal=True)
        if fence is None:
            if db is not None and db.exact_end_worktree_held(sid):
                return None
            for orphan in coordinator._store.read_end_preparations(scope, alternate):
                replacement = claim_dead_preparation(orphan)
                if replacement is None or not _finish_transferred(facade, sid, orphan, replacement):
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
                    if op.result is None:
                        if not current.venue_id.startswith("local"):
                            return current
                    else:
                        replacement = claim_dead_preparation(op)
                        if replacement is None:
                            return current
                        if _finish_transferred(facade, sid, op, replacement):
                            return facade._registry.get(sid)
                        return None
                    db.withdraw_exact_end_worktree_hold(sid, fence.revision)
                    if not db.exact_end_worktree_held(sid):
                        persist_fence(
                            facade._registry, sid, None, expected_revision=fence.revision,
                        )
        return facade._registry.get(sid)

    try:
        async with facade._end_turn_scope(sid):
            if facade._closed:
                return None
            current = facade._registry.get(sid)
            if current is None:
                return None
            if current.exact_end_phase == "unqualified":
                log.warning("Unqualified exact end retirement for %s", sid)
                return None
            if (
                current.exact_end_phase == "deleting"
                and db is not None and db.get_session(sid) is None
            ):
                facade._complete_end_retirement(sid)
                return None
            if current.exact_end_phase not in (None, "stopping") or coordinator.has_pending_end_stop():
                return current if current.exact_end_phase is not None else None
            result, interrupted = await run_held(
                lambda: asyncio.to_thread(reopen_if_undispatched), "startup-end-recovery",
            )
            facade._sync_actor_end_hold(sid)
            if interrupted:
                raise asyncio.CancelledError
            return result
    except Exception:
        log.warning("Exact end recovery deferred for %s", sid, exc_info=True)
        return None
