"""Relaunch a session's agent under a local Session Host (resume, recreate, resync).

A session start runs a local agent, and an unelevated command whose agent
runs on this machine, as the child of a local Session Host. This module lets
a resume, recreate or resync that launches a new agent for such a session do
the same, instead of running it as a bridge-owned process that a bridge
restart, cutover or drain would end. Nothing calls it yet: resume, recreate
and resync start using it once the per-session owner serializes their
handlers (``efforts/active/installation-independent-sessions/session-owner.md``,
section 5).

A relaunch decides before it changes anything, in two steps:

- :func:`prepare_relaunch` selects the launch and runs a command's pre-launch
  work (:func:`~agent_bridge.hosted_transport_prepare.prepare_hosted_launch`),
  refusing a command a local Session Host must not run. The session's indexed
  launch stays in place. Other targets (an SSH agent, an elevated agent, an
  agent-containers member) have no local relaunch; the caller keeps its own
  path for them.
- :func:`relaunch_hosted` settles a launch an earlier failure left unsettled
  and refuses while a previous launch's processes may still run. Only then
  does it retire the indexed launch and start the prepared one.

A hosted client's shutdown only detaches from its Host, which never stops on
its own under the ``acp`` lifetime policy. A round that fails, or is
cancelled, after its launch connected therefore retires that launch through
:class:`RelaunchRound`, so no Host outlives the attempt that started it.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import hosted_cleanup_pending
from .committed_cleanup import run_owned
from .hosted_transport_prepare import (
    _UNSETTLED,
    HostedLaunch,
    _settle_unsettled,
    hostable_locally,
    prepare_hosted_launch,
    spawner_stderr_tail,
)

if TYPE_CHECKING:
    from .acp_client import AcpClient
    from .connect import ConnectTracker
    from .hosted_transport_launch import HostedLaunchCustody
    from .session_manager import Session, SessionManager
    from .transport import SpawnTarget

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreparedLaunch:
    """A relaunch selected and prepared while the session's launch still runs.

    ``hosted`` is a command transport's prepared child; ``None`` for a local
    agent, whose launch the Session Host connection resolves itself.
    """

    target: SpawnTarget
    hosted: HostedLaunch | None = None

    @property
    def kind(self) -> str:
        """``"local"`` (a local agent) or ``"command"`` (a command transport)."""
        return "local" if self.hosted is None else "command"


async def prepare_relaunch(
    target: SpawnTarget, *, session_id: str, tracker: ConnectTracker | None = None,
) -> PreparedLaunch | None:
    """Select and prepare ``target``'s local Session Host relaunch.

    ``None`` when ``target`` has none (the caller keeps its own path). A
    command routed to a local Session Host is prepared, or refused (see
    :func:`~agent_bridge.hosted_transport_prepare.refuse_unhostable`), here.
    That work changes nothing a running launch depends on: an elevated
    command, whose preparation can restart its relay daemon, has no local
    relaunch.
    """
    if target.type == "local":
        return PreparedLaunch(target)
    if not hostable_locally(target):
        return None
    hosted = await prepare_hosted_launch(target, tracker=tracker, session_id=session_id)
    return PreparedLaunch(target, hosted)


class RelaunchRound:
    """One relaunch attempt: the launch it started, retired if the attempt fails.

    ``started`` is ``"local"`` (a local agent under a Session Host indexed for
    the session), ``"command"`` (a command transport under :attr:`custody`)
    or ``None`` (nothing connected; a failed connect cleaned up after itself).
    """

    def __init__(self, manager: SessionManager) -> None:
        self.custody: HostedLaunchCustody = manager._hosted_launch_custody()
        self.started: str | None = None

    async def stderr_tail(self) -> str:
        """The command transport's captured stderr tail (``""`` for any other)."""
        return await asyncio.to_thread(spawner_stderr_tail, self.custody)

    async def retire(self, manager: SessionManager, session: Session, reason: str) -> None:
        """Stop and retire the launch this round started, if any.

        A command launch is reaped through its custody; one whose reap does not
        finish stays unsettled for the session, so its next launch settles it
        first. A local launch is retired like any indexed launch before a
        relaunch; an exit that is not confirmed raises and leaves its record
        marked ``retiring``, which refuses the next launch until it is.
        """
        started, self.started = self.started, None
        if started is None:
            return
        sid = session.session_id
        if started == "command":
            try:
                await self.custody.reap(manager, sid, reason)
            finally:
                if self.custody.spawned is not None and self.custody.reaped is None:
                    _UNSETTLED[sid] = self.custody
            return
        await manager._retire_before_owned_spawn(session, reason=reason)

    async def retire_owned(self, manager: SessionManager, session: Session, reason: str) -> bool:
        """:meth:`retire`, finished through a cancellation; whether one landed meanwhile.

        The round is the launch's only holder, so a cancellation of the caller
        is held until the retirement ends and reported (``True``) for the
        caller to re-raise. A failure is logged; the retirement's durable state
        refuses a relaunch beside a launch that may still run.
        """
        if self.started is None:
            return False
        return await run_owned(
            functools.partial(self.retire, manager, session, reason),
            f"Retiring the relaunch of session {session.session_id}",
        )


async def relaunch_hosted(
    manager: SessionManager,
    session: Session,
    *,
    prepared: PreparedLaunch,
    on_acp_event: Any,
    permission_callback: Any | None,
    load_session_id: str | None,
    relaunch: RelaunchRound,
    suppress_replay: bool = True,
    keep_auto_approve: bool = False,
    session_cwd: str | None = None,
) -> tuple[AcpClient, str]:
    """Retire ``session``'s indexed launch, then start ``prepared`` under a local Session Host.

    The caller holds the session's lifecycle lock. A launch an earlier failure
    left unsettled, or a previous launch whose processes may still run,
    refuses before anything is retired. ``load_session_id`` loads that native
    session; ``None`` creates a new one. ``relaunch.started`` is set only once
    the new launch connected.
    """
    from .connect import ConnectTracker
    from .session_manager import _venue_workspace_cwd

    target = prepared.target
    sid = session.session_id
    await _settle_unsettled(manager, sid)
    await hosted_cleanup_pending.require_settled_async(sid)
    await manager._retire_before_owned_spawn(
        session, target, reason="replaced by a hosted relaunch",
    )
    cwd = session_cwd or _venue_workspace_cwd(target)
    if prepared.hosted is None:
        result = await manager._connect_via_session_host(
            target, tracker=ConnectTracker(session_id=sid), session_id=sid,
            on_acp_event=on_acp_event, permission_callback=permission_callback,
            mcp_servers=session.mcp_servers, load_session_id=load_session_id,
            model=session.model_override, effort=session.effort_override,
            suppress_replay=suppress_replay, keep_auto_approve=keep_auto_approve,
            session_cwd=cwd,
        )
    else:
        result = await manager._connect_owned_host(
            session, target=target, hosted=prepared.hosted, on_acp_event=on_acp_event,
            permission_callback=permission_callback, load_session_id=load_session_id,
            suppress_replay=suppress_replay, keep_auto_approve=keep_auto_approve,
            session_cwd=cwd, custody=relaunch.custody,
        )
    relaunch.started = prepared.kind
    log.info("Relaunched session %s under a local Session Host (%s)", sid, prepared.kind)
    return result
