"""Cooperative ``agent-bridge stop``: phases, a grace window, and ``--force``.

``stop <session> --grace S`` first asks the agent to wind down, then enforces:

1. ``requested`` -- a wind-down notice is submitted with ``--queue`` semantics:
   it starts a turn on an idle session, or waits durably behind the running
   turn (it never interrupts one).
2. ``acknowledged`` -- the notice's turn ran and the session settled, within
   ``S`` seconds. An agent that ignores it, or never gets to it, is stopped
   anyway when ``S`` runs out; a notice still queued then is withdrawn, so it
   can't surface when the session is later resumed.
3. ``provider_stopped`` -- the provider stop (``POST /sessions/{id}/stop``).
4. ``confirmed`` -- the session reads ``stopped`` (or is gone).

``--force`` skips the notice and the grace (and kills background sub-agent
tasks). Stopping a session that is already stopped or gone is a no-op success,
so repeating a stop is idempotent. A stop whose live Session Host the daemon
cannot reach to cancel its turn (before a restarted daemon reattaches it) is
``unconfirmed``: nothing is committed and the daemon keeps retrying it.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Callable

STOP_NOTICE = (
    "[agent-bridge stop] This session is being stopped. Wind down now: cancel any "
    "scheduled or looping work you started, save anything you still need, and end "
    "your turn. Don't start new work."
)

#: Exit codes: busy matches ``send``'s (a background sub-agent task blocks a
#: non-forced stop); an unconfirmed stop is a plain failure.
STOP_BUSY_EXIT = 75
STOP_UNCONFIRMED_EXIT = 1
#: The daemon is too old for a cooperative stop (``EX_UNAVAILABLE``, as ``send``).
STOP_UNSUPPORTED_EXIT = 69
#: The 409 detail prefix a ``no_resume`` notice gets from a stopped session.
SESSION_STOPPED = "session_stopped"
#: The 409 detail prefix a send gets from a stopping session.
SESSION_STOPPING = "session_stopping"
#: ... and from a session whose client isn't running (not stopped: still stop it).
SESSION_NOT_RUNNING = "session_not_running"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _status(client: Any, session_id: str) -> dict[str, Any] | None:
    """The live session record, or ``None`` when the bridge no longer has one
    running: unknown (404), or only an archived ``read_only`` cold-store record
    of an ended session."""
    from .client import BridgeClientError

    try:
        record = client.get_session(session_id) or None
    except BridgeClientError as exc:
        if exc.status == 404:
            return None
        raise
    if record and record.get("read_only"):
        return None
    return record


def run_stop(
    client: Any,
    session_id: str,
    *,
    grace: float | None = None,
    force: bool = False,
    reap_host: bool = False,
    confirm_timeout: float = 30.0,
    poll: float = 1.0,
    on_phase: Callable[[str], None] | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Run one stop and return its result document (see the module docstring)."""
    from .client import BridgeClientError

    clock, sleep = clock or time.monotonic, sleep or time.sleep
    result: dict[str, Any] = {"session_id": session_id, "outcome": None,
                              "acknowledged": None, "notice": None, "phases": []}

    def phase(name: str) -> None:
        result["phases"].append({"phase": name, "at": _now_iso()})
        if on_phase:
            on_phase(name)

    session = _status(client, session_id)
    # A live record can read STOPPED while its indexed Host is still running
    # a turn across daemon restart. Only the daemon can settle that stop.
    if session is None:
        phase("confirmed")
        result["outcome"] = "already_stopped"
        return result

    phase("requested")
    if grace is not None and not force and session.get("status") in ("idle", "running"):
        from .protocol import COOPERATIVE_STOP_PROTOCOL_VERSION

        if not client.daemon_supports(COOPERATIVE_STOP_PROTOCOL_VERSION):
            # Without it the notice could resume a just-stopped session, or hand
            # off to a successor this stop would never learn about: refuse.
            result.update(outcome="refused_unsupported", error=(
                f"the running agent-bridge daemon predates cooperative stop (HTTP protocol "
                f"{COOPERATIVE_STOP_PROTOCOL_VERSION}); restart it, or stop without --grace"))
            return result
        cooperated = _cooperate(client, session_id, session, grace, result, phase,
                                clock=clock, sleep=sleep, poll=poll)
        if cooperated is None:  # a concurrent stop got there first
            phase("confirmed")
            result["outcome"] = "already_stopped"
            return result
        session_id = cooperated

    try:
        client.stop_session(session_id, force=force, reap_host=reap_host)
    except BridgeClientError as exc:
        if exc.status == 409:
            detail = str(exc.detail)
            # Its live Host could not be reached to cancel the turn: the stop
            # is owed and retried by the daemon, not refused.
            outcome = "unconfirmed" if detail.startswith("stop_unconfirmed") else "refused_busy"
            result.update(outcome=outcome, error=detail)
            return result
        if exc.status != 404:
            raise
    phase("provider_stopped")

    deadline = clock() + confirm_timeout
    while True:
        session = _status(client, session_id)
        if session is None or session.get("status") == "stopped":
            phase("confirmed")
            result["outcome"] = "stopped"
            return result
        if clock() >= deadline:
            result.update(outcome="unconfirmed",
                          error=f"session still reads {session.get('status')!r} after the provider stop")
            return result
        sleep(poll)


