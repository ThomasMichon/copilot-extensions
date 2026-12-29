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
cancelled, after its launch started therefore retires that launch through
:class:`RelaunchRound`, so no Host outlives the attempt that started it. The
round retires only the launch it started, never one another bridge indexed for
the session meanwhile, and keeps a retirement that did not finish as the
session's unsettled launch until one does.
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
    hostable_locally,
    prepare_hosted_launch,
    settle_local_launch_for_admission,
    spawner_stderr_tail,
)
from .local_retirement_evidence import LocalRetirementIdentity, LocalRetirementMembers, LocalRetirementResult
from .session_host import host_record_v2
from .session_host_launch_fence import LaunchFencePendingError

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


class LocalRetirement:
    """Retire one registered local launch through the launch fence.

    The launch is a relaunch round's, or a start abandoned after its record
    was committed (:class:`~.session_host_launch_custody.UnownedLaunch`).
    The record it holds pins that launch's identity and owner generation, so
    a launch another writer indexed for the session meanwhile -- another
    bridge's relaunch, or an adoption by another generation -- is refused as
    superseded and left alone. A far-side v2 record is never retired here:
    its journal owns it, so it is settled as journaled without a fence call.
    Like a command launch's custody, it reports
    :attr:`reaped` once nothing more is owed: the launch is retired or no
    longer the one registered. ``None`` until then -- also while signalled
    processes have not been seen to exit, as the committed ``retiring`` marker
    alone does not stop the session's next launch -- so
    :func:`~.hosted_transport_prepare._settle_unsettled` keeps it, retries it
    and refuses that launch until the stop is confirmed.
    """

    def __init__(self, record: Any) -> None:
        self.record = record
        self.members = LocalRetirementMembers.from_record(record)
        self.identity = LocalRetirementIdentity.from_record(record)
        self.retirement: LocalRetirementResult | None = None
        self.reaped: dict[str, Any] | None = None

    def accept_retirement(self, result: LocalRetirementResult) -> None:
        if self.reaped is not None or (
            result.identity != self.identity or result.identity != LocalRetirementIdentity.from_record(self.record)
        ):
            return
        self.retirement = result
        if result.settled:
            self.reaped = {"retired": True}

    def settled_for_admission(self) -> bool:
        result = self.retirement
        return bool(result is not None and result.settled
                    and result.identity == LocalRetirementIdentity.from_record(self.record))

    async def reap(self, manager: SessionManager, session_id: str, reason: str) -> None:
        if self.reaped is not None:
            return
        session = manager._sessions.get(session_id)
        # As before any relaunch: a background reap of this session not under
        # the caller's launch lock is waited out first.
        await manager._await_hosted_reap(
            session_id, getattr(session, "_lifecycle_lock", None),
        )
        await self.retire_once(manager, session_id, reason)

    async def retire_once(self, manager: SessionManager, session_id: str, reason: str) -> None:
        """One fenced retirement of the record; :attr:`reaped` once nothing is owed."""
        if self.reaped is not None:
            return
        if self.record is None:  # No index: nothing was registered to retire.
            self.reaped = {"retired": False}
            return
        if host_record_v2.is_v2(self.record):
            # Its journal holds a far-side v2 launch ``live`` until a verified
            # stop releases it; the v1 launch fence fails closed on its row.
            self.reaped = {"retired": False, "journaled": True}
            return
        try:
            result = await manager._reap_launch(self.record, reason)
        except LaunchFencePendingError as exc:
            if exc.local_retirement is not None:
                self.accept_retirement(exc.local_retirement)
            if self.identity is not None:
                raise
            if exc.superseded:
                log.info("The registered launch of session %s is no longer indexed "
                         "(%s); leaving it to its owner", session_id, exc.reason)
                self.reaped = {"retired": False, "superseded": exc.reason}
                return
            # Still owed, even once signalled: a retry re-admits the marked
            # record and retires it only after the processes are seen gone.
            raise
        if isinstance(result, LocalRetirementResult):
            self.accept_retirement(result)
        elif self.identity is None:
            self.reaped = {"retired": True}


