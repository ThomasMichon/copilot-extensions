"""Prepare and connect a same-machine command agent under a local Session Host.

A Session Host runs on its agent's own machine, with the agent's privilege.
A local Session Host therefore hosts only an unelevated command whose agent
runs on this machine (a local provider command): the command keeps all of its
pre-launch work in the bridge -- hosting policy and the environment merge --
but the prepared process then runs as the child of a local Session Host
instead of a bridge-owned process, so a bridge restart, cutover or drain
detaches and reattaches it like any other hosted session.

:func:`hostable_locally` selects those targets at session start, and for a
relaunch (:mod:`agent_bridge.hosted_relaunch`);
:func:`prepare_hosted_launch` describes the child (:class:`HostedLaunch`) and
refuses every other shape (:func:`refuse_unhostable`);
``_HostedTransportMixin._connect_owned_host`` launches it under a
:class:`~agent_bridge.hosted_transport_launch.HostedLaunchCustody` and opens
the ACP session over the Host's reattachable endpoint.

Never hosted locally: an SSH target or an SSH client command (its agent runs
under a Session Host on the target machine), a CodeSpace or container venue
(under its far-side Host), an agent-containers member (its agent runs inside
the member) and an elevated agent (under an elevated Session Host), whether
the target is marked elevated or its command runs behind an explicit
elevation wrapper such as ``sudo -A``.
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
from .hosted_transport_launch import HostedLaunchCustody, exact_hosted_index_record, launch_overlay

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
    (``command``). ``policy_checked`` records that preparation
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


def _elevation_wrapper(target: SpawnTarget) -> str | None:
    """The explicit elevation wrapper (``sudo -A ...``) a command runs behind.

    ``None`` for an SSH or CodeSpace client or an uninspectable command (an
    unknown wrapper option, ``env -S``), which :func:`prepare_hosted_launch`
    refuses loudly instead.
    """
    from .ssh_command_guard import elevation_wrapper_in, refuse_remote_client_command

    try:
        refuse_remote_client_command(target.spawn_command, what="The command")
        return elevation_wrapper_in(target.spawn_command)
    except ValueError:
        return None


def _local_host_refusal(target: SpawnTarget) -> str | None:
    """Why ``target``'s agent cannot run under a local Session Host (``None``: it can)."""
    from .transport import _is_agent_containers_target

    if target.type == "remote-acp":
        return "Remote ACP endpoints are connections, not hosted launches"
    venue = far_side_venue(target)
    if venue is not None:
        return (
            f"A {venue} target must run under its far-side Session Host; "
            "refusing to host its transport command locally"
        )
    if target.type == "ssh":
        return (
            f"SSH target {target.host!r} must run under a Session Host on its target "
            "machine; refusing to host its SSH transport under a local Session Host"
        )
    if target.type != "command" and not target.spawn_command:
        return (
            f"Target type {target.type!r} has no Session Host transport; "
            "refusing to launch it outside a Session Host"
        )
    if target.elevated:
        return (
            "An elevated agent must run under an elevated Session Host; refusing "
            "to host it under an unelevated local Session Host"
        )
    if (wrapper := _elevation_wrapper(target)) is not None:
        return (
            f"The command runs its agent behind an elevation wrapper ({wrapper!r}); an "
            "elevated agent must run under an elevated Session Host; refusing to host "
            "it under an unelevated local Session Host"
        )
    if _is_agent_containers_target(target):
        return (
            "An agent-containers member runs its agent inside the member; refusing "
            "to host its exec client under a local Session Host"
        )
    return None


def hostable_locally(target: SpawnTarget) -> bool:
    """Whether session start runs ``target`` under a local Session Host.

    True for an unelevated command whose agent runs on this machine; an SSH
    or CodeSpace client command, or one whose program ``env -S`` hides, is
    still routed here so that :func:`prepare_hosted_launch` refuses it loudly.
    """
    return _local_host_refusal(target) is None


