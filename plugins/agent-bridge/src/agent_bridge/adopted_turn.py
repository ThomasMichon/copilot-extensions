"""A reattached Session Host's own turn: unknown counts as live, inspection is bounded.

After a bridge restart ``_reattach_one`` marks the new client adopted: its
Host may still run a turn that no local prompt task owns. Every question
whether such a turn is live -- prompt admission (before and after an implicit
resume), queued delivery, resync, an explicit stop and the heartbeat -- goes
through :func:`turn_live`, which counts a Host that cannot answer (no
inspection support, unreachable, timed out, invalid) as still running: a
prompt queues behind it, a resync refuses it and it stays non-reapable. Only
a Host reporting no turn in flight, with reliable turn tracking, clears the
mark; an older Host without that capability stays unknown, so live. A client
whose transport dropped is not inspected by prompt admission at all: the
prompt first drives the session's fenced recovery, then asks the recovered
Host. Unknown stays live only while the launch is unresolved
(:func:`host_gone`).

A Host that could not answer is not asked again until its backoff expires
(kept on the client, so per launch and endpoint), and the heartbeat inspects
every due Host at once under one deadline (:func:`inspect_due`), so a set of
unreachable Hosts cannot hold up queued delivery or the rest of the heartbeat.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .session_manager import Session, SessionManager

# One Host's inspection, and the heartbeat's whole pass over every due Host.
INSPECT_TIMEOUT_S = 1.0
INSPECT_BUDGET_S = 2.0
# A Host that cannot answer is asked again after 15 s, doubling to 2 minutes.
BACKOFF_BASE_S = 15.0
BACKOFF_CAP_S = 120.0
_CANCEL_GRACE_S = 0.1
# The cap is reached long before this; it only keeps the power finite.
_MAX_DOUBLINGS = 16
_BACKOFF_ATTR = "adopted_turn_backoff"
_now = time.monotonic


class AdoptedTurnBusyError(ValueError):
    """A reattached Host may still run its own turn.

    A ``ValueError``, so the turns route answers 409 as for any busy session;
    queued admission catches it and queues the prompt behind that turn.
    """


@dataclass
class _Backoff:
    failures: int
    until: float


def is_adopted(client: Any) -> bool:
    return client is not None and getattr(client, "adopted_hosted_turn", False) is True


def backed_off(client: Any) -> bool:
    """Whether ``client``'s Host recently could not answer and is not due again."""
    state = getattr(client, _BACKOFF_ATTR, None)
    return isinstance(state, _Backoff) and _now() < state.until


def record_turn_state(client: Any, state: bool | None) -> None:
    """Apply one inspection: ``False`` clears the adopted mark, ``None`` backs off."""
    if state is None:
        prior = getattr(client, _BACKOFF_ATTR, None)
        failures = (prior.failures if isinstance(prior, _Backoff) else 0) + 1
        delay = min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2 ** min(failures - 1, _MAX_DOUBLINGS))
        setattr(client, _BACKOFF_ATTR, _Backoff(failures, _now() + delay))
        return
    setattr(client, _BACKOFF_ATTR, None)
    if state is False:
        setattr(client, "adopted_hosted_turn", False)


async def hosted_turn_state(hc: Any) -> bool | None:
    """The Host's protocol-observed turn state, or None when it cannot say."""
    from agent_remote_driver.session_host.client import SessionHostClient

    if not isinstance(hc, SessionHostClient):
        return None
    try:
        observed = await hc.inspect(timeout=INSPECT_TIMEOUT_S)
    except Exception:
        return None
    if observed.get("state") != "responsive":
        return None
    snapshot = observed.get("snapshot") or {}
    value = snapshot.get("turn_in_flight")
    if value is True:
        return True
    # "No turn" is evidence only from a Host whose tracking is reliable; an
    # older Host could have missed a prompt split across relay chunks.
    if value is False and snapshot.get("turn_tracking_reliable") is True:
        return False
    return None


async def host_gone(manager: SessionManager, session: Session) -> bool:
    """Whether the launch behind a disconnected client is resolved ended.

    No indexed launch, or a local one whose Host or child exited -- for a
    hosted command launch, only on the positive exit evidence a reap needs.
    A remote launch, or a local one whose state cannot be read, is
    unresolved: its turn stays unknown, so live.
    """
    index = manager._host_index
    rec = index.get(session.session_id) if index is not None else None
    if rec is None:
        return True
    if getattr(rec, "boundary", "local") != "local":
        return False
    if manager._rec_host_alive(rec) and manager._rec_child_alive(rec):
        return False
    from .hosted_transport_launch import hosted_reap_authorized, is_hosted_transport

    return not is_hosted_transport(rec) or await asyncio.to_thread(hosted_reap_authorized, rec)


async def turn_live(manager: SessionManager, session: Session) -> bool:
    """Whether an adopted Host may still run a turn this bridge did not start.

    Only an adopted client consults its Host; one backing off is live without
    being asked again. A disconnected client whose launch has ended runs no
    turn; its recovery replaces the client, and with it the mark.
    """
    client = session.client
    if not is_adopted(client):
        return False
    if not getattr(client, "is_running", True) and await host_gone(manager, session):
        return False
    if backed_off(client):
        return True
    state = await hosted_turn_state(manager._session_host_client(session))
    record_turn_state(client, state)
    return state is not False


async def inspect_due(manager: SessionManager, sessions: Iterable[Session]) -> list[Session]:
    """Inspect every due adopted Host concurrently, within :data:`INSPECT_BUDGET_S`.

    Due: adopted, not inside a lifecycle operation and not backing off. A
    Host still unanswered at the deadline counts as unknown (live, backed
    off). Returns the sessions whose Host confirmed its turn ended.
    """
    probes: dict[asyncio.Task[bool | None], tuple[Session, Any]] = {}
    for session in sessions:
        client = session.client
        if not is_adopted(client) or session._lifecycle_lock.locked() or backed_off(client):
            continue
        hc = manager._session_host_client(session)
        probes[asyncio.ensure_future(hosted_turn_state(hc))] = (session, client)
    if not probes:
        return []
    done, pending = await asyncio.wait(probes, timeout=INSPECT_BUDGET_S)
    for task in pending:
        task.cancel()
        task.add_done_callback(_consume)
    if pending:
        await asyncio.wait(pending, timeout=_CANCEL_GRACE_S)
    ended: list[Session] = []
    for task, (session, client) in probes.items():
        answered = task in done and not task.cancelled() and task.exception() is None
        state = task.result() if answered else None
        record_turn_state(client, state)
        if state is False and session.client is client:
            ended.append(session)
    return ended


def _consume(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        task.exception()
