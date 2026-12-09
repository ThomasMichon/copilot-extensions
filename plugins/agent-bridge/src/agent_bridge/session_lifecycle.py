"""Session teardown, interruption, and end-of-life helpers."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any, cast

from . import pending_stop, queued_recovery
from .adopted_turn import hosted_turn_state as _hosted_turn_state
from .adopted_turn import is_adopted, record_turn_state, turn_live
from .interleave_points import checkpoint
from .session_host_recovery_outcomes import capture_launch_handles
from .session_launch_lock import deadline_scope, end_lock_scope
from .session_routing import CommandKind, route, routed
from .session_state import publish
from .session_status import SessionStatus
from .spawn_target import REQUEST_OVERRIDES_KEY as _REQUEST_OVERRIDES_KEY
from .turn_admission import drop_unsent_turn, teardown_fence
from .session_manager import (
    RemoteHostRecoveryPendingError,
    Session,
    SessionBusyError,
    _cleanup_worktree,
    _codespace_claim_key,
    _container_claim_key,
    log,
)

if TYPE_CHECKING:
    from .session_manager import SessionManager


def _core() -> Any:
    from . import session_manager as core

    return core


# How long an explicit stop lets a hosted turn settle after its cancel before
# detaching anyway (non-reapable: the turn did not confirm it ended).
_STOP_SETTLE_SECONDS = 10.0
_STOP_SETTLE_POLL_SECONDS = 0.2
# How long an exact (managed) stop waits for the session before refusing as busy.
_EXACT_STOP_SECONDS = 10.0


class _SessionLifecycleMixin:
    """Session teardown, interruption, and end-of-life helpers."""

    async def _quiesce_session(
        self, session: Session, *, cancel_turn: bool = True, preserve_host: bool = False,
        preserve_workspace: bool = False,
        expected_native_session_id: str | None = None,
    ) -> None:
        """Best-effort teardown of a session's in-flight prompt + ACP client.

        Must be resilient to a *mid-turn* session: cancelling an in-flight
        prompt or shutting down a busy ACP client must never raise out of
        stop/end. (A raising shutdown here surfaced as HTTP 500 when ending a
        mid-turn session -- see the credential-hang showcase report.) Errors
        are logged and swallowed so teardown always completes.

        ``cancel_turn`` (default True): send an ACP ``session/cancel`` to the
        remote agent's in-flight turn. A redeploy/shutdown passes ``False``
        (dotfiles#1661): the frontend detaches (host + child + turn survive for
        reattach) WITHOUT telling the remote agent to cancel -- only the local
        prompt task + ACP client are torn down. Explicit stop/end keep the
        default so an operator stop still cancels.
        """
        self = cast("SessionManager", self)

        def require_exact_client() -> None:
            if expected_native_session_id is not None:
                from .managed_exact_stop import require_holder

                require_holder(self, session.session_id, session, expected_native_session_id)
                if session.has_active_background_tasks:
                    raise SessionBusyError(session.session_id, session.active_background_tasks)

        require_exact_client()
        # The caller's teardown fence already committed, so a prompt not yet
        # sent is never sent after this. A recoverable
        # frontend detach must retain even an idle Host. An explicit stop
        # first cancels a hosted turn through the still-attached relay and
        # lets it settle, then detaches with the settled state.
        if expected_native_session_id is None:
            if cancel_turn and session._stop_settling:
                await self._settle_stopped_turn(session)
            await self._detach_host(session, preserve_host=preserve_host)
        require_exact_client()
        task = session._prompt_task
        active_task = task is not None and not task.done()
        if active_task or (
            expected_native_session_id is not None and session.client is not None
            and session.client._prompt_in_flight
        ):
            if session.client and cancel_turn:
                try:
                    if expected_native_session_id is not None:
                        from .acp_shutdown import cancel_and_settle

                        await cancel_and_settle(session.client)
                    else:
                        await session.client.cancel_prompt(force=True)
                except Exception:
                    if expected_native_session_id is not None:
                        raise
            require_exact_client()
            if task is not None:
                task.cancel()
                if expected_native_session_id is not None:
                    outcome = (await asyncio.shield(asyncio.gather(task, return_exceptions=True)))[0]
                    if isinstance(outcome, BaseException) and not isinstance(outcome, asyncio.CancelledError):
                        raise RuntimeError("Native frontend stop is unconfirmed") from outcome
                else:
                    with contextlib.suppress(BaseException):
                        await task
        if expected_native_session_id is not None:
            require_exact_client()
            await self._detach_host(session, preserve_host=True)
        require_exact_client()
        if session.client:
            from .remote_relationships import client_quiescent, owned
            client = session.client
            accepted_sid = client.acp_session_id if session.target.type == "remote-acp" else None
            shutdown_failed = False
            try:
                if expected_native_session_id is not None:
                    from .acp_client import _terminate_process_tree
                    from .acp_shutdown import shutdown_exact

                    await shutdown_exact(client, _terminate_process_tree)
                else:
                    await client.shutdown()
            except Exception:
                if expected_native_session_id is not None:
                    raise
                shutdown_failed = True
                log.warning(
                    "ACP client shutdown failed while tearing down session %s",
                    session.session_id, exc_info=True,
                )
            if session.client is client:
                if session.target.type == "remote-acp":
                    accepted_sid = client.acp_session_id or accepted_sid
                    if accepted_sid:
                        session.acp_session_id = accepted_sid
                        self._db.update_session_acp_id(session.session_id, accepted_sid)
                        if session.event_log is not None:
                            session.event_log.set_telemetry_identity(acp_session_id=accepted_sid)
                if not owned(session) or not shutdown_failed and client_quiescent(client):
                    publish(session, client=None)
                else:
                    log.warning(
                        "Managed remote teardown remains pending for session %s; retaining client",
                        session.session_id,
                    )
        # Clean up unused worktrees (0-turn sessions from crash-loops)
        try:
            if not preserve_workspace:
                await _cleanup_worktree(session.target, session.turn_count)
        except Exception:
            log.warning(
                "worktree cleanup failed while tearing down session %s",
                session.session_id, exc_info=True,
            )

    @routed(CommandKind.INTERRUPT)
    async def interrupt_turn(self, session_id: str) -> "Session":
        """Interrupt the in-flight turn, leaving the session alive and idle.

        Sends an ACP cancel to the active prompt so the current turn stops and
        the session returns to IDLE, ready for the next turn. Unlike
        ``stop_session``/``end_session`` this preserves the ACP client and the
        session itself -- it cancels the *turn*, not the session. A no-op that
        returns the session unchanged if nothing is in flight.

        The in-flight ``_run_prompt`` observes the cancel (``send_prompt``
        returns with a ``cancelled`` stop reason, or raises) and lands the
        session IDLE with a terminal ``session_state_changed`` (the Phase-1
        guarantee), which flows to every consumer over the event stream.

        Turn admission is fenced (:class:`teardown_fence`) until the cancel is
        written, so a prompt admitted meanwhile is never sent after it: an
        admission overlapping the interrupt is refused, or its prompt stays
        queued. For an adopted Host turn the fence starts before the Host is
        asked whether a turn is live, so it applies even when none is; with no
        turn at all it still refuses an admission under way (one resuming a
        stopped session has no client yet).
        """
        self = cast("SessionManager", self)
        session_id = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(session_id)
        if not session:
            raise KeyError(f"Session {session_id} not found")

        task = session._prompt_task
        if task is None or task.done():
            # A turn a reattached Host carried across a restart has no local
            # task; the Host's own turn state decides whether one is live.
            if pending_stop.unattached_launch(self, session) is not None:
                raise pending_stop.StopUnconfirmedError(
                    session_id, "its Session Host is not attached; retry once it is",
                    operation="interrupt",
                )
            if not is_adopted(session.client):
                with teardown_fence(session):
                    drop_unsent_turn(session)
                return session
            with teardown_fence(session, defer_send=True) as fence:
                if not await self._hosted_turn_live(session) or (client := session.client) is None:
                    return session
                self._clear_pending_queue(session, reason="interrupted")
                fence.commit()
                with contextlib.suppress(Exception):
                    await client.cancel_prompt(force=True)
            await self._await_adopted_settle(session, client)
            log.info("Interrupted adopted Host turn for session %s", session_id)
            return session
        if session.status != SessionStatus.RUNNING:
            # Nothing live to interrupt -- return the session as-is.
            return session

        # Operator explicitly cancelled this turn: retire its durable queue too,
        # BEFORE the runner settles IDLE (whose tail would otherwise drain it).
        # Auto-firing a batch of queued follow-ups right after a manual
        # interrupt would surprise the operator -- mirror NF's "queue cleared if
        # cancelled" (#4114). Cleared before the ACP cancel so the drain that
        # runs on settle finds nothing.
        self._clear_pending_queue(session, reason="interrupted")

        # Ask the agent to cancel the active turn (ACP session/cancel). A
        # prompt not yet sent is dropped instead; the cancel is sent even when
        # the client saw no turn start, since it cannot precede a sent prompt.
        # Fenced until it is written: the dropped turn can settle meanwhile,
        # and a turn admitted then would be cancelled by it.
        with teardown_fence(session):
            drop_unsent_turn(session)
            await checkpoint("interrupt.fenced", session_id=session_id)
            if session.client is not None:
                with contextlib.suppress(Exception):
                    await session.client.cancel_prompt(force=True)

        # Give the runner a bounded moment to settle to a terminal state so the
        # caller sees idle promptly. `asyncio.wait` never cancels the runner
        # itself; if it does not settle in time the terminal still flows over
        # the event stream (and the wedged-session watchdog is the backstop).
        # Never force-kill the task here -- that would end the session.
        await asyncio.wait([task], timeout=10.0)
        self._note_wait_expired(session, task, "interrupt")

        log.info("Interrupted in-flight turn for session %s", session_id)
        return session

    async def answer_ask_user(
        self,
        session_id: str,
        tool_call_id: str,
        content: dict[str, Any] | None,
        *,
        action: str = "accept",
        request_id: str | None = None,
    ) -> bool:
        """Answer a parked ``ask_user`` elicitation on a live session.

        Resolves the ACP client's pending ``elicitation/create`` for the given
        tool call so the agent's ``ask_user`` completes and the turn continues.
        ``action`` is ``accept`` (with ``content``), ``decline``, or ``cancel``.
        Returns ``True`` when a matching request was outstanding, ``False`` when
        none was (already answered/withdrawn). Raises ``KeyError`` if the
        session is unknown and ``ValueError`` if it has no live ACP client.
        """
        self = cast("SessionManager", self)
        session_id = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(session_id)
        if not session:
            raise KeyError(f"Session {session_id} not found")
        if session.client is None:
            raise ValueError(f"Session {session_id} has no live ACP client")
        from .remote_relationships import assert_admission
        await assert_admission(self, session)
        return session.client.resolve_elicitation(
            tool_call_id, content, action=action,
            **({"request_id": request_id} if request_id is not None else {}),
        )

    async def answer_permission(
        self, session_id: str, request_id: str, option_id: str
    ) -> bool:
        """Resolve a correlated permission request on a live session."""
        self = cast("SessionManager", self)
        session_id = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(session_id)
        if not session:
            raise KeyError(f"Session {session_id} not found")
        if session.client is None:
            raise ValueError(f"Session {session_id} has no live ACP client")
        from .remote_relationships import assert_admission
        await assert_admission(self, session)
        return session.client.resolve_permission(request_id, option_id)

    async def _settle_stopped_turn(self, session: Session) -> None:
        """Cancel a hosted session's turn and wait (bounded) for it to settle.

        A DETACH sent first would leave the child running its tools after the
        session reads STOPPED, since a Host keeps its child across a detach.
        The cancel is written before the DETACH, so the child receives it. It
        is always sent (it is idempotent): no local state decides there is
        nothing to cancel. A prompt not yet sent is dropped instead (the stop's
        fence committed before this). A turn adopted across a bridge
        restart has no local task, so its settle is confirmed from the Host's
        own turn state instead.
        """
        self = cast("SessionManager", self)
        task, client = session._prompt_task, session.client
        if client is None or self._session_host_client(session) is None:
            return
        with contextlib.suppress(Exception):
            await client.cancel_prompt(force=True)
        if task is not None and not task.done():
            await asyncio.wait([task], timeout=_STOP_SETTLE_SECONDS)
            self._note_wait_expired(session, task, "stop")
            if not task.done():
                log.warning(
                    "Session %s turn did not settle %.0fs after its stop cancel",
                    session.session_id, _STOP_SETTLE_SECONDS,
                )
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        await self._await_adopted_settle(session, client)

    async def _hosted_turn_live(self, session: Session) -> bool:
        """Whether an adopted Host may still run a turn this bridge did not start.

        ``_reattach_one`` marks its client adopted: after a restart the Host's
        turn has no local prompt task. Only such a client consults the Host;
        one that cannot answer counts as live, and the mark clears once the
        Host confirms no turn is in flight (:func:`adopted_turn.turn_live`).
        Every caller -- admission, queued delivery, resync, stop and the
        heartbeat -- shares this one view.
        """
        return await turn_live(cast("SessionManager", self), session)

    async def _await_adopted_settle(self, session: Session, client: Any) -> None:
        """While ``client`` is adopted, poll its Host (bounded) until the turn ends.

        Only a Host with reliable turn tracking reporting no turn clears the
        mark (:func:`adopted_turn.hosted_turn_state`); anything else (no
        settle in time, or a Host that cannot report its turn state) leaves
        the client adopted, so the Host stays non-reapable and the turn's
        custody is retained rather than reported ended.
        """
        self = cast("SessionManager", self)
        if not is_adopted(client) or session.client is not client:
            return
        hc = self._session_host_client(session)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _STOP_SETTLE_SECONDS
        while True:
            state = await _hosted_turn_state(hc)
            record_turn_state(client, state)
            if state is False:
                return
            if state is None or loop.time() >= deadline:
                log.warning(
                    "Session %s adopted Host turn did not confirm it settled after "
                    "its cancel; the Host stays non-reapable", session.session_id,
                )
                return
            await asyncio.sleep(_STOP_SETTLE_POLL_SECONDS)

    async def stop_session(
        self, session_id: str, *, force: bool = False, reap_host: bool = False,
        cancel_turn: bool = True,
        allow_background_recovery: bool | None = None,
        _automatic_reap: bool = False,
        expected_native_session_id: str | None = None,
        _pending_retry: bool = False,
    ) -> None:
        """Stop a session -- shut down ACP client, preserve state for resume.

        Refuses with SessionBusyError when the session is hosting active
        background sub-agents unless ``force`` is set, so a routine stop does
        not kill in-flight background work (e.g. the PR daemon).

        Teardown is **never gated by the drain flag** (#1755): stopping a
        session is exactly what lets the busy sessions ``drain()`` waits on
        settle, so gating it here would self-deadlock a redeploy.

        ``reap_host`` (idle-reaper path, #1826): a plain stop in Session-Host
        mode only *detaches* the client, leaving the child **reattachable**; the
        idle reaper instead wants the child **freed** for resource reclamation,
        so it reaps the host record too. The session still ends STOPPED and is
        resumable via ``load_session`` replay (a *fresh* child) -- allowed
        because the reaper only ever stops an IDLE session, never mid-turn
        (goal 1).

        ``cancel_turn`` (default True): tell the remote agent to cancel its
        in-flight turn (ACP ``session/cancel``). A redeploy/shutdown passes
        ``False`` (dotfiles#1661) so the frontend detaches without cancelling --
        the host + child + turn survive for reattach. An explicit operator stop
        keeps the default (a stop IS an explicit host cancel).

        ``allow_background_recovery`` (default: derived from ``cancel_turn``):
        explicit stops go dormant; redeploy detaches stay auto-recoverable.

        Internal automatic reaping requires the caller's turn lock and current
        unassociated idle custody, rechecked after lifecycle scheduling and
        immediately before Host retirement. Explicit operator stops are separate.

        ``expected_native_session_id`` selects the additive local managed
        contract: exact IDs, shared turn/lifecycle locks, no workspace cleanup,
        and no force, recreation, cooperative notice or Host reclamation.

        An explicit stop of a recoverable session whose live Host no client
        has reattached yet (a bridge restart) first reaches that launch to
        cancel its turn; when it cannot, it raises
        :class:`~.pending_stop.StopUnconfirmedError` with nothing committed and
        the stop owed to the launch (``_pending_retry`` finishes it).

        The refusals before the teardown and the durable stop request run in
        the caller as soon as the stop is sent, so a stop waiting for an
        earlier step is already recorded and refuses recovery admission. The
        teardown is a step of the session's owner (:func:`~.session_routing.route`).
        """
        self = cast("SessionManager", self)
        exact = expected_native_session_id is not None
        deadline = asyncio.get_running_loop().time() + _EXACT_STOP_SECONDS if exact else None

        async def before_deadline(operation: Awaitable[object]) -> object:
            if deadline is None:
                return await operation
            # In this task, not in a ``wait_for`` child task (Python 3.11), so
            # the launch lock's hold mark stays visible to this operation.
            async with deadline_scope(deadline):
                return await operation

        if not exact:
            session_id = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(session_id)
        if not session:
            raise KeyError(f"Session {session_id} not found")

        def require_exact_stop(*, before_teardown: bool = False) -> None:
            if not exact:
                return
            from .managed_exact_stop import require_holder
            from .managed_stop_state import require_writer_support

            require_holder(self, session_id, session, expected_native_session_id)
            require_writer_support()
            if force or reap_host or not cancel_turn or allow_background_recovery or _automatic_reap:
                raise ValueError("native_stop_options_unsupported")
            if before_teardown:
                from .managed_stop_state import settlement_available

                if not settlement_available(session.client):
                    raise ValueError("native_stop_settlement_unavailable")
                # The current Host owner exposes only best-effort detach.
                if self._session_host_client(session) is not None:
                    raise ValueError("native_stop_detach_unavailable")

        require_exact_stop(before_teardown=True)

        def require_automatic_reap() -> None:
            if _automatic_reap:
                from .runtime_custody import RuntimeCustodyError

                if (
                    self._sessions.get(session_id) is not session
                    or not session._turn_start_lock.locked() or not self._host_reapable(session)
                ):
                    raise RuntimeCustodyError("Automatic Host reaping cannot replace retained session custody")

        require_automatic_reap()
        if not force and session.has_active_background_tasks:
            if not exact:
                session._stop_requested = False  # the stop a notice announced isn't happening
            raise SessionBusyError(session_id, session.active_background_tasks)

        if allow_background_recovery is None:
            allow_background_recovery = not cancel_turn

        may_run_turn = session.background_recovery_enabled or _pending_retry
        if not allow_background_recovery and not exact and not _pending_retry:
            self._db.request_cold_recovery_stop(session_id)
            session.background_recovery_enabled = False

        waiting: list[Any] = []

        async def teardown() -> None:
            for scope in waiting:
                if scope.expired():
                    raise ValueError("native_stop_lifecycle_busy")
                scope.reschedule(None)  # the lock waits below keep their own bound
            # Resume takes lifecycle before Codespace ownership. Fresh Codespace
            # admission takes only ownership; owned SSH startup is a disjoint path.
            async with contextlib.AsyncExitStack() as locks:
                try:
                    if exact:
                        await before_deadline(locks.enter_async_context(session._turn_start_lock))
                    # Fenced before the lifecycle wait: an admission holding only
                    # the turn-start lock re-checks after each await and refuses.
                    # An admitted prompt is dropped only once the stop commits.
                    fence = locks.enter_context(teardown_fence(session, defer_send=True))
                    await checkpoint("stop.fenced", session_id=session_id)
                    await before_deadline(locks.enter_async_context(session._lifecycle_lock))
                except (TimeoutError, asyncio.TimeoutError) as exc:
                    if exact:
                        raise ValueError("native_stop_lifecycle_busy") from exc
                    raise
                require_exact_stop(before_teardown=True)
                if exact:
                    if session.has_active_background_tasks:
                        raise SessionBusyError(session_id, session.active_background_tasks)
                    self._db.request_cold_recovery_stop(session_id, exact_stop=True)
                    session.background_recovery_enabled = False
                    session._stop_requested = True
                if self._is_codespace_target(session.target):
                    await locks.enter_async_context(session._codespace_ownership_lock)
                    if self._sessions.get(session_id) is not session:
                        return
                require_automatic_reap()
                rec = self._host_index.get(session_id) if self._host_index is not None else None
                if reap_host and rec is None and (
                    session_id in self._codespace_lock_sessions
                    or session_id in self._container_lock_sessions
                    or session_id in self._remote_recovery_inconclusive
                ):
                    raise RemoteHostRecoveryPendingError(
                        "Remote Session Host retirement has no verifiable Host record; "
                        f"retained session {session_id} and target ownership"
                    )
                if _pending_retry and not pending_stop.still_due(session, rec):
                    return  # a resume or retirement discharged it meanwhile
                # No refusal remains: drop unsent prompts before the first cancel.
                fence.commit()
                if (
                    cancel_turn and not allow_background_recovery and not exact and not reap_host
                    and rec is not None and not pending_stop.attached(session)
                    and (may_run_turn or pending_stop.is_pending(rec))
                ):
                    rec = await pending_stop.reach(self, session, rec)
                try:
                    if exact:
                        await before_deadline(self._quiesce_session(
                            session, preserve_workspace=True,
                            expected_native_session_id=expected_native_session_id,
                        ))
                    else:
                        if cancel_turn and not allow_background_recovery:
                            # Fenced until the stop commits: the settled turn must
                            # not start, drain or hand off another (#15752).
                            session._stop_settling = True
                            locks.callback(setattr, session, "_stop_settling", False)
                        await self._quiesce_session(
                            session, cancel_turn=cancel_turn,
                            preserve_host=allow_background_recovery and not reap_host,
                        )
                except Exception as exc:
                    if exact:
                        raise RuntimeError("native_stop_unconfirmed") from exc
                    raise
                if exact:
                    try:
                        require_exact_stop()
                    except ValueError as exc:
                        raise RuntimeError("native_stop_unconfirmed") from exc
                # The launch lock is held, so ``rec`` stays this session's launch in
                # this process; the single commit below compares it with durable
                # state, so a launch another bridge indexed is never marked stopped.
                relays: list[Any] = []

                def commit_stopped() -> None:
                    # An explicit (dormant) stop has no turn left that needs the
                    # credential relay; retire its supervisor so it cannot re-wake a
                    # stopped CodeSpace. A resume re-supervises it from the
                    # endpoint. Redeploy detaches keep it: their turn survives.
                    if not allow_background_recovery:
                        relays.extend(self._relays.pop(session_id, []))
                    publish(session, status=SessionStatus.STOPPED)
                    session._stop_requested = False  # the stop a notice announced has happened
                    session.background_recovery_enabled = self._db.update_session_stopped(
                        session_id, time.time(), allow_background_recovery,
                    )
                    if not allow_background_recovery:
                        self._clear_disconnected_reattach_retry_state(session_id)
                        queued_recovery.settle(session)
                    # Release the per-worktree ownership reservation (#2912): a
                    # stopped owned session no longer controls the worktree. It is
                    # committed with the stop, so a replacement launch keeps it.
                    self._db.release_worktree_ownership(session_id=session_id)

                if reap_host and rec is not None:
                    require_automatic_reap()
                    if rec.boundary == "local":
                        await self._reap_launch(rec, "idle reap (#1826)")
                        commit_stopped()
                    else:
                        await self._reap_remote_launch(session, rec, contain_errors=True)

                        def free_connection() -> None:
                            # The conversation and provider claim remain reserved;
                            # only its confirmed-retired connection is now free.
                            self._release_codespace_lock(session_id)
                            self._remote_recovery_inconclusive.discard(session_id)
                            commit_stopped()

                        self._retire_reaped_record(rec, free_connection)
                else:
                    try:
                        await self._fence_launch_off_loop(
                            session_id, rec, allow_absent=True, apply=commit_stopped,
                            replacement=pending_stop.cleared(self, session_id, rec),
                        )
                    except BaseException:
                        # Committed with its relays popped (a cancellation is
                        # re-raised after the commit): no map owns them now.
                        if relays:
                            self._kill_launch_handles_sync(None, tuple(relays))
                        raise

                def stop_detached() -> Awaitable[None]:
                    return self._stop_launch_handles(session_id, None, tuple(relays))

                if exact:
                    try:
                        await before_deadline(stop_detached())
                    except Exception as exc:
                        raise RuntimeError("native_stop_unconfirmed") from exc
                else:
                    await stop_detached()
            if session.event_log:
                session.event_log.append("session_state_changed", {
                    "status": SessionStatus.STOPPED.value,
                })
            session.touch()
            log.info("Session %s (%s) stopped", session_id, session.name)

        if deadline is None:
            await route(self, session_id, CommandKind.STOP, teardown, entry=session)
            return
        # The deadline also bounds the wait for an earlier step, as it bounded
        # the wait for that step's locks before routing; the step lifts it.
        try:
            async with deadline_scope(deadline) as queued:
                waiting.append(queued)
                await route(self, session_id, CommandKind.STOP, teardown, entry=session)
        except (TimeoutError, asyncio.TimeoutError) as exc:
            if waiting[0].expired():
                raise ValueError("native_stop_lifecycle_busy") from exc
            raise

    @routed(CommandKind.END_IF_IDLE)
    async def end_session_if_idle(
        self,
        session_id: str,
        *,
        force: bool = False,
    ) -> None:
        """End only if no turn can start between the idle check and teardown."""
        self = cast("SessionManager", self)
        session_id = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(session_id)
        if not session:
            raise KeyError(f"Session {session_id} not found")
        async with session._turn_start_lock:
            if self._sessions.get(session_id) is not session:
                raise KeyError(f"Session {session_id} not found")
            if (
                session.status != SessionStatus.STOPPED
                and not session.is_at_rest()
            ):
                raise ValueError(f"Session {session_id} is not idle")
            if self._db.count_pending_prompts(session_id) > 0:
                raise ValueError(f"Session {session_id} has queued prompts")
            from .remote_relationships import owned, end as end_relationship
            if owned(session):
                if not force and session.has_active_background_tasks:
                    raise SessionBusyError(session_id, session.active_background_tasks)
                await end_relationship(self, session, turn_locked=True)
                return
            await self.end_session(session_id, force=force)

    @routed(CommandKind.END)
    async def end_session(self, session_id: str, *, force: bool = False) -> None:
        """Serialize deletion with native recovery and Codespace admission/release."""
        self = cast("SessionManager", self)
        session_id = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(session_id)
        if session is None:
            raise KeyError(f"Session {session_id} not found")
        from .runtime_custody import RuntimeCustodyError
        from .creation_worktree_writer import JOURNAL_KEY

        if self._db.retained_recovery_held(session_id):
            raise RuntimeCustodyError("Retained recovery requires outcome reconciliation before teardown")
        from .remote_relationships import owned

        if owned(session):
            # A relationship end takes its own turn and launch locks.
            await self._end_session_owned(session_id, force=force)
            return
        # The session launch lock is held for the whole end and taken before
        # CodeSpace ownership or the executor (the documented lock order).
        # Unsent prompts are dropped only where the end commits (below).
        async with teardown_fence(session, defer_send=True), end_lock_scope(session):
            if self._sessions.get(session_id) is not session:
                return
            if (
                session.target.type == "local" and session.target.worktree_id
                and (session.target.venue or {}).get(JOURNAL_KEY)
            ):
                from .acquisition_executor import executor
                with executor(self._db, f"retained-recovery:{session.target.worktree_id}"):
                    if self._db.retained_recovery_held(session_id):
                        raise RuntimeCustodyError(
                            "Retained recovery requires outcome reconciliation before teardown"
                        )
                    await self._end_session_owned(session_id, force=force)
                return
            if self._is_codespace_target(session.target):
                async with session._codespace_ownership_lock:
                    if self._sessions.get(session_id) is not session:
                        return
                    claim_key = _codespace_claim_key(session.target)
                    if claim_key is not None:
                        self._acquire_codespace_lock(session_id, claim_key[0])
                    await self._end_session_owned(session_id, force=force)
            else:
                await self._end_session_owned(session_id, force=force)

    async def _end_session_owned(self, session_id: str, *, force: bool = False) -> None:
        """End a session -- shut down client and clean up all state.

        Removes the session for a **local**-boundary session unconditionally
        (even mid-turn): that teardown is best-effort so ending never fails
        with a server error on a busy/hung session (#48). Both the
        persisted-status update and the row delete are suppressed so a
        transient DB error (e.g. a locked SQLite file) can't surface as HTTP
        500. The ENDED status is written *before* the delete so that even if the
        row is not removed, a later restart rehydrate cleans it up rather than
        resurrecting the session as STOPPED/active.

        For a **remote** (``container`` or ``codespace``) boundary, teardown
        instead **awaits and verifies** the far-side kill before removing
        anything -- it never fires the kill off in the background and
        declares success, since an unconfirmed remote process is exactly how
        a Session Host + its child silently survives on live infrastructure.
        If that confirmation is inconclusive, this raises
        :class:`RemoteHostRecoveryPendingError` and **retains** the session
        and its index record instead of removing them, so the caller can
        retry rather than losing track of a possibly-still-running remote
        process.

        Refuses with SessionBusyError when the session is hosting active
        background sub-agents unless ``force`` is set -- ending kills the
        process and every in-process sub-agent with it.

        Teardown is **never gated by the drain flag** (#1755): ending a session
        is exactly what lets the busy sessions ``drain()`` waits on settle, so
        gating it would self-deadlock a redeploy (the operator could not clear
        the very sessions blocking the drain).
        """
        self = cast("SessionManager", self)
        session_id = self._resolve_ref(session_id) or session_id
        session = self._sessions.get(session_id)
        if not session:
            raise KeyError(f"Session {session_id} not found")

        if not force and session.has_active_background_tasks:
            raise SessionBusyError(session_id, session.active_background_tasks)

        from .remote_relationships import owned, end as end_relationship
        if owned(session):
            await end_relationship(self, session)
            return
        # The whole end holds the session's launch lock (reusing an
        # end_session caller's hold), so no launch is indexed for it here
        # during any await below; the retirement commit is its one fence.
        fence = teardown_fence(session, defer_send=True)
        async with fence, end_lock_scope(session):
            if self._sessions.get(session_id) is not session:
                raise KeyError(f"Session {session_id} not found")
            await self._end_session_launch_locked(session, fence)

    async def _end_session_launch_locked(self, session: Session, fence: teardown_fence) -> None:
        """:meth:`_end_session_owned`'s teardown, under the session launch lock.

        ``fence`` is committed (dropping unsent prompts) only once no refusal
        remains, immediately before the quiesce's first cancel or detach.
        """
        self = cast("SessionManager", self)
        session_id = session.session_id
        container = (
            session.target.container
            if isinstance(session.target.container, dict)
            else {}
        )
        explicit_absence = (
            container.get("authoritative_identity_removed") is True
            or container.get("recreate_failed_without_host") is True
        )
        cleanup_pending = (
            session_id in self._container_lock_sessions
            or container.get("launch_pending_session_id") == session_id
        )
        recovery_inconclusive = session_id in self._remote_recovery_inconclusive
        if (
            (cleanup_pending or recovery_inconclusive)
            and self._host_index is not None
            and self._host_index.get(session_id) is None
            and not explicit_absence
        ):
            self._remote_recovery_inconclusive.discard(session_id)
            try:
                await self._recover_remote_host_records(
                    allow_wake=True,
                    session_ids={session_id},
                )
            except Exception as exc:
                self._remote_recovery_inconclusive.add(session_id)
                raise RemoteHostRecoveryPendingError(
                    "Remote Session Host cleanup could not inspect authority "
                    f"for {session_id}; retained session and remote ownership"
                ) from exc
            if (
                self._host_index.get(session_id) is None
                and session_id in self._remote_recovery_inconclusive
            ):
                raise RemoteHostRecoveryPendingError(
                    "Remote Session Host cleanup is inconclusive; retained "
                    f"session {session_id} and remote ownership"
                )

        # The launch this end retires is captured before its first await; the
        # retirement commit compares it with durable state, so a launch
        # another bridge indexes meanwhile is never adopted (or reaped) here.
        rec = self._host_index.get(session_id) if self._host_index is not None else None
        fence.commit()
        await self._quiesce_session(session)
        # Ending a session always retires its credential-relay supervisors,
        # even when no Session Host record remains (e.g. a failed session):
        # left running, they reconnect via ``gh codespace ssh`` and re-wake a
        # stopped CodeSpace. Under the launch lock they are this launch's.
        _fwd, relays = capture_launch_handles(self, session_id)
        await self._stop_launch_handles(session_id, None, relays)

        # Session-Host mode: an explicit end is a *sanctioned terminate*, so it
        # must REAP the child -- unlike stop, whose host-mode shutdown only
        # detaches to keep the child reattachable. Without this the host + child
        # survive with a dangling index record and are never collected (#1786;
        # goal 1: termination is intentional, not inadvertent).
        container = (
            session.target.container
            if isinstance(session.target.container, dict)
            else {}
        )

        def settle_targets() -> None:
            if rec is None and self._host_index is not None and not explicit_absence:
                # Only while durable state still has no launch for it.
                self._set_container_launch_pending(session_id, False)
            if container and container.get("launch_pending_session_id") != session_id and (
                (self._host_index is not None and rec is None)
                or container.get("authoritative_identity_removed") is True
                or container.get("recreate_failed_without_host") is True
            ):
                # The released lock belongs to the retired (or absent) launch.
                self._release_container_lock(session_id)

        # The one commit-time compare-and-set: retire exactly the launch
        # captured above, or -- with none -- admit only while there still is
        # none. Refusal raises pending and retains everything.
        if rec is None:
            self._fence_launch(session_id, None, apply=settle_targets)
        elif (
            rec.boundary == "container"
            and container.get("authoritative_identity_removed") is True
        ):
            handles = capture_launch_handles(self, session_id)

            def retire_container() -> None:
                self._detach_launch_handles(session_id, *handles)
                self._release_container_lock(session_id)
                self._release_unprotected_codespace_lock(session_id)

            # The original container was removed or recreated, so its Host
            # is gone: a verified stop even for a record marked retiring.
            self._fence_launch(
                session_id, rec, retire=True, allow_absent=True,
                apply=retire_container, confirmed_stop=True,
            )
            self._kill_launch_handles_sync(*handles)
        elif rec.boundary == "local":
            await self._reap_launch(rec, "session ended")
            settle_targets()
        else:
            # Remote boundary (container/CodeSpace/mesh): await and VERIFY the
            # far-side kill rather than firing it off in the background, so an
            # explicit end cannot return before the kill round-trip ran and
            # leave the far-side Host + child alive. The admitted retirement
            # releases the launch's targets and launch-pending marker.
            kind = "Container" if rec.boundary == "container" else "Remote"
            await self._reap_remote_launch(session, rec, kind=kind)
            self._retire_reaped_record(rec, settle_targets)

        # The launch lock is held across the provider await below, so no
        # launch is indexed for this session meanwhile; each outcome still
        # commits through the one compare-and-set against "no launch", which
        # refuses (pending, everything retained) a cross-process adoption.
        committed: list[bool] = []

        def mark_released() -> None:
            # A successfully released session must never resume, even if
            # deferred cancellation interrupts the remaining cleanup.
            committed.append(True)
            publish(session, status=SessionStatus.ENDED)
            self._db.update_session_status(
                session_id, SessionStatus.ENDED.value, time.time(),
            )
            if session.target.venue is None:
                session.target.venue = {}
            session.target.venue.setdefault(
                _REQUEST_OVERRIDES_KEY, {},
            )["codespace_claim"] = None
            self._db.update_session_target(
                session_id, session.target.to_json(), session.target.cwd,
            )
            self._release_codespace_lock(session_id)

        cancellation = None
        claim_key = _codespace_claim_key(session.target)
        if claim_key is not None:
            from .session_host.codespace_transport import codespace_provider_call
            core = _core()
            try:
                async with codespace_provider_call(
                    core._release_codespace_claim, *claim_key,
                ) as released:
                    if released is not True:
                        # This launch's relays were already detached above.
                        self._fence_launch(session_id, None, apply=lambda: (
                            self._mark_session_failed(
                                session, trigger="codespace_release_unconfirmed",
                                stop_relays=False,
                            )
                        ))
                        raise RemoteHostRecoveryPendingError(
                            "CodeSpace claim release is unconfirmed; retained session "
                            f"{session_id}, claim receipt and TargetLock"
                        )
                    self._fence_launch(session_id, None, apply=mark_released)
            except asyncio.CancelledError as exc:
                if not committed:
                    raise
                cancellation = exc

        def commit_ended() -> None:
            publish(session, status=SessionStatus.ENDED)
            # Same-machine mirror of the container lock release above (claim-
            # consistency sweep, agent-bridge-cli-mode-sessions Phase 4
            # follow-up): idempotent no-op if this session never held one.
            with contextlib.suppress(Exception):
                self._release_codespace_lock(session_id)
            with contextlib.suppress(Exception):
                self._db.update_session_status(
                    session_id, SessionStatus.ENDED.value, time.time()
                )
            with contextlib.suppress(Exception):
                self._db.release_worktree_ownership(session_id=session_id)
            with contextlib.suppress(Exception):
                self._db.delete_session(session_id)
            self._sessions.pop(session_id, None)

        if committed:
            # The released claim already committed; its row must not survive.
            commit_ended()
        else:
            self._fence_launch(session_id, None, apply=commit_ended)
        with contextlib.suppress(Exception):
            self._clear_pending_queue(session, reason="ended")
        # codespace-venue-pool Phase 2b: same release, container-keyed. A
        # provider subprocess, so it runs after the commit, outside the lock.
        with contextlib.suppress(Exception):
            container_claim = _container_claim_key(session.target)
            if container_claim is not None:
                core = _core()
                core._release_container_claim(*container_claim)
        log.info("Session %s (%s) ended and cleaned up", session_id, session.name)
        if cancellation is not None:
            raise cancellation

    # -- Context-aware in-place handoff --------------------------------------