def refuse_unhostable(target: SpawnTarget, *, tracker: ConnectTracker | None = None) -> None:
    """Refuse, rather than guess, every command a local Session Host must not run.

    See the module docstring: an SSH target fails as a non-retryable
    ``SSH_TO_TARGET`` :class:`~agent_bridge.connect.ConnectError`, a remote
    ACP endpoint as ``ValueError``, everything else (an SSH or CodeSpace
    client command, or one whose program cannot be inspected, included) as
    ``RuntimeError``.
    """
    from .connect import ConnectError, ConnectStage
    from .ssh_command_guard import refuse_remote_client_command

    refusal = _local_host_refusal(target)
    if refusal is None:
        try:
            refuse_remote_client_command(target.spawn_command, what="The command")
        except ValueError as exc:  # an SSH/CodeSpace client, or uninspectable
            refusal = f"{exc}; it never runs under a local Session Host"
    if refusal is not None:
        if target.type == "ssh":
            if tracker is not None:
                tracker.failed(ConnectStage.SSH_TO_TARGET, refusal, retryable=False)
            raise ConnectError(ConnectStage.SSH_TO_TARGET, refusal, retryable=False)
        raise (ValueError if target.type == "remote-acp" else RuntimeError)(refusal)


async def prepare_hosted_launch(
    target: SpawnTarget, *, tracker: ConnectTracker | None = None, session_id: str = "",
) -> HostedLaunch:
    """Run a command target's pre-launch work and describe its hosted child.

    Refuses every shape a local Session Host must not run
    (:func:`refuse_unhostable`) before any pre-launch work.
    """
    from .transport import prepare_command_launch

    refuse_unhostable(target, tracker=tracker)
    # The command's own hosting check and environment merge run here,
    # unchanged; only the process that results is hosted.
    argv, env = await prepare_command_launch(target)
    return HostedLaunch(
        argv=list(argv), env=launch_overlay(env), cwd=_child_cwd(), policy_checked=True,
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
# before its index record existed and whose cleanup hold could not be written,
# or a relaunch whose retirement did not confirm its stop (a committed retiring
# marker does not refuse a launch by itself), has no
# other obligation, so admission refuses while the holder remains. Each
# holder is an ``async reap(manager, session_id, reason)`` with ``reaped``
# left ``None`` until nothing more is owed.
_UNSETTLED: dict[str, Any] = {}


async def _settle_unsettled(
    manager: Any, session_id: str, *, allow_reap: bool = True,
) -> None:
    """Finish an earlier failed launch's reap; refuse while it is unsettled."""
    from .hosted_relaunch import LocalRetirement
    from .local_retirement_evidence import (
        keep_empty_slot_guard, observe_absent_retirement, settle_observed_local_retirement,
    )
    from .session_host_launch_fence import LaunchFencePendingError

    custody = _UNSETTLED.get(session_id)
    if custody is None:
        return
    if not allow_reap and custody.reaped is None:
        raise hosted_cleanup_pending.HostedCleanupPendingError()
    try:
        if custody.reaped is None:
            with contextlib.suppress(Exception):
                try:
                    if (isinstance(custody, LocalRetirement) and custody.identity is None
                            and custody.members is not None and custody.members.group is not None):
                        await settle_observed_local_retirement(manager, session_id, custody)
                    else:
                        await custody.reap(manager, session_id, "settling an earlier failed launch")
                except LaunchFencePendingError as exc:
                    if (not isinstance(custody, LocalRetirement) or custody.identity is None
                            or exc.reason != "superseded" or exc.standing is not None
                            or _UNSETTLED.get(session_id) is not custody):
                        raise
                    result = await observe_absent_retirement(manager, session_id, custody.identity)
                    if result is not None and _UNSETTLED.get(session_id) is custody:
                        custody.accept_retirement(result)
    finally:
        if custody.reaped is not None and _UNSETTLED.get(session_id) is custody:
            if isinstance(custody, LocalRetirement) and custody.settled_for_admission():
                keep_empty_slot_guard(session_id)
            del _UNSETTLED[session_id]
    if custody.reaped is None or _UNSETTLED.get(session_id) is not None:
        raise hosted_cleanup_pending.HostedCleanupPendingError()


async def settle_local_launch_for_admission(manager: SessionManager, session_id: str) -> bool:
    """Require positive evidence; report if a cleared holder required an empty index."""
    from .hosted_relaunch import LocalRetirement
    from .local_retirement_evidence import (
        LocalRetirementIdentity, LocalRetirementMembers, empty_slot_guard, keep_empty_slot_guard,
    )
    from .session_host.index_writer import IndexWriterStoppedError, LedgerJob, run_index_job
    from .session_host.pinned_host import PinnedSpawnedHost
    from .session_host_launch_fence import LaunchFencePendingError

    custody = _UNSETTLED.get(session_id)
    spawned = getattr(custody, "spawned", None)
    original = custody.identity if isinstance(custody, LocalRetirement) else None
    members = custody.members if isinstance(custody, LocalRetirement) else None
    observed_exit = False

    def verify_holder() -> None:
        current = _UNSETTLED.get(session_id)
        if current is not custody or getattr(current, "spawned", None) is not spawned:
            raise hosted_cleanup_pending.HostedCleanupPendingError()

    async def read_or_record_pins() -> None:
        if members is None:
            return
        try:
            record = await manager._admitted_record_off_loop(session_id)
        except (LaunchFencePendingError, IndexWriterStoppedError):
            record = None
        verify_holder()
        if (LocalRetirementMembers.from_record(record) != members
                or LocalRetirementIdentity.from_record(record) != original
                or (original is None and members.group is not None)):
            try:
                await members.retain(session_id)
            except (OSError, ValueError, RuntimeError) as exc:
                raise hosted_cleanup_pending.HostedCleanupPendingError() from exc

    if isinstance(custody, LocalRetirement) and not custody.settled_for_admission():
        await read_or_record_pins()
    if isinstance(custody, HostedLaunchCustody) and custody.reaped is None:
        if (
            isinstance(spawned, PinnedSpawnedHost) and spawned.boundary == "local" and spawned.nonce
            and (spawned.host_pid > 0 or spawned.child_pid > 0)
        ):
            try:
                record = await manager._admitted_record_off_loop(session_id)
            except (LaunchFencePendingError, IndexWriterStoppedError):
                record = None
            verify_holder()
            if not exact_hosted_index_record(record, spawned):
                host_start, child_start = spawned.host_start, spawned.child_start
                group = (
                    (spawned.host_pid, host_start)
                    if spawned.host_group_leader and spawned.host_pid > 0 else None
                )
                job = LedgerJob("incomplete-index", session_id, (
                    spawned.nonce, (spawned.host_pid, host_start), (spawned.child_pid, child_start), group,
                ))
                try:
                    pending = await run_index_job(job, f"Hosted cleanup evidence for {session_id}")
                except (OSError, ValueError, RuntimeError) as exc:
                    raise hosted_cleanup_pending.HostedCleanupPendingError() from exc
                if pending:
                    raise hosted_cleanup_pending.HostedCleanupPendingError()
                verify_holder()
                observed_exit = record is None
    try:
        clear = await run_index_job(
            LedgerJob("check-incomplete-index", session_id),
            f"Hosted cleanup evidence for {session_id}",
        )
    except (OSError, ValueError, RuntimeError) as exc:
        raise hosted_cleanup_pending.HostedCleanupPendingError() from exc
    if not clear:
        raise hosted_cleanup_pending.HostedCleanupPendingError()
    verify_holder()
    def exit_settled() -> bool:
        return observed_exit or (isinstance(custody, LocalRetirement) and custody.settled_for_admission())

    if exit_settled():
        try:
            current = await manager._admitted_record_off_loop(session_id)
        except (LaunchFencePendingError, IndexWriterStoppedError) as exc:
            raise hosted_cleanup_pending.HostedCleanupPendingError() from exc
        verify_holder()
        if current is None and exit_settled():
            keep_empty_slot_guard(session_id)
            del _UNSETTLED[session_id]
            return True
    if custody is not None:
        if isinstance(custody, LocalRetirement):
            raise hosted_cleanup_pending.HostedCleanupPendingError(
                "A retained LocalRetirement holder blocks admission; "
                "the existing session owner must settle it through explicit retirement"
            )
        raise hosted_cleanup_pending.HostedCleanupPendingError()
    if empty_slot_guard(session_id) is not None:
        try:
            current = await manager._admitted_record_off_loop(session_id)
        except (LaunchFencePendingError, IndexWriterStoppedError) as exc:
            raise hosted_cleanup_pending.HostedCleanupPendingError() from exc
        verify_holder()
        if current is not None:
            raise hosted_cleanup_pending.HostedCleanupPendingError()
        return True
    return False


async def settle_local_launch_for_session_end(
    manager: SessionManager, session_id: str, *, exact: bool,
) -> None:
    """Do not treat an empty Host index as settlement of a cancelled launch."""
    from .local_retirement_evidence import empty_slot_guard
    from .session_host.index_writer import IndexWriterStoppedError, LedgerJob, run_index_job
    from .session_host_launch_fence import LaunchFencePendingError
    from .session_manager import RemoteHostRecoveryPendingError

    try:
        await _settle_unsettled(manager, session_id, allow_reap=not exact)
        guard = empty_slot_guard(session_id) if exact else None
        clear = await run_index_job(LedgerJob("check-incomplete-index", session_id),
                                    f"Hosted cleanup evidence before ending {session_id}")
        if not clear or _UNSETTLED.get(session_id) is not None:
            raise hosted_cleanup_pending.HostedCleanupPendingError()
        if guard is not None:
            if (
                manager._host_index is None or await manager._admitted_record_off_loop(session_id) is not None
                or empty_slot_guard(session_id) is not guard or _UNSETTLED.get(session_id) is not None
            ):
                raise hosted_cleanup_pending.HostedCleanupPendingError()
    except (hosted_cleanup_pending.HostedCleanupPendingError, LaunchFencePendingError,
            IndexWriterStoppedError, OSError, ValueError) as exc:
        message = "Session Host cleanup is unconfirmed; retained session and ownership"
        if exact:
            from .runtime_custody import RuntimeCustodyError

            raise RuntimeCustodyError(message) from exc
        raise RemoteHostRecoveryPendingError(message) from exc


async def require_hosted_spawn_slot(
    manager: SessionManager, session_id: str, *, recheck: bool = False, expected_guard: object | None = None,
) -> None:
    from .local_retirement_evidence import empty_slot_guard
    from .session_host.host_index import is_retiring
    from .session_host.index_writer import IndexWriterStoppedError
    from .session_host_launch_fence import LaunchFencePendingError

    if recheck:
        if _UNSETTLED.get(session_id) is not None or empty_slot_guard(session_id) is not expected_guard:
            raise hosted_cleanup_pending.HostedCleanupPendingError()
    else:
        await settle_local_launch_for_admission(manager, session_id)
    guard = empty_slot_guard(session_id)
    try:
        await hosted_cleanup_pending.require_settled_async(session_id)
        previous = await manager._admitted_record_off_loop(session_id)
    except IndexWriterStoppedError as exc:
        raise hosted_cleanup_pending.HostedCleanupPendingError() from exc
    except (LaunchFencePendingError, OSError, ValueError) as exc:
        if not recheck:
            raise
        raise hosted_cleanup_pending.HostedCleanupPendingError() from exc
    if _UNSETTLED.get(session_id) is not None or empty_slot_guard(session_id) is not guard or (
        previous is not None and (guard is not None or is_retiring(previous) or previous.extra.get("hosted_transport"))
    ):
        raise hosted_cleanup_pending.HostedCleanupPendingError()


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
        hosted: HostedLaunch | None = None,
    ) -> tuple[AcpClient, str]:
        """Launch ``session``'s command transport under a local Session Host.

        ``hosted`` is the transport's child already prepared for ``target``
        (:func:`prepare_hosted_launch`); by default it is prepared here.

        Refuses while a previous launch of the session has processes not yet
        seen to exit, or its indexed record (read strictly, see
        :meth:`_admitted_record`) carries a committed ``retiring`` decision.
        A failure or cancellation retires whatever Host this call started,
        through its custody; a reap that does not finish keeps that custody
        for the session, and admission refuses until the holder is settled.
        """
        from .connect import ConnectTracker
        from .owned_workspace import prepare_session as prepare_owned_workspace
        from .session_manager import _default_cwd, _venue_workspace_cwd

        manager = cast("SessionManager", self)
        await require_hosted_spawn_slot(manager, session.session_id)
        await prepare_owned_workspace(session, manager._db)
        target = target if target is not None else session.target
        tracker = tracker if tracker is not None else ConnectTracker(session_id=session.session_id)
        custody = custody if custody is not None else self._hosted_launch_custody()
        try:
            if hosted is None:
                hosted = await prepare_hosted_launch(
                    target, tracker=tracker, session_id=session.session_id,
                )
            custody.capture_stderr = True
            from .subtree_targeting import effective_session_cwd

            resolved_session_cwd = session_cwd or effective_session_cwd(
                target, _venue_workspace_cwd(target) or target.cwd or _default_cwd(target),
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
                session_cwd=resolved_session_cwd,
            )
        except BaseException:
            try:
                with contextlib.suppress(Exception):
                    await custody.reap(manager, session.session_id, "hosted launch failed")
            finally:
                if (
                    custody.spawned is not None and custody.reaped is None
                    and not custody.startup_recovery_owns
                ):
                    _UNSETTLED[session.session_id] = custody
            raise
