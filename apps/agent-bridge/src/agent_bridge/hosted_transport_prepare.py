"""Prepare and connect a command transport as a local Session Host's child.

A command target whose agent runs on the bridge's own machine keeps all of
its pre-launch work in the bridge -- hosting policy, the environment merge --
but the prepared process then runs as the child of a local Session Host
instead of a bridge-owned process, so a bridge restart, cutover or drain
detaches and reattaches it like any other hosted session. Only unelevated
local ``spawn_command`` providers are meant to take this path. Preparation
still accepts a sudo-wrapped elevated launch and the elevated sub-daemon
relay, but an elevated agent is to run under an elevated Session Host that
the bridge connects to directly, not as the child of an unelevated Host.

:func:`prepare_hosted_launch` describes that child (:class:`HostedLaunch`);
``_HostedTransportMixin._connect_owned_host`` launches it under a
:class:`~agent_bridge.hosted_transport_launch.HostedLaunchCustody` and opens
the ACP session over the Host's reattachable endpoint. Nothing routes a
session here yet. SSH targets are always refused: a Session Host runs on the
agent's machine and never runs ``ssh``, so a mesh SSH target reaches its
agent through a Host on the target machine instead.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from agent_remote_driver.session_host.child_io import stderr_tail as _read_stderr_tail

from . import hosted_cleanup_pending
from .hosted_transport_launch import HostedLaunchCustody, launch_overlay

if TYPE_CHECKING:
    from .acp_client import AcpClient
    from .connect import ConnectTracker
    from .session_manager import Session, SessionManager
    from .transport import SpawnTarget

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class HostedLaunch:
    """A prepared transport launch: what a local Session Host runs as its child.

    ``env`` is an overlay on the Host's environment (see
    :func:`~agent_bridge.hosted_transport_launch.launch_overlay`): it carries
    the child's complete environment plus the names the Host must unset.
    ``boundary`` names the transport in launch timing and in the Host record
    (``command`` or ``elevated``). ``policy_checked`` records that preparation
    already ran the hosting-policy check, so the connector does not repeat it.
    ``cwd`` is the transport child's start directory (the bridge's working
    directory, exactly as a directly owned child had); the Host's state
    directory is separate and is never the child's working directory.
    """

    argv: list[str]
    env: dict[str, str] = field(default_factory=lambda: {})
    cwd: str | None = None
    boundary: str = "command"
    policy_checked: bool = False


def far_side_venue(target: SpawnTarget) -> str | None:
    """Name the far-side venue (``container``/``CodeSpace``) ``target`` needs.

    Such a target runs under its venue's own Session Host; its raw stdio
    command must never be hosted locally instead.
    """
    container = target.container
    if isinstance(container, dict) and container.get("name"):
        return "container"
    codespace = target.codespace
    if isinstance(codespace, dict) and codespace.get("name"):
        return "CodeSpace"
    if target.spawn_command:
        from .session_host.codespace_transport import parse_codespace_target

        if parse_codespace_target(target.spawn_command) is not None:
            return "CodeSpace"
    return None


async def prepare_hosted_launch(
    target: SpawnTarget, *, tracker: ConnectTracker | None = None, session_id: str = "",
) -> HostedLaunch:
    """Run a command target's pre-launch work and describe its hosted child.

    Refuses, rather than guesses, every shape without a local hosted
    transport: a CodeSpace or container target (it runs under its far-side
    Host), an SSH target (it runs under a Host on the target machine, never a
    local Host whose child is an SSH client; a non-retryable ``SSH_TO_TARGET``
    failure) and any other target type.
    """
    from .connect import ConnectError, ConnectStage
    from .transport import prepare_command_launch

    if target.type == "remote-acp":
        raise ValueError("Remote ACP endpoints are connections, not hosted launches")
    venue = far_side_venue(target)
    if venue is not None:
        raise RuntimeError(
            f"A {venue} target must run under its far-side Session Host; "
            "refusing to host its transport command locally"
        )
    if target.type == "ssh" and not target.spawn_command:
        message = (
            f"SSH target {target.host} must run under a Session Host on the "
            "target machine; refusing to host an SSH client locally"
        )
        if tracker is not None:
            tracker.failed(ConnectStage.SSH_TO_TARGET, message, retryable=False)
        raise ConnectError(ConnectStage.SSH_TO_TARGET, message, retryable=False)
    if target.type != "command" and not target.spawn_command:
        raise RuntimeError(
            f"Target type {target.type!r} has no Session Host transport; "
            "refusing to launch it outside a Session Host"
        )
    # The command's own hosting check, elevated relay re-kick and environment
    # merge run here, unchanged; only the process that results is hosted.
    argv, env = await prepare_command_launch(target)
    return HostedLaunch(
        argv=list(argv), env=launch_overlay(env), cwd=_child_cwd(),
        boundary="elevated" if target.elevated else "command", policy_checked=True,
    )


def _child_cwd() -> str | None:
    """The transport child's start directory: the bridge's own, as before hosting.

    A directly owned command child inherited the bridge's working directory,
    so a relative script or config path in its command resolves there; the
    hosted child starts in the same, absolute directory. The Host keeps its
    state under its own state directory, never here. ``None`` (an unreadable
    working directory) lets the Host inherit it as the direct child would.
    """
    try:
        return os.getcwd()
    except OSError:
        return None


# Off-loop stderr-tail reads in flight, held so none is collected mid-read.
_TAIL_READS: set[asyncio.Task[None]] = set()


def child_exit_handler(
    client: Any, stderr_log: str | None, on_event: Callable[[str, dict[str, Any]], Any] | None = None,
) -> Callable[[int], None]:
    """The Host child-exit callback for ``client``, surfacing the stderr tail.

    A hosted transport child writes its stderr to the Host's bounded log, not
    to this frontend. When it exits, the tail is logged, emitted as
    ``acp_child_log`` events and folded into the terminal error, as a
    bridge-owned child's was. The Host may report the exit just before its last
    stderr chunk lands, so the tail is best effort.

    The callback runs synchronously in the ACP relay task, so it notifies the
    client at once and never touches the file there: the tail is read in a
    worker thread afterwards, and folded into the terminal error only while
    the client still carries the error this exit set.
    """
    mark_exited = cast("Callable[[int], None]", client.mark_host_child_exited)
    if not stderr_log:
        return mark_exited
    log_path = stderr_log
    surfaced = False

    async def surface(exit_error: Any) -> None:
        try:
            tail = await asyncio.to_thread(_read_stderr_tail, log_path)
        except Exception:
            log.debug("Could not read hosted child stderr tail", exc_info=True)
            return
        if not tail:
            return
        for line in tail.splitlines():
            log.warning("[child stderr] %s", line)
            if on_event is not None:
                with contextlib.suppress(Exception):
                    on_event("acp_child_log", {"text": line})
        if getattr(client, "_connection_loss_error", None) == exit_error:
            client._connection_loss_error = f"{exit_error}\n{tail}"

    def exited(exit_code: int) -> None:
        nonlocal surfaced
        mark_exited(exit_code)
        if surfaced:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        surfaced = True
        task = loop.create_task(surface(getattr(client, "_connection_loss_error", None)))
        _TAIL_READS.add(task)
        task.add_done_callback(_TAIL_READS.discard)

    return exited


def spawner_stderr_tail(spawner: Any) -> str:
    """The stderr tail a hosted-launch spawner captured (``""`` for any other)."""
    if not isinstance(spawner, HostedLaunchCustody):
        return ""
    return spawner.stderr_tail()


# Failed launches whose reap did not finish, by session: a start that failed
# before its index record existed and whose cleanup hold could not be written
# has no other obligation, so the next launch of the session settles it first.
_UNSETTLED: dict[str, HostedLaunchCustody] = {}


async def _settle_unsettled(manager: Any, session_id: str) -> None:
    """Finish an earlier failed launch's reap; refuse while it is unsettled."""
    custody = _UNSETTLED.get(session_id)
    if custody is None:
        return
    with contextlib.suppress(Exception):
        await custody.reap(manager, session_id, "settling an earlier failed launch")
    if custody.reaped is None:
        raise hosted_cleanup_pending.HostedCleanupPendingError()
    if _UNSETTLED.get(session_id) is custody:
        del _UNSETTLED[session_id]


