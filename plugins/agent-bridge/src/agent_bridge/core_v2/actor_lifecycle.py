"""Teardown, detach, and shutdown mixin for ``SessionActor``."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, cast

from .actor_types import (
    SessionSnapshot,
    SessionState,
    SessionStoppedError,
    cancel_and_drain,
    invoke_driver_interrupt,
)
from .operations import OperationStatus, payload_hash
from .session_lineage import settle_retired_launch_origin
from .transports import DispatchGuardedLaunch, HostRegistration, LaunchOriginUnconfirmed, TransportUnavailableError
from .transports import select_registration

if TYPE_CHECKING:
    from agent_bridge.session_host.far_side_client import StopDispatch

    from .actor import SessionActor


class _EndListingUnavailable(TransportUnavailableError):
    """The original stop was not admitted; its bound key may be retried."""


class _EndStopUnconfirmed(TransportUnavailableError):
    """Only the bound end may resume the unresolved stop."""


@dataclass(frozen=True)
class _UnsentPreparation:
    owner: str
    revision: int
    settle_transport: bool
    forward_scope: dict[str, object] | None
    local_marker: dict[str, Any] | None = None


class _SessionActorLifecycleMixin:
    """Stop, detach, conditional idle-stop, and shutdown operations for ``SessionActor``."""

    def _require_unbound_end(self) -> None:
        actor = cast("SessionActor", self)
        if (
            actor._registration is not None or actor._driver is not None
            or actor._launch_id is not None or actor._ensure_lock.locked()
        ):
            raise TransportUnavailableError("session-end-target-unconfirmed")

    async def _verify_unbound_end_absence(
        self, *, remember: bool = True, original: HostRegistration | None = None,
    ) -> None:
        actor = cast("SessionActor", self)
        actor._require_unbound_end()
        if not (actor._confirmed_stopped or actor.last_reattach_absent or actor.snapshot().state is SessionState.STOPPED):
            raise TransportUnavailableError("session-end-target-unconfirmed")
        if await actor._list_end_registrations():
            raise TransportUnavailableError("session-end-target-unconfirmed")
        if original is not None:
            confirm = getattr(actor._transport, "confirm_end_absence", None)
            if original.session_id != actor.session_id or not callable(confirm) or not await confirm(actor.session_id, original):
                raise TransportUnavailableError("session-end-retained-process-unconfirmed")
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
            if await actor._list_end_registrations():
                raise TransportUnavailableError("session-end-launch-changed")
            verify()
            actor._launch_id, actor._state = None, SessionState.STOPPED
            actor._confirmed_stopped = True
            return actor.snapshot()

    async def stop(
        self, *, dedup_key: str | None = None, retry_failed: bool = False, on_stop: Callable[[], None] | None = None,
    ) -> SessionSnapshot:
        """Idempotently stop the SessionHost and transition to ``STOPPED``."""
        from agent_bridge.session_manager import SessionBusyError

        actor = cast("SessionActor", self)
        if actor._closing:
            raise RuntimeError(f"SessionActor {actor.session_id!r} is shutting down")

        async def _do_stop() -> dict[str, Any]:
            snap = await actor._stop_impl(on_stop=on_stop)
            return {"session_id": snap.session_id, "state": snap.state.value}

        if dedup_key is not None:
            res = await actor._coordinator.run(
                scope=f"session:{actor.session_id}",
                dedup_key=dedup_key,
                kind="stop",
                payload={},
                fn=_do_stop,
                retry_failed=retry_failed,
                defer_on=(SessionBusyError,) if on_stop is not None else (),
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
                            actor._require_ordinary_reap_allowed()
                            if on_stop is not None:
                                on_stop()
                            actor._stop_generation += 1
                            actor._state = SessionState.STOPPED
                            snap = await actor._stop_locked()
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

        return await actor._stop_impl(on_stop=on_stop)

    async def _stop_for_end(
        self, *, dedup_key: str | None, launch_id: str | None,
        admit: Callable[[], None], if_idle: bool = False, absence_only: bool = False, internal: bool = False,
        on_stop: Callable[[], None] | None = None,
        require_incumbent: bool = True,
        retain_assignment: Callable[[], Awaitable[int]] | None = None,
        withdraw_assignment: Callable[[int], Awaitable[bool | None]] | None = None,
    ) -> SessionSnapshot:
        from agent_bridge.committed_cleanup import run_held
        from agent_bridge.session_manager import SessionBusyError
        from .end_retirement import end_stop_scope

        actor = cast("SessionActor", self)
        coordinator = actor._coordinator
        scope = end_stop_scope(actor.session_id, internal=internal)
        alternate = end_stop_scope(actor.session_id, internal=not internal)
        payload = {"launch_id": launch_id}
        local_receipt = (scope, dedup_key, launch_id) if dedup_key is not None else None
        idle_driver = actor.driver if if_idle else None
        idle_client = getattr(idle_driver, "acp_client", None)
        idle_connection = getattr(idle_client, "_connection", None)

        def verify_admission() -> None:
            if if_idle and actor.has_pending_work():
                raise SessionBusyError(actor.session_id, [])
            admit()

        async def run(*, recover_pending: bool = False) -> dict[str, Any]:
            actor._pending_exact_stops += 1
            actor._stop_settled_event.clear()
            dispatched = False
            wire_attempted = False
            local_marker: dict[str, Any] | None = None
            try:
                async with actor._stop_lock:
                    attempted: HostRegistration | None = None
                    retained_forward: object = None
                    expected_terminal: dict[str, Any] | None = None
                    local_teardown = False
                    if recover_pending:
                        assert dedup_key is not None
                        fresh = await coordinator._run_store(coordinator._store.get, scope=scope, dedup_key=dedup_key)
                        if fresh is None or fresh.kind != "end-stop" or fresh.payload_hash != payload_hash(payload):
                            raise TransportUnavailableError("session-end-target-unconfirmed")
                        if fresh.status is OperationStatus.SUCCEEDED:
                            return dict(fresh.result or {})
                        if fresh.status is not OperationStatus.PENDING:
                            raise TransportUnavailableError("session-end-target-unconfirmed")
                        if fresh.result is not None:
                            observed_debt = actor._unsent_preparations.get((scope, dedup_key))
                            if observed_debt is not None and fresh.result.get("preparing") == observed_debt.owner:
                                settled, interrupted = await run_held(
                                    lambda: actor._clear_unsent_preparation(
                                        scope, dedup_key, observed_debt, withdraw_assignment,
                                    ), "exact-end-unsent-retry",
                                )
                                if interrupted:
                                    raise asyncio.CancelledError
                                if settled != "teardown-recorded":
                                    raise _EndStopUnconfirmed(
                                        "session-end-unsent-cleanup-complete; retry the same end"
                                        if settled == "settled" else settled or "session-end-preparation-custody-pending"
                                    )
                            local_teardown = "local_teardown" in fresh.result
                            if "preparing" in fresh.result and "attempted" not in fresh.result and not local_teardown:
                                raise _EndStopUnconfirmed("session-end-preparation-custody-pending")
                            raw = fresh.result.get("local_teardown" if local_teardown else "attempted")
                            if not local_teardown or raw is not None:
                                attempted = actor._recorded_end_attempt(raw, launch_id)
                            retained_forward = fresh.result.get("forward")
                            expected_terminal = fresh.result
                    other_attempt, other_completed = await coordinator._run_store(
                        coordinator._store.competing_end_witnesses, scope=scope, alternate=alternate,
                        dedup_key=dedup_key, target_hash=payload_hash(payload),
                    )
                    if other_attempt:
                        raise _EndStopUnconfirmed("session-end-another-attempt-pending")
                    if attempted is not None:
                        await actor._confirm_previous_end(attempted, forward=retained_forward)
                        reg = None
                    else:
                        if local_teardown and actor._launch_id is None and launch_id is not None:
                            await actor._verify_unbound_end_absence(remember=False)
                            reg = None
                        else:
                            reg = await actor._verify_end_target(launch_id, verify_cached_absence=if_idle or local_teardown)
                        if reg is not None and local_teardown:
                            raise _EndStopUnconfirmed("session-end-stop-unconfirmed")
                        if reg is not None and other_completed:
                            raise _EndStopUnconfirmed("session-end-conflicts-with-completed-stop")
                    verify_admission()
                    incumbent = actor.driver
                    client = getattr(incumbent, "acp_client", None)
                    connection = getattr(client, "_connection", None)

                    def check_incumbent() -> None:
                        if absence_only or (idle_driver is not None and (
                            actor.driver is not idle_driver or client is not idle_client or connection is not idle_connection
                        )):
                            raise SessionBusyError(actor.session_id, ["hosted_activity_unavailable"])
                        if not require_incumbent:
                            return
                        if incumbent is None or client is None or connection is None:
                            raise SessionBusyError(actor.session_id, ["hosted_activity_unavailable"])
                        from agent_bridge.acp_client import AcpClient

                        if (
                            not isinstance(client, AcpClient) or not client.is_running
                            or actor.driver is not incumbent or getattr(incumbent, "acp_client", None) is not client
                            or getattr(client, "_connection", None) is not connection
                            or any(getattr(incumbent, flag, False) for flag in (
                                "_closed", "_client_closed", "_streams_closed", "_transport_lost_seen",
                            ))
                        ):
                            raise SessionBusyError(actor.session_id, ["hosted_activity_unavailable"])

                    if reg is not None:
                        if not callable(getattr(actor._transport, "stop_exact_host", None)):
                            raise _EndListingUnavailable("session-end-exact-stop-unavailable")
                        check_incumbent()

                    new_hold = 0
                    owner = uuid.uuid4().hex if dedup_key is not None and expected_terminal is None else None
                    reserved = False
                    settle_transport = False
                    forward_scope: dict[str, object] | None = None

                    async def retain_forward(witness: dict[str, object] | None) -> None:
                        nonlocal forward_scope
                        assert owner is not None and dedup_key is not None
                        forward_scope = witness
                        retained, interrupted = await run_held(
                            lambda: coordinator._run_store(
                                coordinator._store.retain_end_forward, scope=scope,
                                dedup_key=dedup_key, owner=owner, forward=witness,
                            ),
                            "exact-stop-forward-custody",
                        )
                        if interrupted:
                            raise asyncio.CancelledError
                        if retained is not True:
                            raise _EndStopUnconfirmed("session-end-forward-custody-unconfirmed")

                    async def write_witness(registration: dict[str, Any] | None) -> bool:
                        assert dedup_key is not None
                        observe = getattr(actor._transport, "stop_forward_witness", None)
                        forward = observe(actor.session_id) if registration is not None and callable(observe) else None
                        await coordinator._run_store(
                            coordinator._store.set_end_stop_attempted, scope=scope, dedup_key=dedup_key,
                            owner=owner, registration=registration,
                            **({"forward": forward} if forward is not None else {}),
                        )
                        return True

                    def check_target(*, sends_stop: bool) -> None:
                        if actor._launch_id not in (launch_id, None):
                            raise TransportUnavailableError("session-end-launch-changed")
                        if (
                            actor._closing or actor._active_detaches or actor._ensure_lock.locked()
                            or actor.is_starting or actor._in_flight_launch is not None
                        ):
                            raise SessionBusyError(actor.session_id, ["lifecycle_in_progress"])
                        if sends_stop and reg is not None:
                            if actor._launch_id != reg.launch_id:
                                raise TransportUnavailableError("session-end-launch-changed")
                            check_incumbent()
                        verify_admission()

                    def begin_dispatch() -> None:
                        nonlocal dispatched
                        dispatched = True
                        actor._active_stops += 1
                        actor._preserve_end_ownership = True
                        actor._stop_generation += 1

                    async def prepare_dispatch(
                        preauth_deadline: float | None = None,
                    ) -> Callable[[], None] | None:
                        nonlocal wire_attempted

                        def check_dispatch() -> None:
                            check_target(sends_stop=True)
                            if preauth_deadline is not None and asyncio.get_running_loop().time() >= preauth_deadline:
                                raise _EndStopUnconfirmed("session-end-handshake-expired")

                        check_dispatch()
                        if dedup_key is not None and reg is not None:
                            recorded, interrupted = await run_held(
                                lambda: write_witness(asdict(reg)), "exact-stop-witness",
                            )
                            if interrupted:
                                raise asyncio.CancelledError
                            if recorded is not True:
                                raise _EndStopUnconfirmed("session-end-witness-unconfirmed")

                        def before_prove() -> None:
                            nonlocal wire_attempted
                            check_dispatch()
                            wire_attempted = True
                            begin_dispatch()

                        if preauth_deadline is not None:
                            return before_prove
                        before_prove()
                        return None

                    async def reserve_local_teardown() -> None:
                        nonlocal expected_terminal, local_marker
                        assert dedup_key is not None and owner is not None
                        marker = {"local_teardown": asdict(reg) if reg is not None else None}
                        local_marker = marker
                        marked, interrupted = await run_held(
                            lambda: coordinator._run_store(
                                coordinator._store.mark_end_local_teardown, scope=scope,
                                dedup_key=dedup_key, owner=owner, marker=marker,
                            ),
                            "exact-end-local-teardown",
                        )
                        if interrupted:
                            raise asyncio.CancelledError
                        if marked is not True:
                            raise _EndStopUnconfirmed("session-end-teardown-unconfirmed")
                        expected_terminal = marker

                    try:
                        async def finish_local_teardown() -> None:
                            if not dispatched:
                                check_target(sends_stop=False)
                                if (reg is None or on_stop is not None) and dedup_key is not None and expected_terminal is None:
                                    await reserve_local_teardown()
                                    check_target(sends_stop=False)
                                begin_dispatch()
                            actor._state = SessionState.STOPPED
                            if on_stop is not None and (
                                local_receipt is None or actor._end_local_teardown_receipt != local_receipt
                            ):
                                try:
                                    on_stop()
                                except Exception as exc:
                                    raise _EndStopUnconfirmed("session-end-teardown-unconfirmed") from exc
                                # Durable queue deletions are idempotent under the hold.
                                # The live turn generation belongs to this actor only.
                                actor._end_local_teardown_receipt = local_receipt

                        check_target(sends_stop=reg is not None)
                        if owner is not None:
                            from .stop_forward_custody import capture_reattach_owner, capture_stop_preparer

                            birth = capture_reattach_owner(actor._transport.venue_id) if reg is None else capture_stop_preparer()
                            if birth is None:
                                raise _EndStopUnconfirmed("session-end-preparer-identity-unavailable")
                            result_reserved, interrupted = await run_held(
                                lambda: coordinator._run_store(
                                    coordinator._store.reserve_end_preparation, scope=scope,
                                    alternate=alternate, dedup_key=dedup_key, owner=owner, birth=birth,
                                    absence_only=reg is None,
                                ),
                                "exact-end-preparation",
                            )
                            reserved = result_reserved is True
                            if interrupted:
                                raise asyncio.CancelledError
                            if not reserved:
                                raise _EndStopUnconfirmed("session-end-another-attempt-pending")
                        if retain_assignment is not None:
                            async def hold_or_defer() -> int | SessionBusyError:
                                try:
                                    return await retain_assignment()
                                except SessionBusyError as exc:
                                    return exc

                            held, interrupted = await run_held(hold_or_defer, "exact-end-assignment")
                            new_hold = held if isinstance(held, int) else 0
                            if interrupted:
                                raise asyncio.CancelledError
                            if isinstance(held, SessionBusyError):
                                raise held
                            if held is None:
                                raise _EndStopUnconfirmed("session-end-assignment-unconfirmed")
                        check_target(sends_stop=reg is not None)
                        from .driver_transport import DriverRemoteVenueTransport

                        # Forward startup can retain cleanup debt before it publishes a witness.
                        settle_transport = reg is not None and type(actor._transport) is DriverRemoteVenueTransport
                        snap = await actor._stop_locked(
                            end_registration=(reg,),
                            before_dispatch=prepare_dispatch,
                            forward_custody=retain_forward if reserved else None,
                            before_local_teardown=finish_local_teardown,
                        )
                    except BaseException as exc:
                        if not wire_attempted:
                            if reserved:
                                assert dedup_key is not None and owner is not None
                                debt = _UnsentPreparation(
                                    owner, new_hold if not dispatched else 0, settle_transport, forward_scope, local_marker,
                                )
                                actor._unsent_preparations[(scope, dedup_key)] = debt
                                outcome, interrupted = await run_held(
                                    lambda: actor._clear_unsent_preparation(
                                        scope, dedup_key, debt, withdraw_assignment,
                                    ), "exact-end-unsent-cleanup",
                                )
                                if interrupted:
                                    raise asyncio.CancelledError
                                if outcome not in ("settled", "teardown-recorded"):
                                    raise _EndStopUnconfirmed(outcome or "session-end-preparation-unconfirmed") from exc
                            elif (
                                local_marker is None and new_hold and not dispatched
                                and attempted is None and withdraw_assignment is not None
                            ):
                                _, interrupted = await run_held(
                                    lambda: withdraw_assignment(new_hold), "exact-end-assignment-withdrawal",
                                )
                                if interrupted:
                                    raise asyncio.CancelledError
                        if not isinstance(exc, Exception):
                            raise
                        if dispatched or attempted is not None or isinstance(exc, (TransportUnavailableError, OSError)):
                            raise _EndStopUnconfirmed(str(exc)) from exc
                        raise
                    result = {"session_id": snap.session_id, "state": snap.state.value}
                    if dedup_key is not None:
                        committed = await coordinator._run_store(
                            coordinator._store.complete_end_stop, scope=scope, dedup_key=dedup_key, result=result,
                            owner=owner if reserved else None, expected=expected_terminal,
                        )
                        if not committed:
                            latest = await coordinator._run_store(
                                coordinator._store.get, scope=scope, dedup_key=dedup_key,
                            )
                            if (
                                latest is None or latest.kind != "end-stop"
                                or latest.payload_hash != payload_hash(payload)
                                or latest.status is not OperationStatus.SUCCEEDED
                            ):
                                raise _EndStopUnconfirmed("session-end-receipt-custody-changed")
                    return result
            finally:
                actor._pending_exact_stops -= 1
                if dispatched:
                    actor._active_stops -= 1
                if not actor.is_stopping:
                    actor._stop_settled_event.set()

        if dedup_key is None:
            await run()
            return actor.snapshot()
        res = await coordinator.run(
            scope=scope, dedup_key=dedup_key, kind="end-stop", payload=payload, fn=run,
            defer_on=(SessionBusyError, _EndListingUnavailable, _EndStopUnconfirmed),
        )
        if res.record.status is OperationStatus.FAILED:
            raise RuntimeError(res.record.error or "stop failed")
        if not res.executed and res.record.status is OperationStatus.PENDING:
            await run(recover_pending=True)
        return actor.snapshot()

    async def _clear_unsent_preparation(
        self, scope: str, key: str, debt: _UnsentPreparation,
        withdraw_assignment: Callable[[int], Awaitable[bool | None]] | None,
    ) -> str:
        from .stop_forward_custody import stop_forward_absent

        actor = cast("SessionActor", self)
        coordinator = actor._coordinator
        store = coordinator._store
        fresh = await coordinator._run_store(store.get, scope=scope, dedup_key=key)
        if (
            fresh is None or fresh.kind != "end-stop" or fresh.status is not OperationStatus.PENDING
            or fresh.result is None or fresh.result.get("preparing") != debt.owner
        ):
            return "session-end-preparation-custody-pending"
        if "local_teardown" in fresh.result:
            if debt.local_marker != {"local_teardown": fresh.result["local_teardown"]} or "attempted" in fresh.result:
                return "session-end-preparation-custody-pending"
            actor._unsent_preparations.pop((scope, key), None)
            return "teardown-recorded"
        if debt.local_marker is not None and "attempted" in fresh.result:
            return "session-end-preparation-custody-pending"
        if debt.settle_transport:
            settle = getattr(actor._transport, "settle_unsent_exact_stop", None)
            if not callable(settle) or not await settle(actor.session_id):
                return "hosted-stop-forward-cleanup-pending"
            if debt.forward_scope is not None and not await asyncio.to_thread(
                stop_forward_absent, debt.forward_scope,
            ):
                return "hosted-stop-forward-cleanup-pending"
        if "attempted" in fresh.result:
            try:
                await coordinator._run_store(
                    store.set_end_stop_attempted,
                    scope=scope, dedup_key=key, owner=debt.owner, registration=None,
                )
            except Exception:
                return "session-end-witness-unconfirmed"
        if debt.revision and (
            withdraw_assignment is None or await withdraw_assignment(debt.revision) is False
        ):
            return "session-end-assignment-unconfirmed"
        if not await coordinator._run_store(
            store.clear_end_preparation, scope=scope, dedup_key=key, owner=debt.owner,
        ):
            return "session-end-preparation-unconfirmed"
        actor._unsent_preparations.pop((scope, key), None)
        return "settled"

    async def _retry_owned_unsent_preparation(
        self, receipt: tuple[str, str], launch_id: str | None,
        verify_binding: Callable[[], None],
        withdraw_assignment: Callable[[int], Awaitable[bool | None]],
    ) -> None:
        from agent_bridge.committed_cleanup import run_held

        actor = cast("SessionActor", self)
        async with actor._stop_lock:
            verify_binding()
            if actor._closing or actor._ensure_lock.locked() or actor._launch_id != launch_id:
                raise TransportUnavailableError("session-end-launch-changed")
            debt = actor._unsent_preparations.get(receipt)
            if debt is None:
                raise _EndStopUnconfirmed("session-end-preparation-custody-pending")
            settled, interrupted = await run_held(
                lambda: actor._clear_unsent_preparation(*receipt, debt, withdraw_assignment),
                "exact-end-unsent-retry",
            )
            if interrupted:
                raise asyncio.CancelledError
            if settled == "teardown-recorded":
                return
            raise _EndStopUnconfirmed(
                "session-end-unsent-cleanup-complete; retry the same end"
                if settled == "settled" else settled or "session-end-preparation-custody-pending"
            )

    def _recorded_end_attempt(self, raw: object, launch_id: str | None) -> HostRegistration:
        actor = cast("SessionActor", self)
        if type(raw) is not dict:
            raise TransportUnavailableError("session-end-target-unconfirmed")
        try:
            original = HostRegistration(**raw)
        except TypeError as exc:
            raise TransportUnavailableError("session-end-target-unconfirmed") from exc
        if (
            original.session_id != actor.session_id or original.launch_id != launch_id
            or type(original.host_pid) is not int or original.host_pid <= 1
            or (original.host_start_ticks is not None and type(original.host_start_ticks) is not int)
            or (original.boot_id is not None and type(original.boot_id) is not str)
            or (original.pidns is not None and type(original.pidns) is not str)
        ):
            raise TransportUnavailableError("session-end-target-unconfirmed")
        return original

    async def _confirm_previous_end(self, original: HostRegistration, *, forward: object = None) -> None:
        actor = cast("SessionActor", self)

        def verify() -> None:
            if (
                actor._closing or actor.is_starting or actor._ensure_lock.locked() or actor._active_detaches
                or actor._in_flight_launch is not None or actor._launch_id not in (original.launch_id, None)
                or (actor._launch_id is None and (actor._state is not SessionState.STOPPED or actor._driver is not None))
                or (actor._registration is not None and actor._registration != original)
            ):
                raise TransportUnavailableError("session-end-launch-changed")

        verify()
        try:
            if await actor._list_end_registrations():
                raise _EndStopUnconfirmed("session-end-stop-unconfirmed")
            verify_absence = getattr(actor._transport, "confirm_end_absence", None)
            if not callable(verify_absence) or not await verify_absence(actor.session_id, original):
                raise _EndStopUnconfirmed("session-end-stop-unconfirmed")
            if forward is not None:
                from .stop_forward_custody import stop_forward_absent

                if not await asyncio.to_thread(stop_forward_absent, forward):
                    raise _EndStopUnconfirmed("hosted-stop-forward-cleanup-pending")
        except _EndStopUnconfirmed:
            raise
        except (TransportUnavailableError, OSError) as exc:
            raise _EndListingUnavailable(str(exc)) from exc
        verify()

    async def _verify_end_target(
        self, launch_id: str | None, *, verify_cached_absence: bool = False,
    ) -> HostRegistration | None:
        from agent_bridge.session_manager import SessionBusyError

        actor = cast("SessionActor", self)

        def verify() -> None:
            if (
                actor._launch_id != launch_id
                or (actor._registration is not None and actor._registration.launch_id != launch_id)
            ):
                raise TransportUnavailableError("session-end-launch-changed")
            if (
                actor._closing or actor._ensure_lock.locked() or actor.is_starting
                or actor._active_detaches or actor._in_flight_launch is not None
            ):
                raise SessionBusyError(actor.session_id, ["lifecycle_in_progress"])
            if launch_id is None:
                actor._require_unbound_end()

        verify()
        try:
            regs = await actor._list_end_registrations()
        except (TransportUnavailableError, OSError) as exc:
            raise _EndListingUnavailable(str(exc)) from exc
        verify()
        if len(regs) > 1 and launch_id is not None and any(
            reg.session_id == actor.session_id and reg.launch_id == launch_id
            and (actor._registration is None or actor._registration == reg)
            for reg in regs
        ):
            raise _EndListingUnavailable("session-end-registration-ambiguous")
        if regs and (
            len(regs) != 1 or launch_id is None or regs[0].session_id != actor.session_id
            or regs[0].launch_id != launch_id
            or (actor._registration is not None and actor._registration != regs[0])
        ):
            raise TransportUnavailableError("session-end-launch-changed" if launch_id is not None else "session-end-target-unconfirmed")
        proof = actor._verified_launch_birth
        if regs and proof is not None and proof.launch_id == launch_id and (
            regs[0].host_pid != proof.host_pid or regs[0].host_start_ticks != proof.host_start_ticks
            or regs[0].boot_id != proof.boot_id or regs[0].pidns != proof.pidns
        ):
            raise TransportUnavailableError("session-end-launch-changed")
        if not regs and verify_cached_absence and (cached := actor._registration) is not None:
            await actor._confirm_previous_end(cached)
            verify()
            return None
        if not regs and launch_id is not None and actor._registration is None:
            if proof is None or proof.launch_id != launch_id:
                raise _EndListingUnavailable("session-end-original-registration-unconfirmed")
            await actor._confirm_previous_end(proof)
            verify()
            return None
        return regs[0] if regs else actor._registration

    async def _list_end_registrations(self) -> list[HostRegistration]:
        actor = cast("SessionActor", self)
        strict = getattr(actor._transport, "list_registrations_for_end", None)
        if not callable(strict):
            raise TransportUnavailableError("session-end-complete-list-unavailable")
        return cast(list[HostRegistration], await strict(actor.session_id))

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
        preserve_ownership: bool = False,
        retain_assignment: Callable[[], Awaitable[int]] | None = None,
        withdraw_assignment: Callable[[int], Awaitable[None]] | None = None,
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
                    async with actor._stop_lock:
                        if actor.has_pending_work() or (extra_busy_check is not None and extra_busy_check()):
                            raise SessionBusyError(actor.session_id, [])
                        actor._preserve_end_ownership = preserve_ownership
                        actor._stop_generation += 1
                        actor._state = SessionState.STOPPED
                        snap = await actor._stop_locked()
                    return {"session_id": snap.session_id, "state": snap.state.value}

                res = await actor._coordinator.run(
                    scope=f"session:{actor.session_id}",
                    dedup_key=dedup_key,
                    kind="stop",
                    payload={},
                    fn=_do_conditional_stop,
                    retry_failed=retry_failed,
                    defer_on=(SessionBusyError,),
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
                            if actor.has_pending_work() or (extra_busy_check is not None and extra_busy_check()):
                                raise SessionBusyError(actor.session_id, [])
                            actor._preserve_end_ownership = preserve_ownership
                            actor._stop_generation += 1
                            actor._state = SessionState.STOPPED
                            snap = await actor._stop_locked()
                            await actor._coordinator._run_store(
                                actor._coordinator._store.complete,
                                scope=f"session:{actor.session_id}",
                                dedup_key=dedup_key,
                                result={"session_id": snap.session_id, "state": snap.state.value},
                            )
            else:
                async with actor._stop_lock:
                    if actor.has_pending_work() or (extra_busy_check is not None and extra_busy_check()):
                        raise SessionBusyError(actor.session_id, [])
                    if preserve_ownership and retain_assignment is not None:
                        from agent_bridge.committed_cleanup import run_held

                        revision, interrupted = await run_held(retain_assignment, "idle-end-assignment")
                        try:
                            if interrupted:
                                raise asyncio.CancelledError
                            if revision is None:
                                raise TransportUnavailableError("session-end-assignment-unconfirmed")
                            if actor.has_pending_work() or (extra_busy_check is not None and extra_busy_check()):
                                raise SessionBusyError(actor.session_id, [])
                        except BaseException:
                            if revision and withdraw_assignment is not None:
                                await run_held(lambda: withdraw_assignment(revision), "idle-end-assignment-withdrawal")
                            raise
                    actor._preserve_end_ownership = preserve_ownership
                    actor._stop_generation += 1
                    actor._state = SessionState.STOPPED
                    await actor._stop_locked()
        finally:
            actor._active_stops -= 1
            if not actor.is_stopping:
                actor._stop_settled_event.set()
        return actor.snapshot()

    async def _stop_impl(self, *, on_stop: Callable[[], None] | None = None) -> SessionSnapshot:
        actor = cast("SessionActor", self)
        actor._active_stops += 1
        actor._stop_settled_event.clear()
        try:
            async with actor._stop_lock:
                actor._require_ordinary_reap_allowed()
                if on_stop is not None:
                    on_stop()
                actor._stop_generation += 1
                actor._state = SessionState.STOPPED
                await actor._stop_locked()
        finally:
            actor._active_stops -= 1
            if not actor.is_stopping:
                actor._stop_settled_event.set()
        return actor.snapshot()

    def _require_ordinary_reap_allowed(self) -> None:
        from agent_bridge.session_manager import SessionBusyError

        actor = cast("SessionActor", self)
        if actor._end_retirement_held:
            raise SessionBusyError(actor.session_id, ["exact_end_retirement"])

    async def _launch_with_origin(self, launch_id: str, stop_gen: int, detach_gen: int) -> HostRegistration:
        from agent_bridge.committed_cleanup import run_held

        actor = cast("SessionActor", self)

        def stale() -> bool:
            return bool(
                actor._closing or actor._stopping or actor._end_retirement_held or actor._active_detaches
                or actor._stop_generation != stop_gen or actor._detach_generation != detach_gen
            )

        async def before_dispatch() -> None:
            if stale():
                raise SessionStoppedError(f"Session {actor.session_id!r} stopped before launch")
            if (record := actor._record_launch_origin) is not None:
                retained, interrupted = await run_held(lambda: record(launch_id), "launch-origin")
                changed = stale()
                if retained and (interrupted or changed) and (discard := actor._discard_launch_origin) is not None:
                    _, interrupted_cleanup = await run_held(lambda: discard(launch_id), "undispatched-launch")
                    interrupted = interrupted or interrupted_cleanup
                if interrupted:
                    raise asyncio.CancelledError
                if changed:
                    raise SessionStoppedError(f"Session {actor.session_id!r} stopped before launch")
                if not retained:
                    raise LaunchOriginUnconfirmed("launch-origin-unconfirmed")
            actor._launch_id, actor._registration, actor._last_acked = launch_id, None, 0

        transport = actor._transport
        if isinstance(transport, DispatchGuardedLaunch) and transport.launch_dispatch_guard:
            guarded = cast(DispatchGuardedLaunch, transport)
            return await guarded.launch(
                session_id=actor.session_id, launch_id=launch_id, secret_hex=actor._secret_hex,
                before_dispatch=before_dispatch,
            )
        await before_dispatch()
        return await transport.launch(session_id=actor.session_id, launch_id=launch_id, secret_hex=actor._secret_hex)

    async def _stop_locked(
        self, *, end_registration: tuple[HostRegistration | None] | None = None,
        before_dispatch: StopDispatch | None = None,
        forward_custody: Callable[[dict[str, object] | None], Awaitable[None]] | None = None,
        before_local_teardown: Callable[[], Awaitable[None]] | None = None,
    ) -> SessionSnapshot:
        actor = cast("SessionActor", self)

        async def quiesce() -> None:
            await actor._cancel_reconnect_task()
            if actor._drain_task is not None and not actor._drain_task.done():
                actor._drain_task.cancel()
                await asyncio.gather(actor._drain_task, return_exceptions=True)
            actor._drain_task = None
            actor._fail_queued(SessionStoppedError(f"Session {actor.session_id!r} stopped"))

        if end_registration is None:
            await quiesce()
            if actor._in_flight_launch is not None:
                await asyncio.shield(actor._in_flight_launch)
        # A keyed end may prove absence; unlike ordinary stop it must not rediscover a Host.
        reg = actor._registration if end_registration is None else end_registration[0]
        if end_registration is None:
            await actor._close_local_connection()
        if end_registration is None and reg is None and (
            actor._launch_id is not None or actor._ensure_lock.locked() or not actor._confirmed_stopped
        ):
            regs = await actor._transport.list_registrations(actor.session_id)
            reg = select_registration(
                regs,
                session_id=actor.session_id,
                preferred_launch_id=actor._launch_id,
            )
        if reg is not None:
            generation = actor._stop_generation
            try:
                if end_registration is not None:
                    from .driver_transport import DriverRemoteVenueTransport

                    exact_stop = getattr(actor._transport, "stop_exact_host", None)
                    if before_dispatch is None or not callable(exact_stop):
                        raise TransportUnavailableError("session-end-exact-stop-unavailable")
                    if type(actor._transport) is DriverRemoteVenueTransport:
                        stopped = await exact_stop(
                            reg, before_dispatch=before_dispatch, forward_custody=forward_custody,
                        )
                    else:
                        stopped = await exact_stop(reg, before_dispatch=before_dispatch)
                else:
                    stopped = await actor._transport.stop_host(reg)
                    if stopped and not actor._ensure_lock.locked():
                        await settle_retired_launch_origin(actor, reg)
            except BaseException:
                if end_registration is not None and actor._stop_generation != generation:
                    actor._registration = reg
                    actor._confirmed_stopped = False
                raise
            if not stopped:
                if end_registration is None or actor._stop_generation != generation:
                    actor._registration = reg
                    actor._launch_id = reg.launch_id
                    actor._confirmed_stopped = False
                raise TransportUnavailableError(
                    f"SessionHost stop was not confirmed for launch {reg.launch_id}"
                )
        if end_registration is not None:
            if before_local_teardown is not None:
                await before_local_teardown()
            actor._preserve_end_ownership = True
            await quiesce()
            await actor._close_local_connection()
        actor._registration = None
        actor._launch_id = None
        actor._state = SessionState.STOPPED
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