def _cooperate(
    client: Any, session_id: str, session: dict[str, Any], grace: float,
    result: dict[str, Any], phase: Callable[[str], None], *,
    clock: Callable[[], float], sleep: Callable[[float], None], poll: float,
) -> str | None:
    """Submit the notice and wait up to ``grace`` for its turn to settle; returns
    the session id to stop, or ``None`` when a concurrent stop already stopped it.
    The notice is ``no_resume``: the daemon never hands it off, resumes or
    respawns for it, so it can't undo a stop racing this one.

    A queued notice is popped before its turn is marked running, so a status
    read in between can show an idle session with the notice already gone. So
    the dequeue has to be seen on one poll, and the settled session on a later
    one, before it counts as acknowledged."""
    from .client import BridgeClientError

    baseline = int(session.get("turn_count") or 0)
    try:
        submitted = client.submit_stop_notice(session_id, STOP_NOTICE)
    except BridgeClientError as exc:
        if exc.status == 409 and str(exc.detail).startswith(SESSION_STOPPED):
            return None
        if exc.status == 409 and (
            str(exc.detail).startswith(SESSION_NOT_RUNNING)
            or str(exc.detail).startswith(SESSION_STOPPING)
        ):
            result["acknowledged"] = False  # nothing can take the notice; the provider stop still runs
            return session_id
        if exc.status != 404:
            raise
        result["acknowledged"] = False  # gone before the notice: stop/confirm handle it
        return session_id
    queue_id = submitted.get("queue_id") if submitted.get("queued") else None
    result["notice"] = {"queued": queue_id is not None, "queue_id": queue_id, "withdrawn": False}
    dequeued_before = queue_id is None  # an immediate notice is running on return
    deadline = clock() + grace
    while True:
        try:
            dequeued_now = dequeued_before or not any(
                p.get("id") == queue_id for p in client.list_pending_queue(session_id))
        except BridgeClientError as exc:
            if exc.status != 404:
                raise
            break  # the session disappeared during the grace window
        current = _status(client, session_id)
        if current is None:
            break
        if (dequeued_before and current.get("status") == "idle"
                and int(current.get("turn_count") or 0) > baseline):
            result["acknowledged"] = True
            phase("acknowledged")
            return session_id
        dequeued_before = dequeued_now
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleep(min(poll, remaining))  # never past the grace deadline
    result["acknowledged"] = False
    if queue_id is not None:
        try:
            client.remove_pending_prompt(session_id, queue_id)
            result["notice"]["withdrawn"] = True
        except BridgeClientError as exc:
            if exc.status != 404:
                raise
            # 404: dispatched meanwhile (the stop cancels its turn) -- or popped,
            # failed to submit and re-enqueued under a new id. The notice's text
            # is its stable identity: withdraw any copy still queued.
            result["notice"]["withdrawn"] = _withdraw_notice_copies(client, session_id)
    return session_id


def _withdraw_notice_copies(client: Any, session_id: str) -> bool:
    from .client import BridgeClientError

    withdrawn = False
    try:
        rows = client.list_pending_queue(session_id)
    except BridgeClientError as exc:
        if exc.status != 404:
            raise
        return False
    for row in rows:
        if row.get("prompt") == STOP_NOTICE:
            try:
                client.remove_pending_prompt(session_id, row["id"])
                withdrawn = True
            except BridgeClientError as exc:
                if exc.status != 404:
                    raise
    return withdrawn
