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


def has_unsettled_adopted_turn(
    facade: CoreV2SessionFacade,
    session_id: str,
    *,
    client: Any = None,
) -> bool:
    """Return True while a reattached Host may still be running an adopted turn."""
    return (
        session_id in facade._adopted_hosts
        or bool(getattr(client, "adopted_hosted_turn", False))
    )


def clear_adopted_turn_mark(
    facade: CoreV2SessionFacade,
    session_id: str,
    *,
    client: Any = None,
) -> None:
    """Clear the adopted-turn mark and any per-session inspect backoff."""
    facade._adopted_hosts.discard(session_id)
    backoffs: dict[str, Any] | None = facade.__dict__.get("_adopted_inspect_backoffs")
    if isinstance(backoffs, dict):
        backoffs.pop(session_id, None)
    if client is not None:
        with contextlib.suppress(Exception):
            client.adopted_hosted_turn = False
        with contextlib.suppress(Exception):
            adopted_turn.record_turn_state(client, False)


def _adopted_candidate_ids(facade: CoreV2SessionFacade) -> set[str]:
    candidates = set(facade._adopted_hosts)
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
                observed = await far_side_client.inspect(
                    tunnel.local_host,
                    tunnel.local_port,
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

    probes: dict[asyncio.Task[bool | None], tuple[str, Any, Any, Any, Any, int]] = {}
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
        probes[asyncio.ensure_future(probe_adopted_turn_state(facade, sid, actor))] = (
            sid,
            actor,
            driver,
            client,
            holder,
            stop_seq,
        )

    if not probes:
        return []

    try:
        done, pending = await asyncio.wait(probes, timeout=eff_budget)
    except BaseException:
        unfinished = [t for t in probes if not t.done()]
        for task in unfinished:
            task.cancel()
        if unfinished:
            with contextlib.suppress(BaseException):
                await asyncio.wait(unfinished, timeout=adopted_turn._CANCEL_GRACE_S)
        for task in probes:
            if task.done() and not task.cancelled():
                with contextlib.suppress(BaseException):
                    task.exception()
        raise

    for task in pending:
        task.cancel()
    if pending:
        await asyncio.wait(pending, timeout=adopted_turn._CANCEL_GRACE_S)

    settled: list[str] = []
    for task, (sid, actor, driver, client, holder, stop_seq) in probes.items():
        if task in done and not task.cancelled():
            try:
                state = task.result()
            except Exception:
                state = None
        else:
            state = None
        # Discard stale probe results if the session's actor/driver/stop generation
        # changed or a lifecycle transition began while the probe was in flight.
        cur_actor = facade._engine.get_actor(sid)
        cur_driver = getattr(cur_actor, "driver", None) if cur_actor is not None else None
        if (
            cur_actor is not actor
            or cur_driver is not driver
            or facade._stop_seqs().get(sid, 0) != stop_seq
            or facade._is_starting(sid, actor=cur_actor)
            or facade._is_stopping(sid, actor=cur_actor)
        ):
            continue
        adopted_turn.record_turn_state(holder, state)
        if state is False:
            clear_adopted_turn_mark(facade, sid, client=client)
            settled.append(sid)
    return settled
