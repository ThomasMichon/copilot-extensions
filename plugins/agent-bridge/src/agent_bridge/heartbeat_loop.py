"""The daemon's liveness heartbeat and its idle gate.

Each tick runs owned cold recovery and then, once session maintenance is
ready, the per-session maintenance steps. Those steps only act on a session
that is RUNNING, holds a client, has a retained non-terminal Session Host
record, or owes a queue recovery whose backoff has elapsed, and on a
far-side Host stop that is due for a retry (see ``heartbeat_work_pending``).
While no session qualifies they are provable no-ops, so a tick skips them
and their governance rechecks. Once a full (ready) cold-recovery pass has
run, an idle tick also stays entirely in memory until that pass is
``idle_interval`` old.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

log = logging.getLogger("agent-bridge")


class HeartbeatSessions(Protocol):
    def heartbeat_work_pending(self) -> bool: ...

    def note_heartbeats(self, now: float | None = None) -> int: ...

    async def recover_disconnected_hosts(self) -> int: ...

    async def refresh_host_reapable(self) -> None: ...

    async def retry_remote_retirements(self) -> int: ...

    async def reconcile_wedged_running(self, now: float | None = None) -> int: ...


@dataclass(frozen=True)
class HeartbeatHooks:
    """Collaborators resolved on every tick, so the owner can retune them."""

    interval: Callable[[], float]
    idle_interval: Callable[[], float]
    backoff: Callable[[str], Awaitable[bool]]
    recover_cold: Callable[[], Awaitable[object]]
    maintenance_ready: Callable[[], bool]


def heartbeat_idle(
    sessions: HeartbeatSessions,
    state: object,
    idle_interval: float,
    now: float | None = None,
) -> bool:
    """Whether this tick can skip cold recovery and every maintenance step.

    ``state`` carries ``cold_recovery_ready`` and the monotonic
    ``cold_recovery_full_pass_at`` stamped by each ready cold-recovery pass.
    Before the first ready pass the tick always runs, so the transition that
    makes cold recovery ready still gets its immediate full pass.
    """
    full_pass_at = getattr(state, "cold_recovery_full_pass_at", None)
    if not isinstance(full_pass_at, float) or not getattr(state, "cold_recovery_ready", False):
        return False
    now = time.monotonic() if now is None else now
    return now - full_pass_at < idle_interval and not sessions.heartbeat_work_pending()


async def run_heartbeat_loop(
    sessions: HeartbeatSessions, state: object, hooks: HeartbeatHooks,
) -> None:
    while True:
        await asyncio.sleep(hooks.interval())
        if heartbeat_idle(sessions, state, hooks.idle_interval()):
            continue
        try:
            if await hooks.backoff("iteration-boundary:heartbeat"):
                continue
            if await hooks.backoff("pre-mutation:recover-disconnected-hosts"):
                continue
            await hooks.recover_cold()
        except Exception:
            log.warning("Owned cold recovery failed", exc_info=True)
        if not hooks.maintenance_ready() or not sessions.heartbeat_work_pending():
            continue
        await _maintain(sessions, hooks.backoff)


async def _maintain(
    sessions: HeartbeatSessions, backoff: Callable[[str], Awaitable[bool]],
) -> None:
    async def beat() -> None:
        sessions.note_heartbeats()

    steps: tuple[tuple[str, Callable[[], Awaitable[object]], str], ...] = (
        # Stamp transport liveness on each RUNNING session with a live client.
        ("pre-mutation:heartbeat", beat, "Liveness heartbeat beat failed"),
        # Liveness-driven reattach (P1): the beat only *detects* a dropped
        # transport (a host-backed session reading `disconnected` while its
        # Session Host + child survive); this *acts* on it, redialing the host
        # and resuming by cursor with no restart and no lost turn.
        (
            "pre-mutation:recover-disconnected-hosts",
            sessions.recover_disconnected_hosts,
            "Liveness-driven reattach failed",
        ),
        # Retry each far-side Host stop that is still unconfirmed; its record
        # is retired only once the stop proves that exact launch gone.
        (
            "pre-mutation:retry-remote-retirements",
            sessions.retry_remote_retirements,
            "Remote Session Host retirement retry failed",
        ),
        # Reconcile each host-backed session's reapable state to its host so a
        # subsequently-lost front can self-reap an idle child (#51). Backstop
        # beneath the precise turn-boundary pushes.
        (
            "pre-mutation:refresh-host-reapable",
            sessions.refresh_host_reapable,
            "Host reapable-state refresh failed",
        ),
        # Eventual-terminal reconciliation (#2384): heal any session wedged in
        # RUNNING with no live turn so it cannot mirror "Responding..." forever.
        # It never touches a progressing or locally-driven turn.
        (
            "pre-mutation:reconcile-wedged-running",
            sessions.reconcile_wedged_running,
            "Wedged-session reconciliation failed",
        ),
    )
    for checkpoint, step, failure in steps:
        try:
            if await backoff(checkpoint):
                return
            await step()
        except Exception:
            log.warning(failure, exc_info=True)
