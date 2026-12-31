"""Teardown, detach, and shutdown mixin for ``SessionActor``."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from .actor_types import (
    SessionSnapshot,
    SessionState,
    SessionStoppedError,
    cancel_and_drain,
    invoke_driver_interrupt,
)
from .operations import OperationStatus
from .transports import TransportUnavailableError, select_registration

if TYPE_CHECKING:
    from .actor import SessionActor


class _SessionActorLifecycleMixin:
    """Stop, detach, conditional idle-stop, and shutdown operations for ``SessionActor``."""

    def _require_unbound_end(self) -> None:
        actor = cast("SessionActor", self)
        if (
            actor._registration is not None or actor._driver is not None
            or actor._launch_id is not None or actor._ensure_lock.locked()
        ):
            raise TransportUnavailableError("session-end-target-unconfirmed")

    async def _verify_unbound_end_absence(self, *, remember: bool = True) -> None:
        actor = cast("SessionActor", self)
        actor._require_unbound_end()
        if not (actor._confirmed_stopped or actor.last_reattach_absent or actor.snapshot().state is SessionState.STOPPED):
            raise TransportUnavailableError("session-end-target-unconfirmed")
        if await actor._transport.list_registrations(actor.session_id):
            raise TransportUnavailableError("session-end-target-unconfirmed")
        actor._require_unbound_end()
        if remember:
            actor._confirmed_stopped = True

    async def _reconcile_ended_launch(self, launch_id: str) -> SessionSnapshot:
        """Recover a stopped launch witness without adopting or stopping a replacement."""
        actor = cast("SessionActor", self)

        def verify() -> None:
            if (
                actor._launch_id != launch_id or actor._registration is not None or actor._driver is not None
                or actor._ensure_lock.locked() or actor.is_starting or actor.is_stopping
            ):
                raise TransportUnavailableError("session-end-launch-changed")

        async with actor._stop_lock:
            verify()
            if await actor._transport.list_registrations(actor.session_id):
                raise TransportUnavailableError("session-end-launch-changed")
            verify()
            actor._launch_id, actor._state = None, SessionState.STOPPED
            actor._confirmed_stopped = True
            return actor.snapshot()

    async def stop(
        self, *, dedup_key: str | None = None, retry_failed: bool = False, require_absent: bool = False,
    ) -> SessionSnapshot:
        """Idempotently stop the SessionHost and transition to ``STOPPED``."""
        actor = cast("SessionActor", self)
        if actor._closing:
            raise RuntimeError(f"SessionActor {actor.session_id!r} is shutting down")

        async def _do_stop() -> dict[str, Any]:
            if require_absent:
                await actor._verify_unbound_end_absence()
            snap = await actor._stop_impl(**({"require_absent": True} if require_absent else {}))
            return {"session_id": snap.session_id, "state": snap.state.value}

        if dedup_key is not None:
            res = await actor._coordinator.run(
                scope=f"session:{actor.session_id}",
                dedup_key=dedup_key,
                kind="stop",
                payload={},
                fn=_do_stop,
                retry_failed=retry_failed,
            )
            if res.record.status is OperationStatus.FAILED:
                raise RuntimeError(res.record.error or "stop failed")
            if not res.executed and res.record.status is OperationStatus.PENDING:
                async def _recover_pending_stop() -> SessionSnapshot:
                    async with actor._stop_lock:
                        if actor._closing:
                            raise RuntimeError(f"SessionActor {actor.session_id!r} is shutting down")
                        fresh = await actor._coordinator._run_store(
                            actor._coordinator._store.get,
                            scope=f"session:{actor.session_id}",
                            dedup_key=dedup_key,
                        )
                        if fresh is not None and fresh.status is OperationStatus.SUCCEEDED:
                            return actor.snapshot()
                        actor._active_stops += 1
                        actor._stop_settled_event.clear()
                        try:
                            if require_absent:
                                await actor._verify_unbound_end_absence()
                            actor._stop_generation += 1
                            actor._state = SessionState.STOPPED
                            snap = await actor._stop_locked(**({"require_absent": True} if require_absent else {}))
                            if actor._closing:
                                raise RuntimeError(
                                    f"SessionActor {actor.session_id!r} is shutting down"
                                )
                            await actor._coordinator._run_store(
                                actor._coordinator._store.complete,
                                scope=f"session:{actor.session_id}",
                                dedup_key=dedup_key,
                                result={"session_id": snap.session_id, "state": snap.state.value},
                            )
                        finally:
                            actor._active_stops -= 1
                            if not actor.is_stopping:
                                actor._stop_settled_event.set()
                        return actor.snapshot()

                recovery_task: asyncio.Task[SessionSnapshot] = asyncio.create_task(
                    _recover_pending_stop()
                )
                actor._pending_stop_tasks.add(recovery_task)
                recovery_task.add_done_callback(actor._pending_stop_tasks.discard)
                return await recovery_task
            return actor.snapshot()

        if require_absent:
            await actor._verify_unbound_end_absence()
        return await actor._stop_impl(**({"require_absent": True} if require_absent else {}))

    async def detach(self, *, cancel_turn: bool = False, force_cancel: bool = False) -> SessionSnapshot:
        """Detach locally and transition to ``STOPPED`` without reaping the Host."""
        actor = cast("SessionActor", self)
        if actor._closing:
            raise RuntimeError(f"SessionActor {actor.session_id!r} is shutting down")
        actor._active_detaches += 1
        actor._stop_settled_event.clear()
        actor._detach_generation += 1
        try:
            async with actor._stop_lock:
                await actor._cancel_reconnect_task()
                force = bool(force_cancel or actor._reattached_host)
                if cancel_turn and actor._driver is not None and (
                    actor._state is SessionState.RUNNING or force
                ):
                    with contextlib.suppress(Exception):
                        await invoke_driver_interrupt(actor._driver, force=force)
                if actor._drain_task is not None and not actor._drain_task.done():
                    actor._drain_task.cancel()
                    await asyncio.gather(actor._drain_task, return_exceptions=True)
                actor._drain_task = None
                actor._fail_queued(SessionStoppedError(f"Session {actor.session_id!r} stopped"))
                await actor._close_local_connection()
                actor._state = SessionState.STOPPED
                actor._confirmed_stopped = False
                actor._last_reattach_absent = False
        finally:
            actor._active_detaches -= 1
            if not actor.is_stopping:
                actor._stop_settled_event.set()
        return actor.snapshot()

    async def stop_if_idle(
        self,
        *,
        dedup_key: str | None = None,
        retry_failed: bool = False,
        extra_busy_check: Callable[[], bool] | None = None,
        require_absent: bool = False,
    ) -> SessionSnapshot:
        """Atomically verify no running, queued, or pending work exists, then stop."""
        from agent_bridge.session_manager import SessionBusyError

        actor = cast("SessionActor", self)
        if actor._closing:
            raise RuntimeError(f"SessionActor {actor.session_id!r} is shutting down")
        if actor.has_pending_work() or (extra_busy_check is not None and extra_busy_check()):
            raise SessionBusyError(actor.session_id, [])

        actor._active_stops += 1
        actor._stop_settled_event.clear()
        try:
            if dedup_key is not None:

                async def _do_conditional_stop() -> dict[str, Any]:
                    if not require_absent:
                        actor._stop_generation += 1
                        actor._state = SessionState.STOPPED
                    async with actor._stop_lock:
                        if require_absent:
                            await actor._verify_unbound_end_absence()
                            if actor.has_pending_work() or (extra_busy_check is not None and extra_busy_check()):
                                raise SessionBusyError(actor.session_id, [])
                            actor._stop_generation += 1
                            actor._state = SessionState.STOPPED
                        snap = await actor._stop_locked(**({"require_absent": True} if require_absent else {}))
                    return {"session_id": snap.session_id, "state": snap.state.value}

                res = await actor._coordinator.run(
                    scope=f"session:{actor.session_id}",
                    dedup_key=dedup_key,
                    kind="stop",
                    payload={},
                    fn=_do_conditional_stop,
                    retry_failed=retry_failed,
                )
                if res.record.status is OperationStatus.FAILED:
                    raise RuntimeError(res.record.error or "stop failed")
                if not res.executed and res.record.status is OperationStatus.PENDING:
                    async with actor._stop_lock:
                        fresh = await actor._coordinator._run_store(
                            actor._coordinator._store.get,
                            scope=f"session:{actor.session_id}",
                            dedup_key=dedup_key,
                        )
                        if fresh is not None and fresh.status is OperationStatus.SUCCEEDED:
                            pass
                        else:
                            if require_absent:
                                await actor._verify_unbound_end_absence()
                                if actor.has_pending_work() or (extra_busy_check is not None and extra_busy_check()):
                                    raise SessionBusyError(actor.session_id, [])
                            actor._stop_generation += 1
                            actor._state = SessionState.STOPPED
                            snap = await actor._stop_locked(**({"require_absent": True} if require_absent else {}))
                            await actor._coordinator._run_store(
                                actor._coordinator._store.complete,
                                scope=f"session:{actor.session_id}",
                                dedup_key=dedup_key,
                                result={"session_id": snap.session_id, "state": snap.state.value},
                            )
            else:
                if require_absent:
                    await actor._verify_unbound_end_absence()
                actor._stop_generation += 1
                actor._state = SessionState.STOPPED
                async with actor._stop_lock:
                    await actor._stop_locked(**({"require_absent": True} if require_absent else {}))
        finally:
            actor._active_stops -= 1
            if not actor.is_stopping:
                actor._stop_settled_event.set()
        return actor.snapshot()

    async def _stop_impl(self, *, require_absent: bool = False) -> SessionSnapshot:
        actor = cast("SessionActor", self)
        actor._active_stops += 1
        actor._stop_settled_event.clear()
        actor._stop_generation += 1
        actor._state = SessionState.STOPPED
        try:
            async with actor._stop_lock:
                await actor._stop_locked(**({"require_absent": True} if require_absent else {}))
        finally:
            actor._active_stops -= 1
            if not actor.is_stopping:
                actor._stop_settled_event.set()
        return actor.snapshot()

    async def _stop_locked(self, *, require_absent: bool = False) -> SessionSnapshot:
        actor = cast("SessionActor", self)
        if require_absent:
            actor._require_unbound_end()
        await actor._cancel_reconnect_task()
        if actor._drain_task is not None and not actor._drain_task.done():
            actor._drain_task.cancel()
            await asyncio.gather(actor._drain_task, return_exceptions=True)
        actor._drain_task = None
        actor._fail_queued(SessionStoppedError(f"Session {actor.session_id!r} stopped"))

        if actor._in_flight_launch is not None:
            await asyncio.shield(actor._in_flight_launch)

        reg = actor._registration
        await actor._close_local_connection()
        if require_absent:
            actor._require_unbound_end()
            if reg is not None or not actor._confirmed_stopped:
                raise TransportUnavailableError("session-end-target-unconfirmed")
        if reg is None and (
            actor._launch_id is not None or actor._ensure_lock.locked() or not actor._confirmed_stopped
        ):
            regs = await actor._transport.list_registrations(actor.session_id)
            reg = select_registration(
                regs,
                session_id=actor.session_id,
                preferred_launch_id=actor._launch_id,
            )
        if reg is not None:
            stopped = await actor._transport.stop_host(reg)
            if not stopped:
                actor._registration = reg
                actor._launch_id = reg.launch_id
                actor._confirmed_stopped = False
                raise TransportUnavailableError(
                    f"SessionHost stop was not confirmed for launch {reg.launch_id}"
                )
        actor._registration = None
        actor._launch_id = None
        actor._last_error = None
        actor._last_reattach_absent = False
        actor._confirmed_stopped = not actor._ensure_lock.locked()
        return actor.snapshot()

    async def shutdown(self) -> None:
        """Close local tasks and tunnels without stopping the remote SessionHost."""
        actor = cast("SessionActor", self)
        actor._closing = True
        actor._stop_generation += 1
        await actor._cancel_reconnect_task()
        await cancel_and_drain(actor._keyed_submits)
        await cancel_and_drain(actor._pending_stop_tasks)
        if actor._drain_task is not None and not actor._drain_task.done():
            actor._drain_task.cancel()
            await asyncio.gather(actor._drain_task, return_exceptions=True)
        actor._drain_task = None
        actor._fail_queued(RuntimeError(f"SessionActor {actor.session_id!r} shut down"))
        await actor._close_local_connection()
