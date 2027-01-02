"""Adopted-turn projection and bounded heartbeat reconciliation for ``core_v2``.

After a bridge restart/ZDD cutover, ``reattach_session_hosts()`` reattaches live
Session Hosts into ``facade._adopted_hosts`` (and marks ``client.adopted_hosted_turn``).
Until the Host explicitly reports ``turn_in_flight=False`` with
``turn_tracking_reliable=True`` (or the session is interrupted/stopped), callers
must observe ``SessionStatus.RUNNING`` rather than ``idle``, and the heartbeat
must periodically inspect every due adopted Host under a single deadline so
settled sessions transition back to ``idle`` and drain queued work promptly.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any

from agent_bridge import adopted_turn

from .actor_types import SessionState

if TYPE_CHECKING:
    from .actor import SessionActor
    from .facade import CoreV2SessionFacade
    from .session_view import CoreV2SessionRecord


def mark_startup_reattach_pending(facade: CoreV2SessionFacade) -> None:
    """Mark all persisted recoverable v2 sessions as pending startup reattach.

    Called before HTTP serving opens so no caller observes a false ``idle``
    status while ``reattach_session_hosts()`` is still reconnecting surviving
    Session Hosts asynchronously.
    """
    from .end_startup import mark_startup_receipt_debt

    records = facade._registry.list_all()
    mark_startup_receipt_debt(facade, records)
    for record in records:
        if record.state is SessionState.STOPPED and not record.background_recovery_enabled:
            continue
        facade._reattach_pending.add(record.session_id)


def mark_passive_retry(facade: CoreV2SessionFacade, actor: SessionActor) -> None:
    if not facade._closed and facade._engine.get_actor(actor.session_id) is actor:
        facade._reattach_pending.add(actor.session_id)


def sync_effective_state(facade: CoreV2SessionFacade, snap: Any) -> SessionState:
    """Preserve durable ``RUNNING`` while adopted, and record launch bindings on change."""
    existing = facade._registry.get(snap.session_id)
    if snap.launch_id and (existing is None or snap.launch_id != existing.launch_id):
        facade._event_log_for(snap.session_id).append(
            "host_launch_bound", {"launch_id": snap.launch_id},
        )
    state: SessionState = snap.state
    if (
        snap.session_id in facade._adopted_hosts
        and state in (SessionState.IDLE, SessionState.DISCONNECTED)
        and existing is not None
        and existing.state is SessionState.RUNNING
    ):
        return SessionState.RUNNING
    return state


def has_unsettled_adopted_turn(
    facade: CoreV2SessionFacade,
    session_id: str,
    *,
    client: Any = None,
) -> bool:
    """Return True while a reattached or startup-pending Host may still run an adopted turn."""
    return (
        session_id in facade._adopted_hosts
        or session_id in facade._reattach_pending
        or bool(getattr(client, "adopted_hosted_turn", False))
    )


def clear_adopted_turn_mark(
    facade: CoreV2SessionFacade,
    session_id: str,
    *,
    client: Any = None,
) -> None:
    """Clear the adopted-turn and reattach-pending marks plus any inspect backoff."""
    facade._adopted_hosts.discard(session_id)
    facade._reattach_pending.discard(session_id)
    backoffs: dict[str, Any] | None = facade.__dict__.get("_adopted_inspect_backoffs")
    if isinstance(backoffs, dict):
        backoffs.pop(session_id, None)
    if client is not None:
        with contextlib.suppress(Exception):
            client.adopted_hosted_turn = False
        with contextlib.suppress(Exception):
            adopted_turn.record_turn_state(client, False)


def _adopted_candidate_ids(facade: CoreV2SessionFacade) -> set[str]:
    candidates = set(facade._adopted_hosts) | set(facade._reattach_pending)
    actors = getattr(facade._engine, "_actors", None)
    if isinstance(actors, dict):
        for sid, actor in list(actors.items()):
            driver = getattr(actor, "driver", None)
            client = getattr(driver, "acp_client", None) if driver is not None else None
            if bool(getattr(client, "adopted_hosted_turn", False)):
                candidates.add(str(sid))
    return candidates


def has_any_adopted_hosts(facade: CoreV2SessionFacade) -> bool:
    """Return True when any ``core_v2`` session has an unsettled adopted turn."""
    return bool(_adopted_candidate_ids(facade))


def _backoff_holder(facade: CoreV2SessionFacade, session_id: str, client: Any) -> Any:
    if client is not None:
        return client
    holders: dict[str, Any] = facade.__dict__.setdefault("_adopted_inspect_backoffs", {})
    holder = holders.get(session_id)
    if holder is None:
        class _Holder:
            pass

        holder = _Holder()
        holders[session_id] = holder
    return holder


async def probe_adopted_turn_state(
    facade: CoreV2SessionFacade,
    session_id: str,
    actor: SessionActor,
) -> bool | None:
    """Ask a ``core_v2`` Session Host whether an adopted turn is still in flight.

    Returns ``True`` when the Host reports ``turn_in_flight=True``, ``False``
    only when it explicitly reports ``turn_in_flight=False`` with
    ``turn_tracking_reliable=True``, and ``None`` when the Host is unreachable,
    unresponsive, or cannot reliably report turn state.
    """
    driver = actor.driver
    connected = getattr(driver, "_connected", None) if driver is not None else None
    attachment = getattr(connected, "attachment", None) if connected is not None else None
    hc = getattr(attachment, "client", attachment) if attachment is not None else None
    observed: dict[str, Any] | None = None
    from agent_remote_driver.session_host.client import SessionHostClient

    if isinstance(hc, SessionHostClient) and connected is not None:
        record = facade._registry.get(session_id)
        reg = getattr(connected, "registration", None)
        tunnel = getattr(connected, "tunnel", None)
        if record is not None and reg is not None and tunnel is not None:
            from agent_bridge.session_host import far_side_client
            from agent_remote_driver.session_host import host_auth

            try:
                auth = host_auth.HostAuth(
                    key=bytes.fromhex(record.secret_hex),
                    sid=reg.session_id,
                    launch_id=reg.launch_id,
                )
                expected = host_auth.HostIdentity(
                    port=reg.remote_port,
                    host_pid=reg.host_pid,
                    host_start_ticks=str(reg.host_start_ticks),
                    boot_id=reg.boot_id,
                )
                from .transports import tunnel_dial

                connect_host, connect_port = tunnel_dial(tunnel)
                observed = await far_side_client.inspect(
                    connect_host,
                    connect_port,
                    auth,
                    expected,
                    timeout=adopted_turn.INSPECT_TIMEOUT_S,
                )
            except Exception:
                observed = None
    elif hc is not None and callable(getattr(hc, "inspect", None)):
        try:
            raw_obs = await hc.inspect(timeout=adopted_turn.INSPECT_TIMEOUT_S)
            if isinstance(raw_obs, dict):
                observed = raw_obs
        except Exception:
            observed = None

    if isinstance(observed, dict) and observed.get("state") == "responsive":
        snap = observed.get("snapshot") or {}
        val = snap.get("turn_in_flight")
        if val is True:
            return True
        if val is False and snap.get("turn_tracking_reliable") is True:
            return False
    return None


async def complete_reattached_host_adoption(
    facade: CoreV2SessionFacade,
    sid: str,
    actor: SessionActor,
    acp_session_id: str | None,
    *,
    timeout: float | None = None,
    allow_stopping: bool = False,
    expected_stop_seq: int | None = None,
) -> tuple[str | None, bool]:
    """Connect ACP driver and restore durable activity before clearing ``_reattach_pending``.

    Returns ``(acp_sid, fully_adopted)``. Validates the caller's ``expected_stop_seq``
    and driver presence *before* touching ``_adopted_hosts``/``_reattach_pending`` so
    a reattach racing with an explicit stop can never revive markers on a stopped session.
    """
    from agent_bridge.session_activity import restore_client_activity_from_event_log

    cur_stop_seq = facade._stop_seqs().get(sid, 0)
    stop_seq = cur_stop_seq if expected_stop_seq is None else expected_stop_seq
    driver = actor.driver
    if (
        facade._engine.get_actor(sid) is not actor
        or driver is None
        or cur_stop_seq != stop_seq
        or (not allow_stopping and facade._is_stopping(sid, actor=actor))
    ):
        return None, False
    facade._adopted_hosts.add(sid)
    facade._reattach_pending.add(sid)
    acp_sid: str | None = None
    if timeout is not None and timeout <= 0.0:
        return None, False
    in_progress: set[str] = facade.__dict__.setdefault("_adoptions_in_progress", set())
    in_progress.add(sid)
    try:
        coro = facade._connect_driver_if_supported(actor, adopt=bool(acp_session_id))
        acp_sid = await asyncio.wait_for(coro, timeout=timeout) if timeout is not None else await coro
    except Exception:
        return None, False
    finally:
        in_progress.discard(sid)
    cur_actor = facade._engine.get_actor(sid)
    if (
        cur_actor is not actor
        or actor.driver is not driver
        or facade._stop_seqs().get(sid, 0) != stop_seq
        or (not allow_stopping and facade._is_stopping(sid, actor=actor))
    ):
        return None, False
    client = getattr(driver, "acp_client", None)
    if hasattr(driver, "acp_client") and client is None:
        return acp_sid, False
    if client is not None:
        with contextlib.suppress(Exception):
            client.adopted_hosted_turn = True
        if not getattr(client, "_activity_restored_pre_stream", False):
            restore_client_activity_from_event_log(
                client, facade._event_log_for(sid), launch_id=actor.snapshot().launch_id,
            )
    facade._reattach_pending.discard(sid)
    return acp_sid, True


async def adopt_reattached_for_stop(
    facade: CoreV2SessionFacade,
    sid: str,
    actor: SessionActor,
    record: Any,
    *,
    check_busy: bool = False,
) -> None:
    """Reattach and connect an ACP driver inside an explicit non-reaping stop so cancel can reach the Host."""
    from .transports import TransportUnavailableError

    reattached = False
    if actor.driver is None and (
        record.state is not SessionState.STOPPED or record.background_recovery_enabled
    ):
        snap = await actor.try_reattach(passive=True)
        if snap is not None:
            facade._adopted_hosts.add(sid)
            reattached = True
        elif actor.snapshot().state is not SessionState.STOPPED:
            raise TransportUnavailableError(
                f"Cannot cancel active turn on {sid}: SessionHost is unreachable"
            )
    needs_connect = reattached or (
        actor.driver is not None
        and hasattr(actor.driver, "acp_client")
        and getattr(actor.driver, "acp_client", None) is None
    )
    if needs_connect:
        _acp_sid, adopted_ok = await complete_reattached_host_adoption(
            facade,
            sid,
            actor,
            record.acp_session_id,
            allow_stopping=True,
        )
        if not adopted_ok:
            raise TransportUnavailableError(
                f"Cannot cancel active turn on {sid}: ACP connection could not be adopted"
            )
    if check_busy:
        from agent_bridge.session_manager import SessionBusyError

        if busy_after := facade._active_async_busy_items(sid, actor):
            raise SessionBusyError(sid, busy_after)


async def inspect_adopted_hosts_due(
    facade: CoreV2SessionFacade,
    *,
    budget_seconds: float | None = None,
) -> list[str]:
    """Inspect every due adopted ``core_v2`` Host concurrently under one budget.

    Mirrors :func:`agent_bridge.adopted_turn.inspect_due` for ``core_v2``:
    - Clears stale marks on missing or ``STOPPED`` sessions (only when idle of lifecycle locks).
    - Skips sessions currently holding their turn lock, starting, stopping, or
      inside an inspection backoff window.
    - Runs all due Host probes concurrently within ``min(INSPECT_BUDGET_S, budget_seconds)``.
    - Cancels and drains all probe tasks before propagating cancellation.
    - Returns session IDs whose Host confirmed the adopted turn has ended.
    """
    eff_budget = (
        adopted_turn.INSPECT_BUDGET_S
        if budget_seconds is None
        else min(adopted_turn.INSPECT_BUDGET_S, float(budget_seconds))
    )
    if eff_budget <= 0.0:
        return []
    from .end_startup import reconcile_startup_receipts_locked, retirement_safe_reattach, startup_end_candidates

    loop = asyncio.get_running_loop()
    deadline = loop.time() + eff_budget

    def retry_is_current(sid: str, stop_seq: int) -> bool:
        return (
            not facade._closed and sid in facade._reattach_pending
            and facade._stop_seqs().get(sid, 0) == stop_seq
            and not facade._is_stopping(sid) and not facade._is_starting(sid)
        )

    async def _reattach_with_admission(
        sid: str, rec: CoreV2SessionRecord, retry_stop_seq: int,
    ) -> tuple[bool | None, Any, Any]:
        from agent_bridge.placement_resume import v2_resume_placement_guard

        try:
            if await asyncio.to_thread(facade._end_assignment_held, sid):
                return None, None, None
            eff_actor = await facade._ensure_actor_for_record(rec)
            if not retry_is_current(sid, retry_stop_seq):
                return None, None, None
            with v2_resume_placement_guard(facade, rec, actor=eff_actor):
                snap = await eff_actor.try_reattach(passive=True, background_retry=False)
                if snap is not None:
                    reattached_driver = eff_actor.driver
                    acp_sid, adopted_ok = await complete_reattached_host_adoption(
                        facade, sid, eff_actor, rec.acp_session_id, expected_stop_seq=retry_stop_seq,
                    )
                    if (
                        facade._engine.get_actor(sid) is not eff_actor
                        or eff_actor.driver is not reattached_driver
                        or facade._stop_seqs().get(sid, 0) != retry_stop_seq
                        or facade._is_stopping(sid, actor=eff_actor)
                    ):
                        return None, None, None
                    facade._sync_record(eff_actor.snapshot(), acp_session_id=acp_sid)
                    if not adopted_ok:
                        return None, eff_actor, reattached_driver
                    return (
                        await probe_adopted_turn_state(facade, sid, eff_actor),
                        eff_actor,
                        reattached_driver,
                    )
                if (
                    eff_actor.last_reattach_absent
                    and eff_actor.snapshot().state is SessionState.STOPPED
                    and facade._engine.get_actor(sid) is eff_actor
                    and facade._stop_seqs().get(sid, 0) == retry_stop_seq
                    and not facade._is_stopping(sid, actor=eff_actor)
                ):
                    facade._event_log_for(sid).append("host_child_retired", {"reason": "host_absent"})
                    facade._sync_record(eff_actor.snapshot())
                    return False, eff_actor, eff_actor.driver
        except Exception:
            return None, None, None
        return None, None, None

    async def _retry_reattach_pending(
        rec: CoreV2SessionRecord, census: asyncio.Task[set[str] | None], stop_seq: int,
    ) -> tuple[bool | None, Any, Any]:
        preparations = await asyncio.shield(census)
        sid = rec.session_id
        if preparations is None or not retry_is_current(sid, stop_seq):
            return None, None, None
        async with retirement_safe_reattach(
            facade, rec, prepare=sid in preparations, timeout=deadline - loop.time(),
        ) as allowed:
            lock = facade._turn_lock_for(sid)
            if not allowed or lock.locked():
                return None, None, None
            async with lock:
                fresh = facade._registry.get(sid)
                if (
                    fresh is not None and fresh.created_at == rec.created_at
                    and fresh.launch_id == rec.launch_id and fresh.venue_id == rec.venue_id
                    and retry_is_current(sid, stop_seq)
                    and await reconcile_startup_receipts_locked(
                        facade, fresh, restore_progress=True, timeout=deadline - loop.time(),
                        is_current=lambda: loop.time() < deadline and retry_is_current(sid, stop_seq),
                    )
                ):
                    return await _reattach_with_admission(sid, fresh, stop_seq)
        return None, None, None

    async def _probe_existing(sid: str, eff_actor: SessionActor, eff_driver: Any) -> tuple[bool | None, Any, Any]:
        return (await probe_adopted_turn_state(facade, sid, eff_actor), eff_actor, eff_driver)

    ProbeTag = tuple[str, Any, Any, Any, Any, int, bool]
    probes: dict[asyncio.Task[tuple[bool | None, Any, Any]], ProbeTag] = {}
    reattach_due: list[tuple[CoreV2SessionRecord, ProbeTag]] = []
    for sid in sorted(_adopted_candidate_ids(facade)):
        rec = facade._registry.get(sid)
        actor = facade._engine.get_actor(sid)
        driver = getattr(actor, "driver", None) if actor is not None else None
        client = getattr(driver, "acp_client", None) if driver is not None else None
        if (
            facade._turn_lock_for(sid).locked()
            or facade._is_stopping(sid, actor=actor)
            or facade._is_starting(sid, actor=actor)
        ):
            continue
        if rec is None:
            clear_adopted_turn_mark(facade, sid, client=client)
            continue
        in_progress: set[str] = facade.__dict__.setdefault("_adoptions_in_progress", set())
        if sid in facade._reattach_pending and not (sid in in_progress and actor is not None and driver is not None):
            holder = _backoff_holder(facade, sid, client)
            if adopted_turn.backed_off(holder):
                continue
            stop_seq = facade._stop_seqs().get(sid, 0)
            reattach_due.append((rec, (sid, actor, driver, client, holder, stop_seq, True)))
            continue
        if actor is None:
            if rec.state is SessionState.STOPPED:
                clear_adopted_turn_mark(facade, sid, client=client)
            continue
        if actor.snapshot().state is SessionState.STOPPED:
            clear_adopted_turn_mark(facade, sid, client=client)
            continue
        holder = _backoff_holder(facade, sid, client)
        if adopted_turn.backed_off(holder):
            continue
        stop_seq = facade._stop_seqs().get(sid, 0)
        probes[asyncio.ensure_future(_probe_existing(sid, actor, driver))] = (
            sid,
            actor,
            driver,
            client,
            holder,
            stop_seq,
            False,
        )

    tasks: set[asyncio.Task[Any]] = set(probes)
    if reattach_due:
        census = asyncio.create_task(startup_end_candidates(
            facade, [rec for rec, _tag in reattach_due], timeout=deadline - loop.time(),
        ))
        tasks.add(census)
        for rec, tag in reattach_due:
            retry = asyncio.create_task(_retry_reattach_pending(rec, census, tag[5]))
            probes[retry] = tag
            tasks.add(retry)
    if not tasks:
        return []

    try:
        done, pending = await asyncio.wait(tasks, timeout=max(0.0, deadline - loop.time()))
    except BaseException:
        unfinished = [t for t in tasks if not t.done()]
        for task in unfinished:
            task.cancel()
        if unfinished:
            with contextlib.suppress(BaseException):
                await asyncio.wait(unfinished, timeout=adopted_turn._CANCEL_GRACE_S)
        for task in tasks:
            if task.done() and not task.cancelled():
                with contextlib.suppress(BaseException):
                    task.exception()
        raise

    for task in pending:
        task.cancel()
    if pending:
        await asyncio.wait(pending, timeout=adopted_turn._CANCEL_GRACE_S)

    settled: list[str] = []
    for task, (sid, actor, driver, client, holder, stop_seq, is_reattach_retry) in probes.items():
        probed_actor, probed_driver = actor, driver
        if task in done and not task.cancelled():
            try:
                state, probed_actor, probed_driver = task.result()
            except Exception:
                state = None
        else:
            state = None
        # Discard stale probe results if the session's actor/driver/stop generation
        # changed or a lifecycle transition began while the probe was in flight.
        cur_actor = facade._engine.get_actor(sid)
        cur_driver = getattr(cur_actor, "driver", None) if cur_actor is not None else None
        cur_client = getattr(cur_driver, "acp_client", None) if cur_driver is not None else None
        if (
            (probed_actor is not None and (cur_actor is not probed_actor or cur_driver is not probed_driver))
            or facade._stop_seqs().get(sid, 0) != stop_seq
            or facade._is_starting(sid, actor=cur_actor)
            or facade._is_stopping(sid, actor=cur_actor)
        ):
            continue
        adopted_turn.record_turn_state(holder, state)
        if state is False and (is_reattach_retry or sid not in facade._reattach_pending):
            clear_adopted_turn_mark(facade, sid, client=cur_client or client)
            if cur_actor is not None:
                facade._sync_record(cur_actor.snapshot())
            settled.append(sid)
    return settled


def active_async_busy_items(
    facade: CoreV2SessionFacade,
    session_id: str,
    actor: SessionActor | None,
    *,
    include_in_flight: bool = False,
    allow_unadopted: bool = False,
) -> list[str]:
    """Return active async obligations (subagents, shells, schedules, subscriptions) for a v2 session."""
    from agent_bridge.session_activity import (
        _has_live_continuation,
        _pending_interaction_count,
        _pending_tool_ids,
        active_status_subscriptions,
    )

    items: list[str] = list(facade._active_background_tasks(actor))
    driver = actor.driver if actor is not None else None
    client = getattr(driver, "acp_client", None) if driver is not None else None
    if not allow_unadopted and driver is not None and hasattr(driver, "acp_client") and client is None:
        # Attached Host whose ACP client is not yet connected/restored cannot be
        # assumed empty: fail closed until adoption restores durable activity.
        items.append("unadopted_host")
    if client is not None:
        shells = getattr(client, "active_background_shells", None)
        if isinstance(shells, list):
            items.extend(f"shell:{s}" for s in shells)
        scheds = getattr(client, "active_schedules", None)
        if isinstance(scheds, list):
            items.extend(f"schedule:{s}" for s in scheds)
        if include_in_flight and not bool(getattr(client, "_prompt_in_flight", False)):
            items.extend(f"tool:{tid}" for tid in _pending_tool_ids(client))
            if _has_live_continuation(client):
                items.append("out_of_turn_continuation")
            if _pending_interaction_count(client) > 0:
                items.append("pending_interaction")
    rec = facade._registry.get(session_id)
    acp_sid = rec.acp_session_id if rec is not None else None
    for sub_id in active_status_subscriptions(facade._legacy_db(), session_id, acp_sid):
        items.append(f"subscription:{sub_id}")
    return items


async def stop_session_if_quiescent(
    facade: CoreV2SessionFacade,
    sid: str,
    *,
    reap_host: bool,
    allow_background_recovery: bool | None,
    dedup_key: str | None,
) -> Any:
    """Atomically stop ``sid`` under its turn lock only if fully quiescent."""
    from agent_bridge.session_activity import evaluate_session_quiescence
    from agent_bridge.session_manager import SessionBusyError
    from .session_lineage import require_resolved_reap_origin, unresolved_launch_origin

    def reap_origin() -> str | None:
        return unresolved_launch_origin(facade._registry, sid)

    async with facade._turn_lock_for(sid):
        facade._reconcile_pending_receipt_turns(sid)
        fresh = facade._require_record(sid)
        if sid in facade._reattach_pending or facade._has_active_turn_task(sid):
            reason = "reattach_pending" if sid in facade._reattach_pending else "running_turn"
            raise SessionBusyError(sid, [reason])
        actor = await facade._ensure_actor_for_record(fresh)
        if reap_host:
            actor._require_ordinary_reap_allowed()
            require_resolved_reap_origin(reap_origin(), sid)
        snap_now = actor.snapshot()
        has_pending_queue = (
            facade._registry.count_pending_prompts(sid) > 0
            or facade._oldest_legacy_managed_created_at(sid) is not None
            or facade._registry.peek_next_admitted_turn(sid) is not None
            or bool(facade._registry.list_pending_receipt_turns(sid))
        )

        def _transition_busy_reason() -> str | None:
            if actor.is_starting or actor._in_flight_launch is not None or actor._ensure_lock.locked():
                return "starting"
            if actor.is_stopping:
                return "stopping"
            return None

        transition_reason = _transition_busy_reason()
        if transition_reason is not None:
            raise SessionBusyError(sid, [transition_reason])
        if reap_host and snap_now.state is SessionState.STOPPED and not has_pending_queue:
            # Always confirm Host absence via transport rather than trusting _confirmed_stopped
            # (on_child_exit() sets _confirmed_stopped before Host retirement drains), revalidate
            # actor state/transition flags after awaiting, and persist durable STOPPED state.
            if dedup_key is not None:
                from .operations import OperationStatus

                coordinator = actor._coordinator
                scope = f"session:{sid}"
                recorded = await coordinator._run_store(
                    coordinator._store.acquire, scope=scope, dedup_key=dedup_key, kind="stop", payload={},
                )
                if recorded.record.status is OperationStatus.FAILED:
                    raise RuntimeError(recorded.record.error or "stop failed")
            regs = await actor._transport.list_registrations(sid)
            actor._require_ordinary_reap_allowed()
            require_resolved_reap_origin(reap_origin(), sid)
            snap_after = actor.snapshot()
            post_reason = _transition_busy_reason()
            if post_reason is not None:
                raise SessionBusyError(sid, [post_reason])
            if snap_after.state is not SessionState.STOPPED:
                raise SessionBusyError(sid, [f"state:{snap_after.state.value}"])
            if (
                facade._registry.count_pending_prompts(sid) > 0
                or facade._oldest_legacy_managed_created_at(sid) is not None
                or facade._registry.peek_next_admitted_turn(sid) is not None
                or bool(facade._registry.list_pending_receipt_turns(sid))
            ):
                raise SessionBusyError(sid, ["pending_queue"])
            if regs:
                raise SessionBusyError(sid, ["detached_host_alive"])
            actor._confirmed_stopped = True
            facade._adopted_hosts.discard(sid)
            facade._reattach_pending.discard(sid)
            facade._sync_record(snap_after, background_recovery_enabled=False)
            if dedup_key is not None and recorded.record.status is OperationStatus.PENDING:
                await coordinator._run_store(
                    coordinator._store.complete, scope=scope, dedup_key=dedup_key,
                    result={"session_id": sid, "state": snap_after.state.value},
                )
            return facade._view_from_record(facade._require_record(sid), snapshot=snap_after)
        if snap_now.state is SessionState.DISCONNECTED or actor.driver is None:
            raise SessionBusyError(sid, ["disconnected"])
        if (
            snap_now.state is SessionState.RUNNING
            or await facade._is_adopted_turn_live(sid, actor)
        ):
            raise SessionBusyError(sid, ["running_turn"])
        if has_pending_queue:
            raise SessionBusyError(sid, ["pending_queue"])
        view = facade._view_from_record(fresh, snapshot=actor.snapshot())
        q = evaluate_session_quiescence(view, facade)
        if not q.quiescent:
            raise SessionBusyError(sid, q.async_busy_items() or q.busy_reasons)
        bg_recovery = False if allow_background_recovery is None else bool(allow_background_recovery)
        with facade._stopping_scope(sid, dedup_key=dedup_key):
            if not reap_host:
                snap = await actor.detach(cancel_turn=False, force_cancel=False)
                facade._adopted_hosts.discard(sid)
                facade._reattach_pending.discard(sid)
                facade._sync_record(snap, background_recovery_enabled=bg_recovery)
            else:
                snap = await actor.stop(dedup_key=dedup_key, reap_origin=reap_origin)
                facade._event_log_for(sid).append("host_child_retired", {"launch_id": fresh.launch_id})
                facade._adopted_hosts.discard(sid)
                facade._reattach_pending.discard(sid)
                facade._sync_record(snap, background_recovery_enabled=False)
        return facade._view_from_record(facade._require_record(sid), snapshot=snap)


_PRE_RESTART_RECOVERABLE_V2 = frozenset(
    {
        SessionState.IDLE,
        SessionState.RUNNING,
        SessionState.DISCONNECTED,
        SessionState.STOPPED,
    },
)


def record_v2_reattach_outcomes(
    facade: CoreV2SessionFacade,
    eligible_states: dict[str, SessionState],
    outcomes: list[tuple[str, bool]],
) -> None:
    """Track previously active/recoverable V2 sessions left stopped after reattachment."""
    unreattached = getattr(facade, "_unreattached_v2_sessions", None)
    if not isinstance(unreattached, set):
        return
    for sid, attached in outcomes:
        if attached:
            unreattached.discard(sid)
            continue
        if eligible_states.get(sid) not in _PRE_RESTART_RECOVERABLE_V2:
            unreattached.discard(sid)
            continue
        rec = facade._registry.get(sid)
        if rec is None or not rec.background_recovery_enabled:
            unreattached.discard(sid)
            continue
        actor = facade._engine.get_actor(sid)
        current_state = actor.snapshot().state if actor is not None else rec.state
        if current_state is SessionState.STOPPED:
            unreattached.add(sid)
        else:
            unreattached.discard(sid)


def unreattached_v2_restart_sessions(facade: CoreV2SessionFacade) -> list[str]:
    """Union previously active/idle legacy and V2 sessions still stopped after restart."""
    result: set[str] = set()
    legacy_fn = getattr(facade._legacy, "unreattached_restart_sessions", None)
    if callable(legacy_fn):
        result.update(str(sid) for sid in legacy_fn())
    unreattached = getattr(facade, "_unreattached_v2_sessions", None)
    if isinstance(unreattached, set):
        stale: list[str] = []
        for sid in list(unreattached):
            rec = facade._registry.get(sid)
            if rec is None or not rec.background_recovery_enabled:
                stale.append(sid)
                continue
            actor = facade._engine.get_actor(sid)
            current_state = actor.snapshot().state if actor is not None else rec.state
            if current_state is SessionState.STOPPED:
                result.add(sid)
            else:
                stale.append(sid)
        for sid in stale:
            unreattached.discard(sid)
    return sorted(result)