class RelaunchRound:
    """One relaunch attempt: the launch it started, retired if the attempt fails.

    ``started`` is ``"local"`` (a local agent under a Session Host, set once
    its launch is indexed for the session and held by :attr:`local`),
    ``"command"`` (a command transport under :attr:`custody`, set once it
    connected) or ``None`` (nothing to retire; a failed connect cleaned up
    after itself).
    """

    def __init__(self, manager: SessionManager) -> None:
        self.custody: HostedLaunchCustody = manager._hosted_launch_custody()
        self.local: LocalRetirement | None = None
        self.started: str | None = None

    def _registered(self, record: Any) -> None:
        self.local = LocalRetirement(record)
        self.started = "local"

    async def stderr_tail(self) -> str:
        """The command transport's captured stderr tail (``""`` for any other)."""
        return await asyncio.to_thread(spawner_stderr_tail, self.custody)

    async def retire(self, manager: SessionManager, session: Session, reason: str) -> None:
        """Stop and retire the launch this round started, if any.

        A command launch is reaped through its custody; a local launch is
        retired through the fence as the record this round registered, so a
        launch another writer indexed since is left alone. One whose
        retirement does not finish -- including a stop signalled under a
        committed ``retiring`` marker but not yet seen to exit -- stays
        unsettled for the session, so its next admission refuses until the
        existing retirement owner settles it.
        """
        started, self.started = self.started, None
        if started is None:
            return
        sid = session.session_id
        holder: Any = self.custody if started == "command" else self.local
        try:
            await holder.reap(manager, sid, reason)
        finally:
            owed = holder.reaped is None and (
                started == "local" or self.custody.spawned is not None
            )
            if owed:
                _UNSETTLED[sid] = holder

    async def retire_owned(self, manager: SessionManager, session: Session, reason: str) -> bool:
        """:meth:`retire`, finished through a cancellation; whether one landed meanwhile.

        The round is the launch's only holder, so a cancellation of the caller
        is held until the retirement ends and reported (``True``) for the
        caller to re-raise. A failure is logged; the session's unsettled
        launch, or the retirement's durable state, refuses a relaunch beside
        a launch that may still run.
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
    session; ``None`` creates a new one. ``relaunch.started`` is set once a
    local launch is indexed (so a later failure of its connect retires it) or
    a command launch connected (its custody reaps a failed connect).
    """
    from .connect import ConnectTracker
    from .session_manager import _venue_workspace_cwd

    target = prepared.target
    sid = session.session_id
    await settle_local_launch_for_admission(manager, sid)
    await hosted_cleanup_pending.require_settled_async(sid)
    await manager._retire_before_owned_spawn(
        session, target, reason="replaced by a hosted relaunch",
    )
    from .subtree_targeting import effective_session_cwd

    cwd = session_cwd or effective_session_cwd(target, _venue_workspace_cwd(target))
    if prepared.hosted is None:
        result = await manager._connect_via_session_host(
            target, tracker=ConnectTracker(session_id=sid), session_id=sid,
            on_acp_event=on_acp_event, permission_callback=permission_callback,
            mcp_servers=session.mcp_servers, load_session_id=load_session_id,
            model=session.model_override, effort=session.effort_override,
            suppress_replay=suppress_replay, keep_auto_approve=keep_auto_approve,
            session_cwd=cwd, on_registered=relaunch._registered,
        )
    else:
        result = await manager._connect_owned_host(
            session, target=target, hosted=prepared.hosted, on_acp_event=on_acp_event,
            permission_callback=permission_callback, load_session_id=load_session_id,
            suppress_replay=suppress_replay, keep_auto_approve=keep_auto_approve,
            session_cwd=cwd, custody=relaunch.custody,
        )
        relaunch.started = "command"
    log.info("Relaunched session %s under a local Session Host (%s)", sid, prepared.kind)
    return result
