"""Reconcile abandoned exact-end preparation before normal Host reattachment."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import TYPE_CHECKING

from agent_bridge.committed_cleanup import run_held

from .end_retirement import end_stop_scope, persist_fence, read_fence
from .operations import OperationStatus

if TYPE_CHECKING:
    from .facade import CoreV2SessionFacade
    from .session_view import CoreV2SessionRecord

log = logging.getLogger("agent-bridge.core-v2.resume")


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


async def _prepare(facade: CoreV2SessionFacade, sid: str) -> CoreV2SessionRecord | None:
    db = facade._legacy_db()
    coordinator = facade._engine._coordinator

    def reopen_if_undispatched() -> CoreV2SessionRecord | None:
        from .stop_forward_custody import stop_forward_absent

        fence = read_fence(facade._registry, sid)
        current = facade._registry.get(sid)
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
                    replacement = None
                    if op.result is None:
                        if not current.venue_id.startswith("local"):
                            return current
                    else:
                        owner = op.result.get("preparing")
                        if (
                            type(owner) is not str or "attempted" in op.result
                            or (op.result.get("forward_pending") and not stop_forward_absent(op.result.get("forward")))
                        ):
                            return current
                        replacement = uuid.uuid4().hex
                        if not coordinator._store.transfer_unsent_end_preparation(
                            scope=scope, dedup_key=key, owner=owner, replacement=replacement,
                            expected=op.result,
                        ):
                            return current
                    db.withdraw_exact_end_worktree_hold(sid, fence.revision)
                    if not db.exact_end_worktree_held(sid):
                        persist_fence(
                            facade._registry, sid, None, expected_revision=fence.revision,
                        )
                        if replacement is not None:
                            coordinator._store.clear_end_preparation(
                                scope=scope, dedup_key=key, owner=replacement,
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
            if current.exact_end_phase != "stopping" or coordinator.has_pending_end_stop():
                return current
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