class _HostedTransportMixin:
    """Connect a command target's ACP session through a local Session Host."""

    def _hosted_launch_custody(self) -> HostedLaunchCustody:
        manager = cast("SessionManager", self)
        # An index without a durable file (a test double or an unconfigured
        # bridge) leaves retention unknown, so launches prune no logs.
        index_file = getattr(manager._host_index, "_path", None)
        return HostedLaunchCustody(
            index_path=str(index_file) if index_file is not None else None,
            unexpected_reap_seconds=manager._session_host_unexpected_reap_seconds,
            active_reap_seconds=manager._session_host_active_reap_seconds,
            ready_timeout=manager._timeouts.session_host_ready,
        )

    async def _connect_owned_host(
        self,
        session: Session,
        *,
        on_acp_event: Any,
        permission_callback: Any | None,
        tracker: ConnectTracker | None = None,
        load_session_id: str | None = None,
        target: SpawnTarget | None = None,
        suppress_replay: bool = True,
        keep_auto_approve: bool = False,
        session_cwd: str | None = None,
        custody: HostedLaunchCustody | None = None,
        model: str | None = None,
        effort: str | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
    ) -> tuple[AcpClient, str]:
        """Launch ``session``'s command transport under a local Session Host.

        Refuses while a previous launch of the session has processes not yet
        seen to exit. A failure or cancellation retires whatever Host this
        call started, through its custody; a reap that does not finish keeps
        that custody for the session, and the next call settles it before
        admitting another launch.
        """
        from .connect import ConnectTracker
        from .elevated import relay_agent_for
        from .owned_workspace import prepare_session as prepare_owned_workspace
        from .session_manager import _default_cwd, _venue_workspace_cwd

        manager = cast("SessionManager", self)
        await _settle_unsettled(manager, session.session_id)
        await asyncio.to_thread(hosted_cleanup_pending.require_settled, session.session_id)
        await prepare_owned_workspace(session, manager._db)
        target = target if target is not None else session.target
        tracker = tracker if tracker is not None else ConnectTracker(session_id=session.session_id)
        custody = custody if custody is not None else self._hosted_launch_custody()
        try:
            hosted = await prepare_hosted_launch(target, tracker=tracker, session_id=session.session_id)
            custody.capture_stderr = True
            # A sudo-wrapped child runs as another user; the elevated relay
            # client (its command re-resolved by preparation) runs as this one.
            custody.elevated = (
                hosted.boundary == "elevated" and relay_agent_for(target.spawn_command) is None
            )
            return await manager._connect_via_session_host(
                target, tracker=tracker, session_id=session.session_id,
                on_acp_event=on_acp_event, permission_callback=permission_callback,
                mcp_servers=mcp_servers if mcp_servers is not None else session.mcp_servers,
                spawner=custody, hosted_launch=hosted, privileged_session=session,
                load_session_id=load_session_id,
                model=model if model is not None else session.model_override,
                effort=effort if effort is not None else session.effort_override,
                suppress_replay=suppress_replay, keep_auto_approve=keep_auto_approve,
                session_cwd=(
                    session_cwd or _venue_workspace_cwd(target) or target.cwd or _default_cwd(target)
                ),
            )
        except BaseException:
            try:
                with contextlib.suppress(Exception):
                    await custody.reap(manager, session.session_id, "hosted launch failed")
            finally:
                if custody.spawned is not None and custody.reaped is None:
                    _UNSETTLED[session.session_id] = custody
            raise
